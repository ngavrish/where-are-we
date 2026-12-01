"""The one walk of the repository that produces the map.

`build()` is one long function rather than a chain of small ones, and stays
that way here. Its sections share more than a hundred locals: most are filled
by one section and read by a dozen later ones, several are extended again
further down, and a few blocks read a loop variable the block above them left
behind. Cutting it up is a rewrite, not a move, and this task is a move.

What could be cut without changing a byte of output is in `extract/`: the
topics that are a function of `(repo, code_files, read)` and of nothing else.
"""

import ast
import http.client
import json
import os
import re
import subprocess
import sys
import urllib.request

from where_are_we._mapper import extract, rank, state
from where_are_we._mapper.declare import (
    _kind_of,
    _step_texts,
    index_declarations,
    record_span,
    spans_index,
)
from where_are_we._mapper.state import DEFINITIONS, INDEXED, LINES, TRUNCATED
from where_are_we._mapper.walk import (
    AST_LIMIT,
    _cached,
    _lines_matching,
    _load_parse_cache,
    _manifest,
    _product_roots,
    _root_of,
    _save_parse_cache,
    _slurp,
    _slurp_source,
    _tree,
    _walk,
    content_pairs,
    redact,
    skipped,
    sweep_out_dir,
)

# How much of each call graph the map keeps. `ask.impact` tells its reader
# these numbers, because a blast radius drawn from a sampled graph is a floor
# and not the whole of it; it cannot import them (this module reaches
# `_mapper.declare`, which reaches `ask`), so a CI step asserts the two
# spellings agree.
CALL_GRAPH_KEYS = 60
STEP_GRAPH_KEYS = 120


DIRS_NAMED = 3
MAX_GROUP_SIZE = 400
MIN_GROUP_ITEM_LENGTH = 3
MIN_JACCARD_OVERLAP = 0.8
MIN_SELECTOR_SHAPES = 3
MIN_TABLE_COLUMNS = 4
SETDEFAULT_ARGUMENTS = 2


def _parse_source(path: str):
    """`ast.parse` of as much of `path` as a parser can be given, or None.

    None is what every caller here already treats as "no names in this file",
    so nothing downstream changes shape.

    A file under the limit is parsed exactly as it always was, and a genuine
    syntax error in one still yields nothing: this does not go looking for
    names in code that does not compile. The retreat below is only ever tried
    on a file this package itself cut.
    """
    source_text, was_cut = _slurp_source(path)
    if not source_text:
        return None
    try:
        return ast.parse(source_text)
    except (SyntaxError, ValueError) as exc:
        if not was_cut:
            return None
        blamed = exc
    for cut in _retreats(source_text, blamed):
        try:
            return ast.parse(source_text[:cut])
        except (SyntaxError, ValueError):
            continue
    return None


def _retreats(source_text: str, exc: BaseException) -> list:
    """Exclusive end offsets to retry a truncated source at, best first.

    The parser's own diagnosis comes first. When a cut lands inside a
    triple-quoted string, an open bracket or a continuation, `SyntaxError`
    names the line where that thing opened, so dropping that line and
    everything after it closes the grammar exactly, and does it in one attempt
    however many lines the unterminated thing swallowed.

    The last top-level `def` or `class` is the fallback, for a failure that
    carries no usable line number. Both are cheap, both are bounded, and a
    truncated file that neither rescues is one this package reports as cut and
    otherwise leaves alone.

    One shape is known not to recover: a module whose only `def` is on line 1
    with an unterminated triple-quoted string inside its body. The blamed line
    is that string's, retreating to it leaves the `def` with no body, and
    there is no earlier `def` or `class` to fall back to. The file is named as
    cut in the map, which is the guarantee that matters: a reader is told the
    map is short of that file rather than being left to assume it is complete.
    """
    collected = []
    lineno = getattr(exc, "lineno", None)
    if isinstance(lineno, int) and lineno > 1:
        location, ok = 0, True
        for _ in range(lineno - 1):
            following = source_text.find("\n", location)
            if following < 0:
                ok = False
                break
            location = following + 1
        if ok and location > 0:
            collected.append(location)
    for boundary in (source_text.rfind("\ndef "), source_text.rfind("\nclass ")):
        if boundary > 0 and boundary + 1 not in collected:
            collected.append(boundary + 1)
    return collected


def _layer_line(paths: list, what: str) -> str:
    """One line describing a layer by what was actually found in this repo,
    rather than by the names one particular suite happens to use."""
    if not paths:
        return f"{what}: none found"
    dirs = sorted({os.path.dirname(path_item) or "." for path_item in paths})
    where = ", ".join(dirs[:3]) + (f" (+{len(dirs)-3} more)" if len(dirs) > DIRS_NAMED else "")
    return f"{what} — {len(paths)} files under {where}"


# The names whose result is a value of a builtin type, whatever a caller
# passes them, and the three `collections` factories a repository reaches for
# often enough to be worth naming. A receiver holding one of these is not a
# first-party object, so a method call on it is not a first-party call: `out =
# set()` followed by `out.add(key)` is `set.add`, and every `def add` in the
# tree is somebody else's. Only the shape is recorded here; whether the name
# really means the builtin, or has been shadowed by a definition or an import
# of this tree, is decided later, where the tree's own names are known.
_MAKES_A_BUILTIN = {"bool", "bytearray", "bytes", "complex", "dict",
                    "enumerate", "float", "frozenset", "int", "list",
                    "memoryview", "object", "range", "reversed", "set",
                    "sorted", "str", "tuple", "zip"}
_MAKES_A_STDLIB_CONTAINER = {"Counter", "OrderedDict", "defaultdict", "deque"}

# The shape of a value that is a builtin whatever else is in the file: a
# literal, a comprehension, an f-string. Nothing has to be looked up to know
# what `{}` is.
_LITERAL_NODES = (ast.Constant, ast.Dict, ast.DictComp, ast.GeneratorExp,
                  ast.JoinedStr, ast.List, ast.ListComp, ast.Set,
                  ast.SetComp, ast.Tuple)


def _value_shape(entry_value) -> str:
    """What a name was bound to, as one token the resolving pass can judge.

    `""` for a value that is a builtin on sight, `n:NAME` for a call to a
    bare name, `a:RECV.ATTR` for a call to an attribute of a bare name, and
    `?` for everything else, which is every value this pass cannot place.

    `None` is `?` rather than `""`. It is an `ast.Constant` like `0` and
    `""` are, but a parameter defaulting to `None` says nothing about what a
    caller passes, and `x = None` before a branch that fills `x` in says
    nothing about what `x` holds at the call.
    """
    if isinstance(entry_value, ast.Constant):
        return "?" if entry_value.value is None else ""
    if isinstance(entry_value, _LITERAL_NODES):
        return ""
    if isinstance(entry_value, ast.Call):
        if isinstance(entry_value.func, ast.Name):
            return f"n:{entry_value.func.id}"
        if isinstance(entry_value.func, ast.Attribute) \
                and isinstance(entry_value.func.value, ast.Name):
            return f"a:{entry_value.func.value.id}.{entry_value.func.attr}"
    return "?"


def _receiver_token(entry_value) -> str:
    """What a call was made on, as one token.

    A bare name is that name, and the function's own bindings say what it
    holds. `d.setdefault(k, set())` is a set whatever `d` is, because that is
    what `dict.setdefault` returns when the key is missing and what the key
    holds when it is not, so the token is `=` and the shape of the second
    argument. Everything else is `?`: an attribute, a subscript, or any other
    call is a receiver nothing written here places.
    """
    if isinstance(entry_value, ast.Name):
        return entry_value.id
    if isinstance(entry_value, ast.Call) and isinstance(entry_value.func, ast.Attribute) \
            and entry_value.func.attr == "setdefault" and len(entry_value.args) == SETDEFAULT_ARGUMENTS \
            and not entry_value.keywords:
        shape = _value_shape(entry_value.args[1])
        if shape != "?":
            return f"={shape}"
    return "?"


def _bound_shapes(tree_node) -> list:
    """Every `(name, shape)` one statement binds in the function around it.

    Assignments, walrus, annotated assignments, `for` targets, `with ... as`
    and `except ... as`, plus the parameters of every function and lambda,
    whose default is what a parameter is known to hold and whose absence is
    not. A tuple target against a tuple value of the same length is taken
    apart, because `targets, bare, said = set(), set(), {}` is how a function
    that builds three containers at once is written.
    """
    collected = []

    def _target(where, entry_value):
        if isinstance(where, ast.Name):
            collected.append((where.id, _value_shape(entry_value)))
        elif isinstance(where, (ast.Tuple, ast.List)):
            pieces = getattr(entry_value, "elts", None) if isinstance(
                entry_value, (ast.Tuple, ast.List)) else None
            for index, piece in enumerate(where.elts):
                _target(piece, pieces[index] if pieces and len(pieces) == len(where.elts)
                        else None)

    if isinstance(tree_node, ast.Assign):
        for target in tree_node.targets:
            _target(target, tree_node.value)
    elif isinstance(tree_node, (ast.AnnAssign, ast.NamedExpr)):
        _target(tree_node.target, tree_node.value)
    elif isinstance(tree_node, (ast.For, ast.AsyncFor)):
        _target(tree_node.target, None)
    elif isinstance(tree_node, (ast.With, ast.AsyncWith)):
        for list_item in tree_node.items:
            if list_item.optional_vars is not None:
                _target(list_item.optional_vars, None)
    elif isinstance(tree_node, ast.ExceptHandler):
        if tree_node.name:
            collected.append((tree_node.name, "?"))
    elif isinstance(tree_node, ast.Global):
        # A name declared global is the module's, not the enclosing
        # function's, whatever the enclosing function bound by that name.
        collected.extend((symbol_name, "?") for symbol_name in tree_node.names)
    arguments = getattr(tree_node, "args", None)
    if isinstance(arguments, ast.arguments):
        positional = list(getattr(arguments, "posonlyargs", [])) + list(arguments.args)
        first = len(positional) - len(arguments.defaults)
        for index, arg in enumerate(positional):
            collected.append((arg.arg, _value_shape(arguments.defaults[index - first])
                        if index >= first else "?"))
        for arg, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=False):
            collected.append((arg.arg, _value_shape(default) if default is not None
                        else "?"))
        # `*args` is a tuple and `**kwargs` is a dict, always.
        collected.extend((extra.arg, "") for extra in (arguments.vararg, arguments.kwarg) if extra is not None)
    return collected


def declares_rows(spans: dict) -> list:
    """The `declares` rows of `xrefs`: one per site in `spans`.

    Written here rather than inside `build` because `--also` rebuilds them:
    the first root's copy of `spans` is taken before the extra roots are
    walked, and `cli.py` re-lifts the merged index. A table whose `declares`
    rows named fewer files than the `spans` key beside them would break the
    one thing this table promises, that a row is a site.

    The site's path is copied through, not joined onto anything: every
    `record_span` caller writes an absolute path, so the site already names
    the root it was walked under. That is what makes a merged map right
    without this function being told which roots it was merged from, and it
    is why there is one spelling here rather than a rule per consumer.

    `candidates` is empty on these rows: a declaration is not a choice between
    files, and the file is the subject's. `file` is kept, so every row of
    every edge answers "which file did this edge reach" the same way.
    """
    collected = []
    for symbol_name in sorted(spans):
        for site in spans[symbol_name] or ():
            path = site["file"]
            collected.append({"subject": path, "edge": "declares", "object": symbol_name,
                        "file": path, "candidates": [],
                        "line": site["start"], "resolution": "declaration"})
    return collected


def sort_xrefs(map_rows: list) -> list:
    """`xrefs` in its stored order: by subject, object, line, edge, rule.

    A table rather than a walk order, and the same bytes whatever order the
    filesystem handed the files over in. Every row carries a line, so there
    is nothing here that has to stand in for a missing one.
    """
    return sorted(map_rows, key=lambda outcome: (outcome["subject"], outcome["object"], outcome["line"],
                                       outcome["edge"], outcome["resolution"]))


# What owning a selector looks like, for the shape half of the page-object
# rule below. Three things count: a constant whose name says it holds a
# locator and that is being assigned one, a `data-testid=` followed by the
# quote or brace that opens its value, and an attribute read off Selenium's
# `By`.
#
# The bare words counted until now, and that put this repository's own
# `_mapper/build.py` in `page_objects`: the words are in that file because
# they are in this pattern and in the extractors below it, so the mapper
# called its own largest module a page object of a test suite, and
# `--affected`'s page objects block, `unused_api`, the brief and `unreached`'s
# suite list were all wrong about it the same way. `ask.py` and `mcp.py` came
# in on the name `MCP_SELECTORS` alone, written three times each.
#
# Requiring the punctuation that makes each word a selector rather than a
# word leaves the real signal and drops all three. Measured on this
# repository: `build.py` 1 (this constant's own assignment), `ask.py` 1,
# `mcp.py` 0, against 5, 3 and 3 before, and the threshold is 3.
SELECTOR_SHAPE = re.compile(
    r"""[A-Z_0-9]*(?:XPATH|SELECTOR|LOCATOR|CSS)[A-Z_0-9]*\s*=(?!=)"""
    r"""|data-testid=["'{]"""
    r"""|By\.[A-Z]""")


def _http_opener() -> urllib.request.OpenerDirector:
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.ProxyHandler(), urllib.request.HTTPHandler(),
                    urllib.request.HTTPSHandler(),
                    urllib.request.HTTPDefaultErrorHandler(),
                    urllib.request.HTTPRedirectHandler(),
                    urllib.request.HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


def build(repo: str, out_dir: str | None = None,
          *, keep_indexes: bool = False, force: bool = False,
          redact_lines: bool = True) -> dict:
    # Nothing this build accumulates may come from the build before it. Read
    # `state.reset` for what that covers and why `--also` is the one caller
    # that passes keep_indexes.
    state.reset(keep_indexes=keep_indexes)

    # Where the parse cache lives: the run directory a caller names, or
    # $RUN_DIR. Neither given, there is nowhere this build was told is safe
    # to write into, so it runs with no cache rather than guessing ".":
    # `mapper.build(repo)` called bare, from a smoke test or a one-off
    # script, used to leave a `.wawe-cache.json` in whatever the current
    # directory happened to be. WAWE_NO_CACHE=1 does the same on purpose.
    if out_dir is None:
        out_dir = os.getenv("RUN_DIR")
    no_cache = state.NO_CACHE or out_dir is None
    # `force` distrusts the cache without throwing it away: nothing in it is
    # believed, every answer is computed again, and what this build found is
    # written back over the top, so the build after a forced one is warm
    # again. That is the difference from WAWE_NO_CACHE=1, which also stops
    # the cache being written and so makes the next build cold as well.
    state.PARSE_CACHE_READS = not force
    # Every line this build records is the line the published map holds, so
    # anything computed here over `lines` and anything a reader asks the map
    # for are the same text. `tests/golden/build_fixtures.py` is the one
    # caller that says no, and says why where it says it.
    #
    # A caller that says no and then holds the map has to redact it before
    # writing it, and has to do that before the next `build()` in the same
    # process: `state.LINES_REDACTED`, which is what tells `redact()` whether
    # to sweep `lines`, describes the last build rather than the map in hand.
    state.REDACT_LINES = redact_lines
    if out_dir is not None:
        # Before anything is written: a build killed mid-write leaves a
        # temporary behind, and _stage_atomic only ever sweeps the one name it
        # is about to write, which never clears an artefact this build does
        # not produce.
        sweep_out_dir(out_dir)
    if not no_cache:
        _load_parse_cache(out_dir)
    # The files this build parsed, as opposed to the computations it ran: one
    # file is asked five or six questions, so the two numbers differ by about
    # three and a half times and only one of them is a count of files.
    state.PARSED_FILES = set()
    # From where a caller that hashed on its way here started, not from this
    # line: the command line asks for a content root before it decides whether
    # to build, and those reads are part of what this run cost.
    hashes_before = state.HASH_COUNT if state.HASH_MARK is None else state.HASH_MARK
    state.HASH_MARK = None
    # What the cache on disk says the last build hashed each file to, so
    # `content_root` can say which files moved and not only that the tree did.
    # From `HASHES_AT_LOAD` rather than from the live cache, which by now may
    # already hold this run's own answer for a file the command line hashed on
    # its way here. Empty on a cold build, where "everything moved" is true and
    # says nothing, so nothing is reported as moved there.
    hashes_before_map = ({} if no_cache else
                         {entry_key: entry_value.get("sha") for entry_key, entry_value in state.HASHES_AT_LOAD.items()})

    steps: dict[str, list[str]] = {}
    for path_item in _walk(repo, ".py"):
        rel = os.path.relpath(path_item, repo)
        if "/steps/" not in "/" + rel:
            continue
        texts = _step_texts(path_item)
        if texts:
            steps[rel] = texts

    features: dict[str, dict] = {}
    for path_item in _walk(repo, ".feature"):
        rel = os.path.relpath(path_item, repo)
        try:
            body_text = _slurp(path_item)
        except OSError:
            continue
        scenarios = []
        for index, source_line in enumerate(body_text.splitlines(), 1):
            match = re.match(r"\s*Scenario(?: Outline)?:\s*(.+)$", source_line)
            if match:
                scenarios.append({"line": index, "name": match.group(1).strip()})
        features[rel] = {
            # With line numbers, because the scoped runner takes them and a
            # branch that has to grep the feature for a line number has learnt
            # nothing from having this map.
            "scenarios": scenarios,
            "tags": sorted(set(re.findall(r"@([\w.-]+)", body_text))),
        }

    # A page object is a class that owns selectors: found by shape, so this
    # works on a suite that calls the layer "pages", "po" or nothing at all.
    page_objects = []
    for other_path in _walk(repo, ".py"):
        rel = os.path.relpath(other_path, repo)
        if "/steps/" in "/" + rel:
            continue
        source_text = _slurp(other_path)
        looks_like_page = (
            os.path.basename(other_path).lower().endswith(("page.py", "_page.py"))
            or "/pages/" in "/" + rel.lower() or "/page_objects/" in "/" + rel.lower()
            or "/portal_ui/" in "/" + rel.lower()
            or len(SELECTOR_SHAPE.findall(source_text)) >= MIN_SELECTOR_SHAPES)
        if looks_like_page and "class " in source_text:
            page_objects.append(rel)
    page_objects = sorted(page_objects)
    drivers = [os.path.relpath(path_item, repo) for path_item in _walk(repo, ".py")
               if "driver" in os.path.basename(path_item).lower()]
    envs = [os.path.relpath(path_item, repo) for path_item in _walk(repo, "environment.py")]
    scripts = [os.path.relpath(path_item, repo) for path_item in _walk(repo, ".sh")
               if "/scripts/" in "/" + os.path.relpath(path_item, repo)]

    # The environment the suite reads, and where each name is set. Branches
    # grepped .envrc, environment.py and the shell for IFP_PORTAL_BASE_URL,
    # IFP_ENV_BRANCH and the ports before they could run anything at all.
    env_names: dict[str, list[str]] = {}
    for path_item in _walk(repo, ".envrc") + _walk(repo, "environment.py") + _walk(repo, ".sh"):
        rel = os.path.relpath(path_item, repo)
        try:
            body_text = _slurp(path_item)
        except OSError:
            continue
        for symbol_name in set(re.findall(r"\b([A-Z][A-Z0-9]{1,}_[A-Z0-9_]{2,}|ENV|HEADLESS)\b", body_text)):
            env_names.setdefault(symbol_name, [])
            if rel not in env_names[symbol_name]:
                env_names[symbol_name].append(rel)

    # Module-level constants and public functions of the step modules: the other
    # thing branches grepped for, one module at a time.
    symbols: dict[str, dict] = {}
    for rel in steps:
        full = os.path.join(repo, rel)

        def _symbols_of(full=full):
            tree = _parse_source(full)
            if tree is None:
                return None
            consts, funcs = [], []
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    consts.extend(token_text.id for token_text in node.targets
                                  if isinstance(token_text, ast.Name) and token_text.id.isupper())
                elif (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                      and not node.name.startswith("__")):
                    funcs.append(node.name)
            return {"constants": sorted(consts), "functions": sorted(funcs)}

        found_symbols = _cached(full, "symbols", _symbols_of)
        if found_symbols and (found_symbols["constants"] or found_symbols["functions"]):
            symbols[rel] = found_symbols

    def _public_api(rel: str) -> list[str]:
        """The surface a step is allowed to call, with signatures. Without it an
        agent either greps the class or invents a method that does not exist."""
        full = os.path.join(repo, rel)

        def _api_of(full=full, rel=rel):
            tree = _parse_source(full)
            if tree is None:
                return {"api": [], "defs": [], "spans": []}
            collected, defs, spans = [], [], []
            for syntax_node in ast.walk(tree):
                if isinstance(syntax_node, ast.ClassDef):
                    for substring in syntax_node.body:
                        if isinstance(substring, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                                and not substring.name.startswith("_"):
                            arguments = [first_item.arg for first_item in substring.args.args if first_item.arg != "self"]
                            collected.append(f"{syntax_node.name}.{substring.name}({', '.join(arguments)})")
                            defs.append((f"{syntax_node.name}.{substring.name}", f"{rel}:{substring.lineno}"))
                            spans.append([f"{syntax_node.name}.{substring.name}", substring.lineno,
                                          substring.end_lineno, "function"])
                    defs.append((f"class {syntax_node.name}", f"{rel}:{syntax_node.lineno}"))
                    spans.append([f"class {syntax_node.name}", syntax_node.lineno,
                                  syntax_node.end_lineno, "class"])
            return {"api": sorted(collected), "defs": defs, "spans": spans}

        api_result = _cached(full, "public_api", _api_of)
        for symbol_name, loc in api_result["defs"]:
            DEFINITIONS.setdefault(symbol_name, loc)
        # `ast` has the end line of every one of these, so the qualified
        # method names this block invents get a real span rather than a start
        # and a question mark.
        #
        # The absolute path, which is what every other `record_span` caller
        # writes: `spans` does not record which root a site was walked under,
        # so a relative one is a path with no root attached, and the two keys
        # derived from it (`xrefs`, and the `tags` file) each had to guess a
        # root back onto it, in opposite directions.
        for symbol_name, start, end, kind in api_result.get("spans") or ():
            record_span(symbol_name, full, start, end, kind)
        return api_result["api"]

    api = {rel: _public_api(rel) for rel in page_objects + drivers}
    api = {entry_key: entry_value for entry_key, entry_value in api.items() if entry_value}

    # How a scenario is launched here, from the scripts' own usage headers.
    entry_points = {}
    for rel in scripts:
        try:
            with open(os.path.join(repo, rel), encoding="utf-8", errors="replace") as handle:
                heading = handle.read(2000)
        except OSError:
            continue
        usage = [line_number.lstrip("# ").rstrip() for line_number in heading.splitlines()[:24]
                 if line_number.startswith("#") and ("usage" in line_number.lower() or ".sh " in line_number)]
        if usage:
            entry_points[rel] = usage[:4]

    # The suite's own prose. Docs and module docstrings are the only place some
    # conventions are written down, and rediscovering a convention by reading
    # code is exactly the half hour this map exists to remove.
    docs = {}
    for rel in [os.path.relpath(path_item, repo) for path_item in _walk(repo, ".md")]:
        if "/docs/" not in "/" + rel and not rel.lower().startswith("readme"):
            continue
        try:
            body_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        docs[rel] = {"headings": re.findall(r"^#{1,3}\s+(.+)$", body_text, re.MULTILINE)[:30],
                     "bytes": len(body_text)}

    module_docs = {}
    for rel in list(steps) + page_objects + drivers + envs:
        full = os.path.join(repo, rel)

        def _doc_of(full=full):
            tree = _parse_source(full)
            if tree is None:
                return None
            return ast.get_docstring(tree)

        dir_name = _cached(full, "module_doc", _doc_of)
        if dir_name:
            module_docs[rel] = dir_name.strip().split("\n\n")[0][:400]

    # 1. Which step modules a feature's phrases resolve to, and which page
    #    objects those modules touch. The question every new step starts with.
    phrase_owner = {}
    for rel, texts in steps.items():
        for token_text in texts:
            phrase_owner.setdefault(re.sub(r"\{[^}]*\}", "", token_text).strip().lower(), rel)
    feature_links: dict[str, dict] = {}
    for rel in features:
        try:
            body_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        mods = set()
        for source_line in body_text.splitlines():
            match = re.match(r"\s*(?:Given|When|Then|And|But)\s+(.+)$", source_line)
            if not match:
                continue
            phrase = re.sub(r'"[^"]*"', "", match.group(1)).strip().lower()
            for known, owner in phrase_owner.items():
                if known and known[:40] and known[:40] in phrase:
                    mods.add(owner)
                    break
        pages = set()
        for mod in mods:
            try:
                source_text = _slurp(os.path.join(repo, mod))
            except OSError:
                continue
            for po in page_objects:
                symbol_name = os.path.basename(po)[:-3]
                if symbol_name != "__init__" and symbol_name in source_text:
                    pages.add(po)
        feature_links[rel] = {"step_modules": sorted(mods), "page_objects": sorted(pages)}

    # 2. Test data: what the suite reads that is not code.
    data_files = [os.path.relpath(path_item, repo) for path_item in
                  _walk(repo, ".json") + _walk(repo, ".csv") + _walk(repo, ".yaml")
                  if any(entry_key in "/" + os.path.relpath(path_item, repo)
                         for entry_key in ("/data/", "/fixtures/", "/testdata/", "/snapshots/"))]

    # 3. The selectors the suite drives, and the ones the product exposes.
    testids: dict[str, list[str]] = {"suite": [], "product": []}
    for po in page_objects + list(steps):
        try:
            source_text = _slurp(os.path.join(repo, po))
        except OSError:
            continue
        testids["suite"] += re.findall(r"data-testid=[\"\']([\w:.-]+)", source_text)
    for root in _product_roots():
        if not os.path.isdir(root):
            continue
        for other_path in _walk(root, ".tsx") + _walk(root, ".ts"):
            try:
                source_text = _slurp(other_path)
            except OSError:
                continue
            testids["product"] += re.findall(r"data-testid=[\"\'{]{1,2}([\w:.-]+)", source_text)
        break
    testids = {entry_key: sorted(set(entry_value))[:400] for entry_key, entry_value in testids.items()}

    # 4. Helpers outside steps and page objects: the shared toolbox.
    helpers = {}
    for other_path in _walk(repo, ".py"):
        rel = os.path.relpath(other_path, repo)
        if "/steps/" in "/" + rel or "/portal_ui/" in "/" + rel or rel in steps:
            continue
        if not ("/Base/" in "/" + rel or "util" in rel.lower() or "helper" in rel.lower()
                or "client" in rel.lower() or "api" in rel.lower()):
            continue
        api2 = _public_api(rel)
        if api2:
            helpers[rel] = api2[:20]

    # 5. Reporting: where results and artefacts land.
    reporting = {}
    for rel in list(steps) + envs + scripts:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        for keyword in ("allure", "REPORT_PORTAL", "reportportal", "junit", "screenshot",
                   "video", "trace"):
            if keyword.lower() in source_text.lower():
                reporting.setdefault(keyword, [])
                if rel not in reporting[keyword]:
                    reporting[keyword].append(rel)
    reporting = {entry_key: entry_value[:4] for entry_key, entry_value in reporting.items()}

    # 6. behave hooks, by what they actually do.
    hooks = {}
    for rel in envs:
        full = os.path.join(repo, rel)

        def _hooks_of(full=full, rel=rel):
            tree = _parse_source(full)
            if tree is None:
                return {}
            matches = {}
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and node.name.startswith(("before_", "after_")):
                    document = (ast.get_docstring(node) or "").strip().split("\n")[0]
                    calls = sorted({choice.func.attr for choice in ast.walk(node)
                                    if isinstance(choice, ast.Call) and isinstance(choice.func, ast.Attribute)})
                    matches[f"{rel}:{node.name}"] = {"doc": document[:200], "calls": calls[:12]}
            return matches

        hooks.update(_cached(full, "hooks", _hooks_of))

    # 7. Quarantine and known flakiness, from the tags the suite already uses.
    quarantine = {}
    for rel, file_path in features.items():
        marked = [token_text for token_text in file_path["tags"]
                  if any(entry_key in token_text.lower() for entry_key in ("skip", "wip", "flaky", "quarantine",
                                                  "known", "broken", "disabled"))]
        if marked:
            quarantine[rel] = marked

    # 8. The product side a test asserts against: routes and storage keys.
    product = {"routes": [], "storage_keys": [], "api_paths": []}
    # Everything under the product roots, not the two extensions somebody
    # happened to need first. A name is a name whatever it is written in.
    for src_root in _product_roots():
        if not os.path.isdir(src_root):
            continue
        for p3 in _walk(src_root, ""):
            index_declarations(p3, "product")
        for other_path in _walk(src_root, ".tsx") + _walk(src_root, ".ts"):
            try:
                source_text = _slurp(other_path)
            except OSError:
                continue
            product["routes"] += re.findall(r"path=[\"\']([/][\w/:-]*)", source_text)
            product["storage_keys"] += re.findall(r"localStorage\.(?:get|set|remove)Item\(\s*[\"\'`]([\w.:-]+)", source_text)
            product["storage_keys"] += re.findall(r"[\"\'`]([a-z][\w-]{2,}-[\w.-]+)[\"\'`]", source_text)
            product["api_paths"] += re.findall(r"[\"\'`](/api/v\d[\w/{}-]*)", source_text)
            # What the product declares, and the line it declares it on.
            #
            # Only routes, storage keys and API paths were indexed here, so a
            # question about anything else in the product — a constant, a
            # function, a type — came back "nothing in the map mentions this",
            # which is worse than silence: it says the absence is real. Watched
            # on one run, an agent asked the map three times about a constant
            # that is on line 31 of a file two directories away, was told it did
            # not exist, and spent the next forty turns grepping. It was right
            # to.
            _rel = os.path.relpath(other_path, src_root)
            for pattern in (
                r"^\s*export\s+(?:default\s+)?const\s+([A-Za-z_$][\w$]*)",
                r"^\s*export\s+(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)",
                r"^\s*export\s+(?:default\s+)?class\s+([A-Za-z_$][\w$]*)",
                r"^\s*export\s+(?:type|interface)\s+([A-Za-z_$][\w$]*)",
                r"^\s*(?:export\s+)?enum\s+([A-Za-z_$][\w$]*)",
            ):
                for rebuilt_map in re.finditer(pattern, source_text, re.MULTILINE):
                    source_line = source_text[:rebuilt_map.start()].count("\n") + 1
                    DEFINITIONS.setdefault(rebuilt_map.group(1), f"{other_path}:{source_line}")
                    # No end: this is a regex over a file the walk has not
                    # parsed, and the pattern has seen the line the name is on
                    # and nothing that says where the declaration stops.
                    record_span(rebuilt_map.group(1), other_path, source_line, None,
                                _kind_of(rebuilt_map.group(0), rebuilt_map.group(1)))
    product = {entry_key: sorted(set(entry_value))[:120] for entry_key, entry_value in product.items()}

    # Locators the page objects actually drive, and the timing constants that
    # decide how long anything waits. Both are grepped constantly and neither
    # can be guessed.
    locators: dict[str, list[str]] = {}
    timings: dict[str, list[str]] = {}
    for _p in _walk(repo, ""):
        index_declarations(_p, "suite")
    for rel in page_objects + list(steps) + drivers:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        loc = re.findall(r"^([A-Z_0-9]*(?:XPATH|SELECTOR|LOCATOR|CSS)[A-Z_0-9]*)\s*=\s*(.+)$",
                         source_text, re.MULTILINE)
        if loc:
            locators[rel] = [f"{entry_key} = {entry_value.strip()[:90]}" for entry_key, entry_value in loc[:25]]
        tim = re.findall(r"^([A-Z_0-9]*(?:TIMEOUT|SETTLE|WAIT|RETRY|BUDGET|DEADLINE|POLL)[A-Z_0-9]*)\s*=\s*(.+)$",
                         source_text, re.MULTILINE)
        if tim:
            timings[rel] = [f"{entry_key} = {entry_value.strip()[:60]}" for entry_key, entry_value in tim[:25]]

    # behave's own configuration: defaults nobody states out loud.
    behave_cfg = {}
    for symbol_name in ("behave.ini", "setup.cfg", "tox.ini", "pytest.ini", ".behaverc"):
        full_path = os.path.join(repo, symbol_name)
        if os.path.exists(full_path):
            try:
                behave_cfg[symbol_name] = _slurp(full_path)[:2000]
            except OSError:
                continue

    # The suite's coverage document: ticket -> scenarios, maintained by hand and
    # the only place the traceability lives.
    coverage_docs = {}
    for other_path in _walk(repo, ".md"):
        rel = os.path.relpath(other_path, repo)
        if "coverage" not in rel.lower():
            continue
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        coverage_docs[rel] = {
            "tickets": sorted(set(re.findall(r"\b(APF-\d+)\b", body_text)))[:120],
            "headings": re.findall(r"^#{1,3}\s+(.+)$", body_text, re.MULTILINE)[:40],
        }

    # How the environment is brought up and proven ready.
    env_setup = {}
    for rel in scripts:
        base = os.path.basename(rel)
        if not any(entry_key in base for entry_key in ("preflight", "portal_rebuild", "start", "health",
                                       "reset_env", "watchdog")):
            continue
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        env_setup[rel] = {
            "flags": sorted(set(re.findall(r"--[a-z][a-z0-9-]+", source_text)))[:20],
            "urls": sorted(set(re.findall(r"https?://[\w.:%-]+", source_text)))[:12],
            "ports": sorted(set(re.findall(r":(\d{4,5})\b", source_text)))[:12],
        }

    # The backend a test can call directly, and the data it seeds.
    backend = {"endpoints": [], "tables": [], "seed_scripts": []}
    for rel in list(steps) + list(helpers if "helpers" in dir() else []):
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        backend["endpoints"] += re.findall(r"[\"\'`](/api/v\d[\w/{}.-]*)", source_text)
        backend["tables"] += re.findall(r"\bFROM\s+([a-z_][\w.]*)", source_text, re.IGNORECASE)
    backend["seed_scripts"] = [outcome for outcome in scripts
                               if any(entry_key in os.path.basename(outcome)
                                      for entry_key in ("seed", "fixture", "snapshot", "data"))][:12]
    backend = {key_item: (sorted(set(entry_value))[:40] if isinstance(entry_value, list) else entry_value)
               for key_item, entry_value in backend.items()}

    # The API-level suite, which is not the UI suite and has its own entry point.
    api_tests = [os.path.relpath(other_path, repo) for other_path in _walk(repo, ".feature")
                 if "/api" in "/" + os.path.relpath(other_path, repo).lower()][:40]

    # Repository conventions, from the tests repo itself.
    conventions = {}
    for symbol_name in ("CONTRIBUTING.md", "README.md", "AGENTS.md", "CLAUDE.md"):
        full_path = os.path.join(repo, symbol_name)
        if os.path.exists(full_path):
            try:
                conventions[symbol_name] = _slurp(full_path)[:1500]
            except OSError:
                continue

    # What past runs measured: how long each scenario takes and how often it
    # failed. The suite writes junit on every scoped run, and nobody has ever
    # read it back — so every branch guesses at cost and stability instead of
    # knowing which scenario is a twenty-minute one. Where to look is
    # `WAWE_JUNIT_DIRS` (os.pathsep separated); by default the repository's
    # own report directories plus `/runs`, a well-known mount for a scoped
    # run's output. Never `/tmp`: it is shared with everything else that runs
    # on the machine, so reading it made the map depend on whatever another
    # process happened to leave behind rather than on this repository, and
    # walking all of it on every build was slow besides.
    history: dict[str, dict] = {}
    # Read here and not once at import, unlike the other WAWE_ knobs: this one
    # is set per build by callers that build several in one process, the
    # golden fixtures among them, and a constant read at import would freeze
    # the first caller's answer onto every build after it.
    junit_env = os.getenv("WAWE_JUNIT_DIRS", "")
    junit_dirs = (junit_env.split(os.pathsep) if junit_env else
                  [os.path.join(repo, dir_name) for dir_name in
                   ("reports", "test-results", "junit", os.path.join("build", "test-results"))]
                  + ["/runs"])
    for root in junit_dirs:
        if not os.path.isdir(root):
            continue
        for base, dirs, files in os.walk(root):
            dirs[:] = [dir_name for dir_name in dirs if not dir_name.startswith(".")][:200]
            for function_node in files:
                if not function_node.endswith(".xml"):
                    continue
                try:
                    with open(os.path.join(base, function_node), encoding="utf-8", errors="replace") as handle:
                        body_text = handle.read(400000)
                except OSError:
                    continue
                for symbol_name, secs in re.findall(
                        r'<testcase[^>]*name="([^"]+)"[^>]*time="([\d.]+)"', body_text):
                    heading_text = history.setdefault(symbol_name, {"runs": 0, "total_s": 0.0, "failed": 0})
                    heading_text["runs"] += 1
                    heading_text["total_s"] += float(secs)
                for symbol_name in re.findall(
                        r'<testcase[^>]*name="([^"]+)"[^>]*>\s*<(?:failure|error)', body_text):
                    history.setdefault(symbol_name, {"runs": 0, "total_s": 0.0, "failed": 0})
                    history[symbol_name]["failed"] += 1
    history = {entry_key: {"runs": entry_value["runs"], "avg_s": round(entry_value["total_s"] / max(entry_value["runs"], 1)),
                   "failed": entry_value["failed"]}
               for entry_key, entry_value in sorted(history.items(),
                                  key=lambda pair: -pair[1]["total_s"])[:120]}

    # A README in a directory is that directory explaining itself, which beats
    # anything inferred from the files in it. Every one of them is carried.
    dir_readmes = {}
    for base, _dirs, files in _tree(repo):
        for function_node in files:
            if function_node.lower() not in ("readme.md", "readme.rst", "readme.txt"):
                continue
            rel = os.path.relpath(os.path.join(base, function_node), repo)
            try:
                body_text = _slurp(os.path.join(base, function_node))
            except OSError:
                continue
            first = next((lineno_value.strip() for lineno_value in body_text.splitlines()
                          if lineno_value.strip() and not lineno_value.startswith("#")), "")
            dir_readmes[os.path.dirname(rel) or "."] = {
                "path": rel,
                "summary": first[:300],
                "headings": re.findall(r"^#{1,3}\s+(.+)$", body_text, re.MULTILINE)[:12],
            }

    # ---- the state of the suite itself, not just its shape ----------------
    # Duplicates: two modules declaring the same phrase, or phrases that differ
    # only by their placeholders and wording. This is why a branch writes a step
    # that already exists, three modules away.
    def _norm(token_text: str) -> str:
        token_text = re.sub(r"\{[^}]*\}", "{}", token_text.lower())
        token_text = re.sub(r"[\"\']", "", token_text)
        return re.sub(r"\s+", " ", token_text).strip()

    by_norm: dict[str, list] = {}
    for rel, texts in steps.items():
        for token_text in texts:
            by_norm.setdefault(_norm(token_text), []).append((rel, token_text))
    duplicates = {entry_key: entry_value for entry_key, entry_value in by_norm.items()
                  if len({outcome for outcome, _ in entry_value}) > 1 or len(entry_value) > 1}

    # Exact collisions are rare — behave refuses to start on an ambiguous step,
    # so the suite cannot hold two identical phrases. The costly duplicates are
    # the near ones: "select targeting value {x}" beside "choose the targeting
    # value {x}" in another module. Those are found by comparing word sets, and
    # they are the reason a branch writes a step that already exists.
    STOP = {"the", "a", "an", "is", "are", "to", "of", "in", "on", "for", "and", "{}"}

    def _tokens(token_text: str) -> frozenset:
        # Placeholders count: "…data" and "…data {summary}" ask for different
        # things, and calling them duplicates sends an agent to reuse a step
        # that checks less than the scenario needs. So the arity travels with
        # the word set rather than being normalised away.
        words = frozenset(word for word in re.findall(r"[a-z]+", _norm(token_text)) if word not in STOP)
        return words | {f"__args{token_text.count('{')}"}

    item_list = [(rel, token_text, _tokens(token_text)) for rel, texts in steps.items() for token_text in texts]
    item_list = [member for member in item_list if len(member[2]) >= MIN_GROUP_ITEM_LENGTH]
    buckets: dict[str, list] = {}
    for rel, token_text, toks in item_list:
        for word in sorted(toks)[:3]:
            buckets.setdefault(word, []).append((rel, token_text, toks))
    near: list[dict] = []
    seen_pairs = set()
    for group in buckets.values():
        if len(group) > MAX_GROUP_SIZE:
            continue
        for index in range(len(group)):
            for inner_index in range(index + 1, len(group)):
                first_item, block_text = group[index], group[inner_index]
                if first_item[0] == block_text[0] and first_item[1] == block_text[1]:
                    continue
                lookup_key = tuple(sorted((first_item[1], block_text[1])))
                if lookup_key in seen_pairs:
                    continue
                inter = len(first_item[2] & block_text[2])
                union = len(first_item[2] | block_text[2])
                if union and inter / union >= MIN_JACCARD_OVERLAP:
                    seen_pairs.add(lookup_key)
                    if first_item[1] == block_text[1] and first_item[0] == block_text[0]:
                        continue
                    near.append({"a": first_item[1], "a_in": first_item[0], "b": block_text[1], "b_in": block_text[0],
                                 "similarity": round(inter / union, 2)})
    near_duplicates = sorted(near, key=lambda dir_name: -dir_name["similarity"])[:80]

    # Which helper or page-object method each step function actually calls: the
    # graph an agent otherwise rebuilds by reading a module top to bottom.
    call_graph: dict[str, list] = {}
    for rel in steps:
        full = os.path.join(repo, rel)

        def _call_graph_of(full=full, rel=rel):
            tree = _parse_source(full)
            if tree is None:
                return {}
            matches = {}
            for node in tree.body:
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                calls = sorted({char_item.func.attr for char_item in ast.walk(node)
                                if isinstance(char_item, ast.Call) and isinstance(char_item.func, ast.Attribute)})
                if calls:
                    matches[f"{os.path.basename(rel)}:{node.name}"] = calls[:12]
            return matches

        call_graph.update(_cached(full, "call_graph", _call_graph_of))
    call_graph = dict(list(call_graph.items())[:STEP_GRAPH_KEYS])

    # What a finished run leaves behind, and where.
    artefacts = {}
    for rel in list(steps) + envs + scripts + drivers:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        for rebuilt_map in re.findall(r"[\"\']([\w./-]*(?:report|screenshot|junit|allure|video|trace|log)[\w./-]*)[\"\']",
                             source_text, re.IGNORECASE):
            if "/" in rebuilt_map or rebuilt_map.endswith((".xml", ".json", ".html", ".png", ".log")):
                artefacts.setdefault(rebuilt_map, [])
                if rel not in artefacts[rebuilt_map]:
                    artefacts[rebuilt_map].append(rel)
    artefacts = {entry_key: entry_value[:3] for entry_key, entry_value in list(artefacts.items())[:40]}

    # Unused: a phrase no feature ever says, and a public page-object method
    # nothing calls. Both are dead weight an agent reads and imitates.
    feature_text = ""
    for rel in features:
        try:
            feature_text += _slurp(os.path.join(repo, rel)).lower()
        except OSError:
            continue
    unused_steps = {}
    for rel, texts in steps.items():
        dead = [token_text for token_text in texts
                if re.sub(r"\{[^}]*\}", "", token_text).strip().lower()[:35] not in feature_text]
        if dead:
            unused_steps[rel] = dead[:20]

    suite_src = feature_text
    for rel in list(steps) + page_objects + drivers:
        try:
            suite_src += _slurp(os.path.join(repo, rel))
        except OSError:
            continue
    unused_api = {}
    for rel, methods in api.items():
        dead = [match for match in methods
                if suite_src.count("." + match.split(".", 1)[1].split("(")[0]) <= 1]
        if dead:
            unused_api[rel] = dead[:20]

    # Debts the suite already admits to.
    debts = {}
    for rel in list(steps) + page_objects + list(features) + drivers + envs:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        matches = _lines_matching(source_text, ('@skip', '@wip', 'fixme', 'hack', 'todo', 'xxx'), 6)
        if matches:
            debts[rel] = [element.strip()[:140] for element in matches]

    # Who changed what, and which ticket brought which scenario.
    git_history, ticket_links = {}, {}
    # Only the call is guarded, and only for what running git can actually do
    # to it: no git on the path, no repository, a log that takes longer than a
    # minute. The parse below used to sit inside the same try, so a KeyError
    # or a ValueError in it returned a silently empty history on a repository
    # that has one, and nothing said so because main() prints counts, not
    # sections.
    log = ""
    try:
        # Decoded here rather than by the locale. text=True alone decodes with
        # locale.getpreferredencoding(), so under LC_ALL=C a commit by an
        # author whose name is not ASCII raised UnicodeDecodeError out of
        # subprocess itself, which no handler named and which ended the build.
        # A name this cannot decode is worth a replacement character in the
        # map, not the loss of the map.
        log = subprocess.run(
            ["git", "-C", repo, "log", "--since=90.days", "--name-only",
             "--pretty=format:%H|%an|%ad|%s", "--date=short"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, check=False).stdout
    except (OSError, subprocess.SubprocessError, ValueError):  # a map without history is still a map
        log = ""
    current_item = None
    for source_line in log.splitlines():
        if "|" in source_line and len(source_line.split("|")) >= MIN_TABLE_COLUMNS:
            heading_text, who, when, subj = source_line.split("|", 3)
            current_item = {"who": who, "when": when, "subject": subj}
            for token_text in re.findall(r"\b([A-Z]{2,6}-\d+)\b", subj):
                ticket_links.setdefault(token_text, {"subject": subj, "files": []})
                current_item["ticket"] = token_text
        elif source_line.strip() and current_item:
            git_history.setdefault(source_line.strip(), []).append(
                f"{current_item['when']} {current_item['who']}: {current_item['subject'][:60]}")
            if current_item.get("ticket"):
                ticket_links[current_item["ticket"]]["files"].append(source_line.strip())
    # How often each file was touched, before the lists are cut. `git_history`
    # keeps five commit lines a file because it is there to show a reader the
    # latest few; the count is a different question and the cut destroyed the
    # answer to it. `--hot` multiplies a rank score by this, and multiplying
    # by a five that means "five or more" ranked every busy file the same.
    git_commits = {entry_key: len(entry_value) for entry_key, entry_value in git_history.items()}
    git_history = {entry_key: entry_value[:5] for entry_key, entry_value in
                   sorted(git_history.items(), key=lambda pair: -len(pair[1]))[:40]}
    # The same forty files the lists are cut to, so the two keys describe one
    # set and a reader never finds a count for a file the section omits.
    git_commits = {entry_key: git_commits[entry_key] for entry_key in git_history}
    ticket_links = {entry_key: {"subject": entry_value["subject"], "files": sorted(set(entry_value["files"]))[:8]}
                    for entry_key, entry_value in list(ticket_links.items())[:40]}

    # What the suite runs on, and how CI runs it.
    deps = {}
    for symbol_name in ("requirements.txt", "pyproject.toml", "uv.lock", "Pipfile", "package.json"):
        full_path = os.path.join(repo, symbol_name)
        if os.path.exists(full_path):
            try:
                body_text = _slurp(full_path)
            except OSError:
                continue
            deps[symbol_name] = sorted(set(re.findall(
                r"^\s*[\"\']?([A-Za-z][\w.-]+)[\"\']?\s*[=><~^]{1,2}\s*[\"\']?([\d][\w.+-]*)",
                body_text, re.MULTILINE)))[:40]
    ci_section = {}
    for base, _dirs, files in _tree(repo):
        rel = os.path.relpath(base, repo)
        if not any(entry_key in rel for entry_key in (".github", ".gitlab", "ci", "pipelines")):
            continue
        for function_node in files:
            if not function_node.endswith((".yml", ".yaml")):
                continue
            try:
                body_text = _slurp(os.path.join(base, function_node))
            except OSError:
                continue
            ci_section[os.path.join(rel, function_node)] = {
                "jobs": re.findall(r"^\s{0,4}([a-z][\w-]*):\s*$", body_text, re.MULTILINE)[:12],
                "runs": re.findall(r"(?:behave|pytest|run_[\w]+\.sh)[^\n]{0,60}", body_text)[:6],
            }

    # Required environment, without values: what must be set for anything to run.
    required_env = sorted({node_count for node_count, files in env_names.items()
                           if any(file_path.endswith(".envrc") for file_path in files)})[:60]

    # How a test gets in: the login path, the tokens, whatever stands in for a
    # human at the SSO screen. A branch that has to work this out reads three
    # modules before its first click.
    helpers_paths = list((helpers or {}).keys())
    auth = {}
    for rel in list(steps) + envs + page_objects + drivers + helpers_paths:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        hits = _lines_matching(source_text, ('auth', 'cognito', 'cookie', 'log_in', 'login', 'okta', 'session', 'sign_in', 'sso', 'token'), 4)
        if hits:
            auth[rel] = [heading_text.strip()[:130] for heading_text in hits]
    auth = dict(list(auth.items())[:12])

    # What must not run at the same time as something else. Shared fixtures,
    # singletons, ports, files and the scenarios that say so themselves.
    concurrency = {"shared_state": [], "serial_tags": [], "notes": []}
    for rel in list(steps) + envs + page_objects:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        for rebuilt_map in re.findall(r"^([A-Z_0-9]+)\s*=\s*(?:\{|\[|dict\(|list\()", source_text, re.MULTILINE):
            concurrency["shared_state"].append(f"{os.path.basename(rel)}:{rebuilt_map}")
        for rebuilt_map in _lines_matching(source_text, ('lock', 'mutex', 'not.thread.safe', 'serial', 'shared', 'singleton'), 2):
            concurrency["notes"].append(f"{os.path.basename(rel)}: {rebuilt_map.strip()[:110]}")
    concurrency["serial_tags"] = sorted({token_text for file_path in features.values() for token_text in file_path["tags"]
                                         if any(entry_key in token_text.lower() for entry_key in
                                                ("serial", "isolated", "nonparallel", "single"))})
    concurrency = {entry_key: (entry_value[:20] if isinstance(entry_value, list) else entry_value) for entry_key, entry_value in concurrency.items()}

    # Failure signatures the suite already knows how to read.
    failure_signatures = {}
    for rel in list(steps) + page_objects + drivers + envs:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        for msg in re.findall(r"(?:assert[^,\n]*,\s*|raise \w+\(\s*)f?[\"\']([^\"\']{25,140})",
                              source_text)[:6]:
            failure_signatures.setdefault(msg.strip(), []).append(os.path.basename(rel))
    failure_signatures = {entry_key: sorted(set(entry_value))[:3]
                          for entry_key, entry_value in list(failure_signatures.items())[:60]}

    # The values a test may safely use, taken from the data the suite ships.
    safe_data = {}
    for rel in data_files[:40]:
        try:
            with open(os.path.join(repo, rel), encoding="utf-8", errors="replace") as handle:
                body_text = handle.read(20000)
        except OSError:
            continue
        ids = re.findall(r"[\"\'](?:id|productId|lineItemId|o1_?product)[\"\']\s*:\s*[\"\']?(\w{3,})",
                         body_text, re.IGNORECASE)[:20]
        if ids:
            safe_data[rel] = sorted(set(ids))[:20]
    for rel in list(features)[:60]:
        try:
            body_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        nums = re.findall(r"\b(\d{4,7})\b", body_text)
        if nums:
            safe_data.setdefault("used in features", [])
            safe_data["used in features"] = sorted(set(safe_data["used in features"] + nums))[:40]

    # Which steps are slow, not just which scenarios: from the same junit the
    # history came from, matched back to the phrases that own the time.
    slow_steps = {}
    for symbol_name, meta in list(history.items())[:120]:
        for rel, texts in steps.items():
            for token_text in texts:
                lookup_key = re.sub(r"\{[^}]*\}", "", token_text).strip()[:30].lower()
                if lookup_key and lookup_key in symbol_name.lower():
                    current_item = slow_steps.setdefault(token_text, {"avg_s": 0, "seen": 0,
                                                    "module": os.path.basename(rel)})
                    current_item["avg_s"] = max(current_item["avg_s"], meta["avg_s"])
                    current_item["seen"] += 1
    slow_steps = dict(sorted(slow_steps.items(), key=lambda key_value: -key_value[1]["avg_s"])[:30])

    # What the tags mean, where anyone wrote it down.
    tag_meaning = {}
    for rel in (docs or {}):
        try:
            body_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        for tag, sense in re.findall(r"[`@](\w[\w.-]{2,})[`]?\s*[—:-]\s*([^\n]{10,120})", body_text)[:40]:
            tag_meaning.setdefault(tag, sense.strip())

    # Locators the suite itself marks as fragile or dead.
    fragile = {}
    for rel, item_list in locators.items():
        flagged = [element for element in item_list
                   if re.search(r"(?:deprecated|fragile|flaky|legacy|fallback|old)", element, re.IGNORECASE)]
        if flagged:
            fragile[rel] = flagged[:8]

    # Which product component owns which test id.
    testid_owners = {}
    for root in _product_roots():
        if not os.path.isdir(root):
            continue
        for other_path in _walk(root, ".tsx"):
            try:
                source_text = _slurp(other_path)
            except OSError:
                continue
            for tid in set(re.findall(r"data-testid=[\"\'{]{1,2}([\w:.-]+)", source_text)):
                testid_owners.setdefault(tid, os.path.basename(other_path))
    testid_owners = dict(list(testid_owners.items())[:200])

    # The rules corpus the agents are held to, by name. RULES_REPO is read
    # here rather than at import for the same reason RUN_DIR and RUNS_API_READ
    # are: `main()` writes all three into the environment from its own flags
    # before it calls this, so the environment is the channel the flag travels
    # down and a constant read at import would be read before the flag was
    # parsed. It is a channel worth replacing with parameters, and doing that
    # is a change to what `build()` is called with, not to where it reads.
    rules_corpus = []
    for root in (os.getenv("RULES_REPO", "/rules"), os.path.join(repo, ".cursor", "rules")):
        if not os.path.isdir(root):
            continue
        for base, dirs, files in os.walk(root):
            dirs[:] = [dir_name for dir_name in dirs if not skipped(base, dir_name)]
            rules_corpus += [os.path.splitext(file_path)[0] for file_path in files if file_path.endswith(".mdc")]
    rules_corpus = sorted(set(rules_corpus))[:200]

    # Interface strings the assertions depend on.
    ui_strings = []
    for root in _product_roots():
        if not os.path.isdir(root):
            continue
        for other_path in (_walk(root, ".tsx") + _walk(root, ".ts"))[:400]:
            try:
                source_text = _slurp(other_path)
            except OSError:
                continue
            ui_strings += re.findall(r">\s*([A-Z][A-Za-z ]{4,40})\s*<", source_text)
    ui_strings = sorted(set(ui_strings))[:150]

    # The infrastructure the suite talks to: compose files, service names, the
    # ports and health endpoints that decide whether anything can run at all.
    infra = {}
    for base, _dirs, files in _tree(repo):
        for function_node in files:
            if not re.match(r"(docker-)?compose.*\.ya?ml$|Dockerfile.*", function_node):
                continue
            rel = os.path.relpath(os.path.join(base, function_node), repo)
            try:
                body_text = _slurp(os.path.join(base, function_node))
            except OSError:
                continue
            infra[rel] = {
                "services": re.findall(r"^\s{2}([a-z][\w-]*):\s*$", body_text, re.MULTILINE)[:20],
                "ports": sorted(set(re.findall(r"(\d{2,5}):(?:\d{2,5})", body_text)))[:15],
                "health": re.findall(r"(?:healthcheck|test:)\s*(.{0,80})", body_text)[:4],
            }
    for rel in scripts:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        health = re.findall(r"https?://[\w.:%-]*/(?:health|healthz|health_check|ping)[\w/]*", source_text)
        if health:
            infra.setdefault("health endpoints", {"services": [], "ports": [], "health": []})
            infra["health endpoints"]["health"] = sorted(set(
                infra["health endpoints"]["health"] + health))[:12]

    # Columns, not just table names: what a data test is allowed to assert on.
    schemas = {}
    for sql_path in list(steps) + list(_walk(repo, ".sql")):
        rel = os.path.relpath(sql_path, repo) if os.path.isabs(sql_path) else sql_path
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        for tbl, cols in re.findall(r"SELECT\s+(.{5,300}?)\s+FROM\s+([a-z_][\w.]*)",
                                    source_text, re.IGNORECASE | re.DOTALL)[:20]:
            symbol_name = cols.strip()
            fields = [candidate.strip().split()[-1] for candidate in tbl.split(",")][:12]
            schemas.setdefault(symbol_name, set()).update(file_path for file_path in fields if re.match(r"^\w+$", file_path))
    schemas = {entry_key: sorted(entry_value)[:20] for entry_key, entry_value in list(schemas.items())[:25]}

    # Who owns what, where the repository says so.
    owners = {}
    for symbol_name in ("CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS"):
        full_path = os.path.join(repo, symbol_name)
        if os.path.exists(full_path):
            try:
                with open(full_path, encoding="utf-8", errors="replace") as handle:
                    for raw_line in handle:
                        source_line = raw_line.strip()
                        if source_line and not source_line.startswith("#"):
                            pieces = source_line.split()
                            owners[pieces[0]] = pieces[1:][:4]
            except OSError:
                pass

    # How the environments differ, from the branches the code takes on ENV.
    env_differences = {}
    for rel in list(steps) + envs + scripts:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        hits = _lines_matching(source_text, ('dev', 'envs==s"\':uat', 'local', 'prod'), 4)
        if hits:
            env_differences[rel] = [heading_text.strip()[:120] for heading_text in hits]
    env_differences = dict(list(env_differences.items())[:15])

    # What past runs of this pipeline already found in this product.
    past_bugs = []
    base_url = os.getenv("RUNS_API_READ", "")
    if base_url:
        # The guard covers the call and the decode of what came back, which is
        # a stranger's bytes: a network error, a timeout, an HTTP error, or a
        # body that is not JSON. It used to cover the loop too, so an endpoint
        # answering ["a", "b"] instead of a list of objects raised an
        # AttributeError on row.get and the section came back empty with no
        # message. A row that is not an object is skipped now, and named
        # types are the ones caught.
        map_rows = []
        try:
            with _http_opener().open(f"{base_url}/r/runs?limit=40",
                                     timeout=10) as resp:
                map_rows = json.loads(resp.read().decode() or "[]")
        # URLError is an OSError, so naming it added nothing. HTTPException is
        # not, and it is what an endpoint that answers something other than
        # HTTP raises: a BadStatusLine from a socket on the wrong port ended
        # the whole build, on a flag whose entire purpose is optional history.
        except (OSError, http.client.HTTPException, ValueError):  # the map is built with or without history
            map_rows = []
        if not isinstance(map_rows, list):
            map_rows = []
        past_bugs.extend({"run": map_row.get("id"), "ticket": map_row.get("ticket"),
                          "verdict": map_row.get("verdict"),
                          "summary": (map_row.get("summary") or "")[:160]}
                         for map_row in map_rows
                         if isinstance(map_row, dict) and map_row.get("verdict"))
    past_bugs = past_bugs[:20]

    # Visual baselines a comparison could use.
    baselines = [os.path.relpath(other_path, repo) for other_path in
                 _walk(repo, ".png") + _walk(repo, ".jpg")
                 if any(entry_key in "/" + os.path.relpath(other_path, repo).lower()
                        for entry_key in ("baseline", "expected", "golden", "snapshot"))][:40]

    # How a feature file is written here, by example.
    feature_style = {}
    for rel in list(features)[:1]:
        try:
            body_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        feature_style = {
            "sample": rel,
            "first_scenario": "\n".join(body_text.splitlines()[:40])[:1200],
            "uses_outlines": "Scenario Outline" in body_text,
            "example_headers": re.findall(r"^\s*\|(.+)\|\s*$", body_text, re.MULTILINE)[:3],
        }

    # Not every suite is behave. A pytest suite keeps its cases in functions and
    # its shared setup in fixtures; a JS suite keeps them in describe/it blocks.
    # Both are indexed the same way, so this script is worth running on a
    # repository that has never heard of Gherkin.
    pytest_tests: dict[str, list] = {}
    fixtures: dict[str, list] = {}
    markers: list = []
    for other_path in _walk(repo, ".py"):
        rel = os.path.relpath(other_path, repo)
        base = os.path.basename(other_path)
        if not (base.startswith("test_") or base.endswith("_test.py") or base == "conftest.py"):
            continue

        def _pytest_of(other_path=other_path):
            tree = _parse_source(other_path)
            if tree is None:
                return {"cases": [], "fixs": [], "markers": []}
            cases, fixs, marks = [], [], []
            for ast_node in ast.walk(tree):
                if not isinstance(ast_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                decs = []
                for dir_name in ast_node.decorator_list:
                    file_path = dir_name.func if isinstance(dir_name, ast.Call) else dir_name
                    decs.append(getattr(file_path, "attr", "") or getattr(file_path, "id", ""))
                if ast_node.name.startswith("test"):
                    cases.append(ast_node.name + (f" [{', '.join(decs)}]" if decs else ""))
                    marks += [element for element in decs if element not in ("parametrize", "fixture")]
                elif "fixture" in decs:
                    fixs.append(ast_node.name)
            return {"cases": cases, "fixs": fixs, "markers": marks}

        pytest_found = _cached(other_path, "pytest_ast", _pytest_of)
        if pytest_found["cases"]:
            pytest_tests[rel] = pytest_found["cases"][:30]
        if pytest_found["fixs"]:
            fixtures[rel] = pytest_found["fixs"][:30]
        markers += pytest_found["markers"]

    js_tests: dict[str, list] = {}
    for ext in (".spec.ts", ".spec.js", ".test.ts", ".test.js"):
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            try:
                body_text = _slurp(other_path)
            except OSError:
                continue
            names = re.findall(r"(?:describe|it|test)\s*\(\s*[\"\'`]([^\"\'`]{3,80})", body_text)
            if names:
                js_tests[rel] = names[:25]

    test_config = {}
    for symbol_name in ("pytest.ini", "pyproject.toml", "playwright.config.ts",
                 "jest.config.js", "package.json"):
        full_path = os.path.join(repo, symbol_name)
        if not os.path.exists(full_path):
            continue
        try:
            body_text = _slurp(full_path)
        except OSError:
            continue
        hits = [line_no.strip() for line_no in body_text.splitlines()
                if re.search(r"(?:testpaths|markers|addopts|testDir|testMatch|scripts|timeout)", line_no)][:8]
        if hits:
            test_config[symbol_name] = hits

    # The rest of the runners a repository might use. Each one is read for the
    # same three things: where its cases live, what they are called, and what
    # its shared setup is — so this script is worth running before anyone has
    # said which framework the suite uses.
    other_suites: dict[str, dict] = {}

    cypress = {}
    for ext in (".cy.ts", ".cy.js", ".e2e.ts", ".e2e.js"):
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            try:
                body_text = _slurp(other_path)
            except OSError:
                continue
            cypress[rel] = re.findall(r"(?:describe|it|context)\s*\(\s*[\"\'`]([^\"\'`]{3,80})",
                                      body_text)[:20]
    if cypress:
        other_suites["cypress"] = dict(list(cypress.items())[:30])

    robot = {}
    for other_path in _walk(repo, ".robot"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        cases = re.findall(r"^(\S.+)$", body_text.split("*** Test Cases ***")[-1], re.MULTILINE)[:20] \
            if "*** Test Cases ***" in body_text else []
        kws = re.findall(r"^(\S.+)$", body_text.split("*** Keywords ***")[-1], re.MULTILINE)[:20] \
            if "*** Keywords ***" in body_text else []
        robot[rel] = {"tests": [candidate.strip() for candidate in cases][:15],
                      "keywords": [entry_key.strip() for entry_key in kws][:15]}
    if robot:
        other_suites["robot"] = dict(list(robot.items())[:20])

    jvm = {}
    for ext in (".java", ".kt"):
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            try:
                body_text = _slurp(other_path)
            except OSError:
                continue
            cases = re.findall(r"@(?:Test|ParameterizedTest)[^\n]*\n\s*(?:public\s+)?\w[\w<>\[\] ]*\s+(\w+)\s*\(",
                               body_text)
            glue = re.findall(r"@(?:Given|When|Then|And)\s*\(\s*[\"\']([^\"\']{5,90})", body_text)
            if cases or glue:
                jvm[rel] = {"tests": cases[:20], "step_glue": glue[:20]}

    # Cucumber outside Python: the glue is the same idea in every language —
    # a phrase bound to a function — and a .feature file does not say which
    # language implements it, so all of them are read.
    for ext in (".scala",):
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            try:
                body_text = _slurp(other_path)
            except OSError:
                continue
            cases = re.findall(r'(?:test|it|should)\s*\(\s*[\"\']([^\"\']{3,90})', body_text)
            glue = re.findall(r'(?:Given|When|Then|And)\s*\(\s*[\"\']([^\"\']{5,90})', body_text)
            if cases or glue:
                jvm[rel] = {"tests": cases[:20], "step_glue": glue[:20]}
    if jvm:
        other_suites["jvm"] = dict(list(jvm.items())[:40])

    # cucumber-js and friends: step glue written in TypeScript or JavaScript.
    cucumber_js = {}
    for ext in (".ts", ".js", ".tsx", ".mjs"):
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            if any(entry_key in "/" + rel.lower() for entry_key in ("node_modules", "/dist/", "/build/")):
                continue
            try:
                body_text = _slurp(other_path)
            except OSError:
                continue
            glue = re.findall(
                r"\b(?:Given|When|Then|defineStep)\s*\(\s*(?:/([^/]{5,90})/|[\"\'`]([^\"\'`]{5,90}))",
                body_text)
            phrases = [first_item or block_text for first_item, block_text in glue]
            if phrases:
                cucumber_js[rel] = phrases[:25]
    if cucumber_js:
        other_suites["cucumber-js"] = dict(list(cucumber_js.items())[:40])

    go_tests = {}
    for other_path in _walk(repo, "_test.go"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        go_tests[rel] = re.findall(r"^func\s+(Test\w+|Benchmark\w+|Fuzz\w+)\s*\(", body_text, re.MULTILINE)[:25]
    if go_tests:
        other_suites["go"] = dict(list(go_tests.items())[:30])

    rspec = {}
    for other_path in _walk(repo, "_spec.rb"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        rspec[rel] = re.findall(r"(?:describe|context|it)\s+[\"\']([^\"\']{3,80})", body_text)[:20]
    if rspec:
        other_suites["rspec"] = dict(list(rspec.items())[:30])

    # The remaining runners. Same three questions each: where the cases live,
    # what they are called, what binds a phrase to code.
    dotnet = {}
    for ext in (".cs",):
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            try:
                body_text = _slurp(other_path)
            except OSError:
                continue
            cases = re.findall(r"\[(?:Fact|Theory|Test|TestMethod)\][\s\S]{0,200}?\b(\w+)\s*\(", body_text)[:20]
            glue = re.findall(r"\[(?:Given|When|Then)\(@?[\"\']([^\"\']{5,90})", body_text)[:20]
            if cases or glue:
                dotnet[rel] = {"tests": cases, "step_glue": glue}
    if dotnet:
        other_suites["dotnet"] = dict(list(dotnet.items())[:30])

    php = {}
    for other_path in _walk(repo, ".php"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        cases = re.findall(r"function\s+(test\w+)\s*\(", body_text)[:20]
        glue = re.findall(r"@(?:Given|When|Then)\s+(.{5,90})", body_text)[:20]
        if cases or glue:
            php[rel] = {"tests": cases, "step_glue": [group_items.strip() for group_items in glue]}
    if php:
        other_suites["php"] = dict(list(php.items())[:30])

    rust = {}
    for other_path in _walk(repo, ".rs"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        cases = re.findall(r"#\[(?:test|tokio::test)\]\s*(?:async\s+)?fn\s+(\w+)", body_text)[:20]
        if cases:
            rust[rel] = cases
    if rust:
        other_suites["rust"] = dict(list(rust.items())[:30])

    swift = {}
    for other_path in _walk(repo, ".swift"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        cases = re.findall(r"func\s+(test\w+)\s*\(", body_text)[:20]
        if cases:
            swift[rel] = cases
    if swift:
        other_suites["swift"] = dict(list(swift.items())[:30])

    ruby_cucumber = {}
    for other_path in _walk(repo, ".rb"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        glue = re.findall(r"^(?:Given|When|Then)\s*[(/]\s*[\"\'/]?([^\"\'/\n]{5,90})", body_text, re.MULTILINE)[:20]
        if glue:
            ruby_cucumber[rel] = glue
    if ruby_cucumber:
        other_suites["cucumber-ruby"] = dict(list(ruby_cucumber.items())[:30])

    declarative = {}
    for ext, kind in ((".feature", "karate"), (".spec", "gauge"), (".yaml", "k6/gatling")):
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            low = rel.lower()
            if kind == "karate" and "karate" not in low:
                continue
            if kind == "gauge" and "/specs/" not in "/" + low:
                continue
            if kind.startswith("k6") and not any(entry_key in low for entry_key in ("k6", "gatling", "perf", "load")):
                continue
            declarative.setdefault(kind, []).append(rel)
    for kind, files in declarative.items():
        other_suites[kind] = {file_path: [] for file_path in files[:20]}

    # Contracts, schemas and the machinery around them.
    contracts = {"openapi": [], "graphql": [], "migrations": [], "mocks": [],
                 "feature_flags": [], "i18n": [], "images": [], "secret_paths": []}
    for base, _dirs, files in _tree(repo):
        for function_node in files:
            rel = os.path.relpath(os.path.join(base, function_node), repo)
            low = rel.lower()
            full = os.path.join(base, function_node)
            if function_node.endswith((".yaml", ".yml", ".json")) and any(
                    entry_key in low for entry_key in ("openapi", "swagger", "api-spec")):
                contracts["openapi"].append(rel)
            elif function_node.endswith((".graphql", ".gql")):
                contracts["graphql"].append(rel)
            elif "/migrations/" in "/" + low or re.match(r"V\d+__|^\d{3,}_", function_node):
                contracts["migrations"].append(rel)
            elif any(entry_key in low for entry_key in ("wiremock", "mockserver", "/mocks/", "msw", "handlers")):
                contracts["mocks"].append(rel)
            elif any(entry_key in low for entry_key in ("feature-flag", "featureflag", "flags.")):
                contracts["feature_flags"].append(rel)
            elif any(entry_key in low for entry_key in ("/locales/", "/i18n/", "messages_", "translation")):
                contracts["i18n"].append(rel)
            if function_node.startswith("docker-compose") or function_node == "Dockerfile":
                try:
                    body_text = _slurp(full)
                except OSError:
                    continue
                contracts["images"] += re.findall(r"(?:image|FROM)\s*:?\s*([\w./-]+:[\w.-]+)", body_text)[:20]
    for rel in list(steps) + scripts + envs:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        contracts["secret_paths"] += re.findall(
            r"(?:vault|secretsmanager|ssm|aws_secret|SecretId)\W{1,4}([\w/.-]{4,60})", source_text, re.IGNORECASE)[:10]
    contracts = {entry_key: sorted(set(entry_value))[:30] for entry_key, entry_value in contracts.items()}

    # Contracts are worth reading, not just listing: an agent asserting on an
    # endpoint wants the endpoint, not the name of a file that mentions one.
    contract_details = {"endpoints": [], "graphql": [], "migration_tables": [],
                        "i18n_keys": [], "flags": []}
    for rel in contracts.get("openapi", []):
        try:
            body_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        if rel.endswith(".json"):
            try:
                document = json.loads(body_text)
                for path_, ops in (document.get("paths") or {}).items():
                    for method in ops:
                        contract_details["endpoints"].append(f"{method.upper()} {path_}")
            except ValueError:
                pass
        else:
            current_item = None
            for source_line in body_text.splitlines():
                rebuilt_map = re.match(r"^\s{2}(/[\w/{}.-]+):\s*$", source_line)
                if rebuilt_map:
                    current_item = rebuilt_map.group(1)
                elif current_item and re.match(r"^\s{4}(get|post|put|patch|delete):", source_line):
                    contract_details["endpoints"].append(
                        f"{source_line.strip().rstrip(':').upper()} {current_item}")
    for rel in contracts.get("graphql", []):
        try:
            body_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        contract_details["graphql"] += re.findall(
            r"^\s*(?:type|input|enum|interface)\s+(\w+)", body_text, re.MULTILINE)[:40]
    for rel in contracts.get("migrations", []):
        try:
            body_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        for tbl, cols in re.findall(r"CREATE TABLE(?:\s+IF NOT EXISTS)?\s+([\w.\"]+)\s*\(([^;]{0,600})",
                                    body_text, re.IGNORECASE):
            names = re.findall(r"^\s*[\"`]?(\w+)[\"`]?\s+\w", cols, re.MULTILINE)[:15]
            contract_details["migration_tables"].append(f"{tbl.strip()}({', '.join(names)})")
    for rel in contracts.get("i18n", [])[:10]:
        try:
            with open(os.path.join(repo, rel), encoding="utf-8", errors="replace") as handle:
                body_text = handle.read(60000)
        except OSError:
            continue
        contract_details["i18n_keys"] += re.findall(r'[\"\'](\w[\w.-]{2,40})[\"\']\s*:', body_text)[:40]
    for rel in contracts.get("feature_flags", [])[:10]:
        try:
            with open(os.path.join(repo, rel), encoding="utf-8", errors="replace") as handle:
                body_text = handle.read(40000)
        except OSError:
            continue
        contract_details["flags"] += re.findall(r'[\"\'](\w[\w._-]{2,50})[\"\']\s*[:=]', body_text)[:40]
    contract_details = {entry_key: sorted(set(entry_value))[:60] for entry_key, entry_value in contract_details.items()}

    # Which tags each CI job actually runs.
    ci_tags = {}
    for path in (ci_section or {}):
        try:
            body_text = _slurp(os.path.join(repo, path))
        except OSError:
            continue
        tg2 = re.findall(r"--tags[= ]+([^\s\"\']+)", body_text)
        if tg2:
            ci_tags[path] = sorted(set(tg2))[:12]

    # ---- the codebase itself, test suite or not -------------------------
    # Everything above assumes the repository exists to test something. Most do
    # not. What follows is true of any codebase and is what a newcomer — or an
    # agent on its first turn — asks before anything else.
    LANG = {".py": "Python", ".ts": "TypeScript", ".tsx": "TypeScript",
            ".js": "JavaScript", ".jsx": "JavaScript", ".go": "Go",
            ".java": "Java", ".kt": "Kotlin", ".scala": "Scala", ".rb": "Ruby",
            ".rs": "Rust", ".cs": "C#", ".php": "PHP", ".swift": "Swift",
            ".c": "C", ".h": "C", ".cpp": "C++", ".hpp": "C++", ".sh": "Shell",
            ".sql": "SQL", ".proto": "Protobuf", ".md": "Markdown"}
    languages: dict[str, int] = {}
    for _base, _dirs, files in _tree(repo):
        for function_node in files:
            lang = LANG.get(os.path.splitext(function_node)[1])
            if lang:
                languages[lang] = languages.get(lang, 0) + 1
    languages = dict(sorted(languages.items(), key=lambda pair: -pair[1]))

    # Where execution starts, by every convention that says so.
    map_entry = {}
    for rel in ("main.py", "app.py", "manage.py", "__main__.py", "index.ts",
                "index.js", "src/index.ts", "src/main.ts", "main.go", "cmd",
                "Makefile", "package.json", "Cargo.toml", "go.mod", "Dockerfile"):
        full_path = os.path.join(repo, rel)
        if not os.path.exists(full_path):
            continue
        if rel == "package.json":
            try:
                pkg = json.loads(_slurp(full_path))
                map_entry["package.json scripts"] = list((pkg.get("scripts") or {}).items())[:15]
            except (OSError, ValueError):
                pass
        elif rel == "Makefile":
            try:
                body_text = _slurp(full_path)
            except OSError:
                body_text = ""
            map_entry["make targets"] = re.findall(r"^([a-zA-Z][\w.-]*):(?!=)", body_text, re.MULTILINE)[:20]
        elif rel == "Dockerfile":
            try:
                body_text = _slurp(full_path)
            except OSError:
                body_text = ""
            cmds = re.findall(r"^(?:CMD|ENTRYPOINT)\s+(.+)$", body_text, re.MULTILINE)[:4]
            if cmds:
                map_entry["container starts with"] = cmds
        else:
            map_entry[rel] = ["present"]
    for other_path in _walk(repo, ".go"):
        rel = os.path.relpath(other_path, repo)
        if os.path.basename(other_path) == "main.go":
            map_entry.setdefault("go binaries", []).append(rel)
    map_entry = {entry_key: entry_value[:15] if isinstance(entry_value, list) else entry_value for entry_key, entry_value in map_entry.items()}

    # The public surface of the code itself: what other code may call.
    exports: dict[str, list] = {}
    for other_path in _walk(repo, ".py"):
        rel = os.path.relpath(other_path, repo)
        if "/test" in "/" + rel or "/steps/" in "/" + rel:
            continue

        def _exports_of(other_path=other_path):
            tree = _parse_source(other_path)
            if tree is None:
                return []
            return [number.name for number in tree.body
                    if isinstance(number, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                    and not number.name.startswith("_")]

        names = _cached(other_path, "exports_py", _exports_of)
        if names:
            exports[rel] = names[:20]
    for ext in (".ts", ".tsx", ".js"):
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            if any(entry_key in "/" + rel for entry_key in ("node_modules", "/dist/", ".spec.", ".test.")):
                continue
            try:
                body_text = _slurp(other_path)
            except OSError:
                continue
            names = re.findall(r"export\s+(?:default\s+)?(?:async\s+)?"
                               r"(?:function|class|const|interface|type)\s+(\w+)", body_text)
            if names:
                exports[rel] = names[:20]
    for other_path in _walk(repo, ".go"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        names = re.findall(r"^func\s+(?:\([^)]*\)\s*)?([A-Z]\w+)", body_text, re.MULTILINE)
        names += re.findall(r"^type\s+([A-Z]\w+)", body_text, re.MULTILINE)
        if names:
            exports[rel] = sorted(set(names))[:20]
    exports = dict(sorted(exports.items(), key=lambda kv_pair: -len(kv_pair[1]))[:60])

    # HTTP surface: the routes this codebase serves, in whatever framework.
    routes_served = []
    for other_path in _walk(repo, ".py") + _walk(repo, ".ts") + _walk(repo, ".js") \
            + _walk(repo, ".go") + _walk(repo, ".java") + _walk(repo, ".rb"):
        rel = os.path.relpath(other_path, repo)
        if any(entry_key in "/" + rel for entry_key in ("node_modules", "/dist/")):
            continue
        body_text = _slurp(other_path)
        served_in = os.path.basename(rel)
        routes_served.extend(
            f"{verb.upper()} {route}  ({served_in})"
            for verb, route in re.findall(
                r"@(?:app|router|blueprint|bp)\.(get|post|put|patch|delete)\(\s*[\"\']([^\"\']+)",
                body_text, re.IGNORECASE))
        routes_served.extend(
            f"{verb.upper()} {route}  ({served_in})"
            for verb, route in re.findall(
                r"(?:app|router)\.(get|post|put|patch|delete)\(\s*[\"\'`]([^\"\'`]+)", body_text))
        routes_served.extend(
            f"{route}  ({served_in})"
            for route in re.findall(r"(?:HandleFunc|Handle)\(\s*[\"\']([^\"\']+)", body_text))
        routes_served.extend(
            f"{route}  ({served_in})"
            for route in re.findall(
                r"@(?:Get|Post|Put|Patch|Delete|RequestMapping)\w*\(\s*[\"\']([^\"\']+)", body_text))
        routes_served.extend(
            f"{verb.upper()} {route}  ({served_in})"
            for verb, route in re.findall(
                r"^\s*(get|post|put|patch|delete)\s+[\"\']([^\"\']+)", body_text, re.MULTILINE))
    routes_served = sorted(set(routes_served))[:80]

    # The data model, in whatever ORM.
    models = {}
    for other_path in _walk(repo, ".py"):
        rel = os.path.relpath(other_path, repo)
        body_text = _slurp(other_path)
        for cls in re.findall(r"class\s+(\w+)\s*\((?:[\w.]*(?:Base|Model|Document)[\w.]*)\)", body_text):
            fields = re.findall(r"^\s{4}(\w+)\s*[:=]\s*(?:Column|models\.|Field|mapped_column)", body_text, re.MULTILINE)
            models[f"{cls} ({os.path.basename(rel)})"] = sorted(set(fields))[:15]
    for other_path in _walk(repo, ".prisma"):
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        for symbol_name, fields in re.findall(r"model\s+(\w+)\s*\{([^}]*)\}", body_text):
            models[f"{symbol_name} (prisma)"] = re.findall(r"^\s*(\w+)\s+\w", fields, re.MULTILINE)[:15]
    models = dict(list(models.items())[:30])

    # How the top-level packages depend on each other, and the import line
    # in each file that says so.
    import_graph: dict[str, set] = {}
    import_sites: dict = {}
    tops = {dir_name for dir_name in os.listdir(repo)
            if os.path.isdir(os.path.join(repo, dir_name)) and not skipped(repo, dir_name)}
    for other_path in _walk(repo, ".py") + _walk(repo, ".ts") + _walk(repo, ".js"):
        rel = os.path.relpath(other_path, repo)
        top = rel.split(os.sep)[0]
        if top not in tops:
            continue
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        for mod in re.finditer(r"(?:^from\s+([\w.]+)|^import\s+([\w.]+)|from\s+[\"\']([^\"\']+))",
                               body_text, re.MULTILINE):
            symbol_name = (mod.group(1) or mod.group(2) or mod.group(3)) \
                .lstrip("./").split(".")[0].split("/")[0]
            if symbol_name in tops and symbol_name != top:
                import_graph.setdefault(top, set()).add(symbol_name)
                # The line as well as the pair, for the `imports` rows of
                # `xrefs`: this key is a summary of who depends on whom, and
                # a row that could not say which line said so would be that
                # summary written out again in seven fields. One row per file
                # per package, at the first line that imports it.
                site = (top, symbol_name, other_path)
                import_sites.setdefault(
                    site, body_text.count("\n", 0, mod.start()) + 1)
    import_graph = {entry_key: sorted(entry_value)[:10] for entry_key, entry_value in sorted(import_graph.items())[:25]}

    # Monorepo layout, if this is one.
    workspaces = []
    pkg_json = os.path.join(repo, "package.json")
    if os.path.exists(pkg_json):
        try:
            pkg = json.loads(_slurp(pkg_json))
            workspaces_section = pkg.get("workspaces")
            workspaces = (workspaces_section.get("packages") if isinstance(workspaces_section, dict) else workspaces_section) or []
        except (OSError, ValueError):
            pass
    for symbol_name in ("pnpm-workspace.yaml", "lerna.json", "turbo.json", "go.work", "Cargo.toml"):
        if os.path.exists(os.path.join(repo, symbol_name)):
            workspaces.append(symbol_name)

    # ---- the rest of what a codebase is ---------------------------------
    def _read(rel: str, limit: int = 200000) -> str:
        return _slurp(os.path.join(repo, rel), limit)

    code_files = [
        os.path.relpath(os.path.join(base, function_node), repo)
        for base, _dirs, files in _tree(repo)
        for function_node in files
        if function_node.endswith((".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".java", ".kt",
                        ".rb", ".rs", ".cs", ".yaml", ".yml", ".tf", ".proto",
                        ".xml", ".json", ".md", ".sh", ".sql", ".ex", ".exs",
                        ".dart", ".sol", ".vue", ".svelte", ".rego", ".jmx",
                        ".bicep", ".pp", ".avsc", ".thrift", ".wsdl", ".ipynb"))
        or function_node in ("Jenkinsfile", "Makefile", "Dockerfile", "Rakefile",
                  "BUILD", "BUILD.bazel", "WORKSPACE", "CMakeLists.txt",
                  "pom.xml", "build.sbt", "Gemfile", "Procfile")
    ]

    # Everything below that is a function of the file list and nothing
    # else is an extractor; read `extract/__init__.py` for the rule.
    ctx = extract.Ctx(repo=repo, code_files=code_files, read=_read)

    messaging, grpc_services, schedules = {}, {}, {}
    k8s, iac, cache_keys = {}, {}, []
    permissions, observability, error_types = {}, {"metrics": [], "log_fields": [], "spans": []}, {}
    cli_commands, frontend = {}, {"components": [], "stores": [], "hooks": []}
    adrs, coverage, hotspots, dep_licenses = [], {}, [], {}

    for rel in code_files:
        body_text = _read(rel)
        if not body_text:
            continue
        base_name = os.path.basename(rel)
        low = rel.lower()

        topics = re.findall(r"(?:topic|queue|exchange|subject|channel)\W{1,4}[\"\']([\w.\-/]{3,60})[\"\']",
                            body_text, re.IGNORECASE)[:10]
        if topics:
            messaging.setdefault(rel, [])
            messaging[rel] = sorted(set(messaging[rel] + topics))[:12]

        if rel.endswith(".proto"):
            for svc, block in re.findall(r"service\s+(\w+)\s*\{([^}]*)\}", body_text):
                grpc_services[svc] = re.findall(r"rpc\s+(\w+)", block)[:20]

        cron = re.findall(r"[\"\']?((?:[\d*/,\-]+\s+){4}[\d*/,\-]+)[\"\']?", body_text)[:6]
        dag = re.findall(r"(?:DAG|schedule_interval|@daily|@hourly|CronJob|crontab)\W{0,4}([\w@*/ ,\-:]{3,40})",
                         body_text)[:6]
        if cron or dag:
            schedules[rel] = sorted(set(cron + dag))[:8]

        if rel.endswith((".yaml", ".yml")) and re.search(r"^kind:\s*\w+", body_text, re.MULTILINE):
            kinds = re.findall(r"^kind:\s*(\w+)", body_text, re.MULTILINE)
            names = re.findall(r"^\s{2}name:\s*([\w.-]+)", body_text, re.MULTILINE)
            k8s[rel] = {"kinds": sorted(set(kinds))[:8], "names": sorted(set(names))[:8]}

        if rel.endswith(".tf"):
            iac[rel] = re.findall(r'^resource\s+"([\w.-]+)"\s+"([\w.-]+)"', body_text, re.MULTILINE)[:15]

        cache_keys += re.findall(r"(?:redis|cache)\w*\.(?:get|set|setex|hset|expire)\(\s*[\"\'`f]{0,2}([\w:{}.\-]{3,50})",
                                 body_text, re.IGNORECASE)[:10]

        perms = re.findall(r"(?:@(?:requires?|has_perm|roles?|scope|authorize)\w*\(\s*[\"\']([^\"\']{2,40})"
                           r"|PERMISSION\w*\s*=\s*[\"\']([^\"\']{2,40}))", body_text)
        perms = [first_item or block_text for first_item, block_text in perms][:10]
        if perms:
            permissions[rel] = sorted(set(perms))[:12]

        observability["metrics"] += re.findall(r"(?:Counter|Gauge|Histogram|Summary|metrics?\.\w+)\(\s*[\"\']([\w.:_-]{3,60})",
                                               body_text)[:8]
        observability["spans"] += re.findall(r"(?:start_span|start_as_current_span|tracer\.\w+)\(\s*[\"\']([\w.:_-]{3,60})",
                                             body_text)[:8]
        observability["log_fields"] += re.findall(r"log\w*\.(?:info|warn|error|debug)\([^)]*?[\"\'](\w{3,30})[\"\']\s*:",
                                                  body_text)[:8]

        for exc in re.findall(r"class\s+(\w*(?:Error|Exception)\w*)\s*[\(:]", body_text)[:10]:
            error_types.setdefault(exc, os.path.basename(rel))

        cmds = re.findall(r"@(?:click|app|cli)\.command\(\s*(?:[\"\']([^\"\']+)[\"\'])?", body_text)[:10]
        cmds += re.findall(r"add_parser\(\s*[\"\']([^\"\']+)", body_text)[:10]
        cmds += re.findall(r"Use:\s*[\"\']([\w -]+)", body_text)[:10]
        cmds = [candidate for candidate in cmds if candidate]
        if cmds:
            cli_commands[rel] = sorted(set(cmds))[:12]

        if rel.endswith((".tsx", ".jsx")):
            comp = re.findall(r"(?:export\s+(?:default\s+)?(?:function|const)\s+)([A-Z]\w+)", body_text)[:10]
            frontend["components"] += [f"{candidate} ({base_name})" for candidate in comp]
        if re.search(r"create(?:Store|Slice)|configureStore|zustand|useReducer", body_text):
            frontend["stores"].append(rel)
        frontend["hooks"] += re.findall(r"export\s+(?:default\s+)?(?:function|const)\s+(use[A-Z]\w+)", body_text)[:10]

        if ("/adr" in "/" + low or re.match(r"^\d{3,4}-", base_name)) and rel.endswith(".md"):
            title = next((text_line.strip("# ").strip() for text_line in body_text.splitlines() if text_line.startswith("#")), base_name)
            adrs.append(f"{rel} — {title[:90]}")

        if base_name in ("coverage.xml", "lcov.info", "coverage-summary.json"):
            pct = re.findall(r'line-rate="([\d.]+)"|"pct"\s*:\s*([\d.]+)|LF:(\d+)', body_text)[:3]
            coverage[rel] = [next(element for element in token_text if element) for token_text in pct] if pct else ["present"]

        if base_name in ("package.json", "requirements.txt", "go.mod", "Cargo.toml", "pom.xml"):
            dep_licenses[rel] = re.findall(r"[\"\']?license[\"\']?\s*[:=]\s*[\"\']?([\w.\-+ ]{2,30})",
                                           body_text, re.IGNORECASE)[:8]

    for rel in code_files:
        try:
            size = os.path.getsize(os.path.join(repo, rel))
        except OSError:
            continue
        if rel.endswith((".py", ".ts", ".tsx", ".js", ".go", ".java", ".rb", ".cs")):
            hotspots.append((rel, size))
    hotspots = [f"{completed} ({string_item // 1024} KB)" for completed, string_item in
                sorted(hotspots, key=lambda pair: -pair[1])[:20]]

    observability = {entry_key: sorted(set(entry_value))[:30] for entry_key, entry_value in observability.items()}
    cache_keys = sorted(set(cache_keys))[:30]
    frontend = {entry_key: (sorted(set(entry_value))[:30] if isinstance(entry_value, list) else entry_value)
                for entry_key, entry_value in frontend.items()}

    # Function-level call graph across files: who calls what, beyond imports.
    # One parse per file gathers both the names it defines and the raw call
    # names inside each of them; resolving those against every file's
    # definitions has to wait until all of them have been read, so it happens
    # in a second, parse-free pass below.
    func_calls: dict[str, list] = {}
    # Every edge the two passes below write, one row each, before either
    # cap: the table `call_graph_files` is rendered from, and the one
    # `call_graph_stats` counts. `declares` rows join them at the end of the
    # build, where `spans` is finished.
    xrefs: list = []

    def _full(rel_path: str) -> str:
        """One repository-relative path of the call graph as `xrefs` spells it.

        The call graph works in paths relative to the repository and `xrefs`
        is absolute throughout, so a `calls` row's `file` matches the
        `declares` row for the file it names and the table joins to itself.
        A plain join, not a test on the path first: everything handed to this
        comes out of the call graph, and the call graph has one spelling.
        """
        return os.path.join(repo, rel_path)
    defined_at: dict[str, str] = {}
    # Every indexed file that declares a name, per language group. A name one
    # file declares has one home and the `(file)` half of an edge is a fact; a
    # name two files declare has two homes, the edge names both of them and
    # the trailing `?` says the map is choosing between them.
    homes_py: dict[str, set] = {}
    # The same for classes, which is what a base name in a `class D(Base)`
    # line has to be looked up in: `self.add(...)` inside `D` reaches `Base`,
    # and `Base` lives in a file.
    class_homes_py: dict[str, set] = {}
    homes_tsjs: dict[str, set] = {}
    homes_go: dict[str, set] = {}
    # Per language: how many callee names the walk looked at, how many it
    # could place in a file at all, how many of those had more than one file
    # to choose from, and how many cross-file edges it wrote, plain and
    # marked. `call_graph_stats` below. The first three are properties of the
    # tree that was read; `edges` and `marked` are properties of the graph
    # that was written.
    call_stats: dict[str, dict] = {}

    def _stats(lang: str) -> dict:
        """One language's counter row, created the first time it is asked for."""
        return call_stats.setdefault(lang, {"sites": 0, "resolved": 0,
                                            "ambiguous": 0, "edges": 0,
                                            "marked": 0})

    def _count(lang: str, symbol_name: str, homes: dict) -> str:
        """Record one callee name against `lang`, and return its edge mark.

        `""` where at most one file declares the name, `"?"` where several do
        and an edge to it therefore names all of them.
        """
        row_cells = _stats(lang)
        row_cells["sites"] += 1
        where = homes.get(symbol_name) or ()
        if where:
            row_cells["resolved"] += 1
        if len(where) > 1:
            row_cells["ambiguous"] += 1
            return "?"
        return ""

    def _edge(lang: str, rel: str, func: str, symbol_name: str, where,
              *, resolution: str, source_line) -> None:
        """One cross-file edge: the row it writes, and the counter it moves.

        The row is the edge; `call_graph_files` is rendered from the rows
        below by `_graph_from_xrefs`, so there is one place a cross-file call
        is recorded and one place it is spelled. Every file in `where` is
        named, by basename and sorted, when it is spelled, so the edge a tree
        produces is the same string whatever order the walk read the files
        in. `os.walk` returns entries in directory order, so naming one file
        out of several made the byte a property of the filesystem.

        `resolution` is the rule that placed the edge, written by the rule
        itself where it settles the candidate list, and it is the only thing
        that says whether the edge is a choice: the mark, the null `file` and
        the counter the row moves are all read off it here, so a rule that
        forgot to clear one of them is a rule that cannot exist.
        """
        marked = resolution == "ambiguous"
        _stats(lang)["marked" if marked else "edges"] += 1
        xrefs.append({"subject": f"{_full(rel)}:{func}", "edge": "calls",
                      "object": symbol_name,
                      "file": (None if marked or len(where) != 1
                               else _full(min(where))),
                      "candidates": sorted(_full(word) for word in where),
                      "line": source_line, "resolution": resolution})

    def _edge_text(row_entry: dict) -> str:
        """One `calls` row as `call_graph_files` spells it.

        `charge (a.py)`, and `charge (a.py|b.py)?` where the row names more
        than one candidate: the same bytes 1.4.x wrote, from the row rather
        than beside it.
        """
        files = "|".join(sorted({os.path.basename(word)
                                 for word in row_entry["candidates"]}))
        mark = "?" if row_entry["resolution"] == "ambiguous" else ""
        return f"{row_entry['object']} ({files}){mark}"

    def _graph_from_xrefs(map_rows: list) -> dict:
        """`call_graph_files` from the `calls` rows, in the order they were
        written.

        A key is `<basename>:<func>`, which two files of one basename share,
        and a run of rows for one subject is one key's value: the later run
        replaces the earlier one, exactly as an assignment per function did.
        Rows for one subject are written together, so a run is a subject.
        """
        runs: list = []
        for map_row in map_rows:
            if map_row["edge"] != "calls":
                continue
            if runs and runs[-1][0] == map_row["subject"]:
                runs[-1][1].add(_edge_text(map_row))
            else:
                runs.append((map_row["subject"], {_edge_text(map_row)}))
        collected: dict = {}
        for subject, texts in runs:
            rel, _, func = subject.rpartition(":")
            collected[f"{os.path.basename(rel)}:{func}"] = sorted(texts)[:8]
        return collected

    def _module_target(module: str, level: int, rel: str):
        """A module, as `rel` writes it, as a path under the repository.

        A dotted module is a path: `_mapper.build`, imported at level 1 from
        `src/where_are_we/cli.py`, is `src/where_are_we/_mapper/build`. A
        relative import with no module part (`from . import x`) is the
        directory the importing file is in, which at the root of a checkout
        that is itself a package is the empty string, and that is a real
        answer rather than a missing one: `None` is what "no module was
        named" looks like.
        """
        pieces = [path_item for path_item in (module or "").split(".") if path_item]
        if not level:
            return "/".join(pieces) or None
        here = rel.replace(os.sep, "/").split("/")[:-1]
        parent_dir = level - 1
        if parent_dir > len(here):
            return None
        return "/".join(here[:len(here) - parent_dir] + pieces)

    def _module_homes(module: str, level: int, rel: str, where) -> set:
        """Which of `where` a module imported by `rel` names.

        A home is that module when its path is the module's path, either as
        the file itself or as the package's `__init__.py`. Where the module
        is a package written `from . import x`, its files are the ones
        directly inside that directory.
        """
        target = _module_target(module, level, rel)
        if target is None:
            return set()
        hits = set()
        for home in where:
            stem = home.replace(os.sep, "/")
            stem = stem.removesuffix(".py")
            if not target:
                if "/" not in stem:
                    hits.add(home)
            elif stem in (target, f"{target}/__init__") \
                    or stem.endswith((f"/{target}", f"/{target}/__init__")):
                hits.add(home)
        return hits

    def _module_is_here(module: str, level: int, rel: str, files,
                        homes=None) -> bool:
        """Whether the module `rel` imported is a module of this tree.

        A file that is the module, a package `__init__.py`, or a directory
        with indexed files under it, because a package this walk read is
        first-party whether or not it carries an `__init__.py`. `os`,
        `requests` and `datetime` are none of those.

        The directory is the weak half: it matches on the last part of the
        path at any depth, so `tests/fixtures/logging/` makes `import
        logging` look first-party. Where `homes` is given, the callee's
        candidate homes, a directory only counts when one of those homes is
        under it. A vendored `requests/__init__.py` declaring `get` matches
        as a file and never reaches this, and a `logging/` directory that
        declares no `info` no longer speaks for `logging.info(...)`.
        """
        target = _module_target(module, level, rel)
        if target is None:
            return False
        if not target:
            # The importing file's own directory, which holds the importing
            # file.
            return True
        if _module_homes(module, level, rel, files):
            return True
        inside = f"{target}/"

        def _under(path: str) -> bool:
            here = path.replace(os.sep, "/")
            return here.startswith(inside) or f"/{inside}" in here

        if not any(_under(file_path) for file_path in files):
            return False
        return homes is None or any(_under(heading_text) for heading_text in homes)

    raw_calls_by_rel: dict[str, dict] = {}
    for rel in code_files:
        if not rel.endswith(".py"):
            continue
        full = os.path.join(repo, rel)

        def _func_calls_of(rel=rel):
            try:
                tree = ast.parse(_read(rel))
            except (SyntaxError, ValueError):
                return {"defs": [], "calls": {}, "names": {}, "imports": {},
                        "mods": {}, "refrom": {}, "aliases": {}, "recv": {},
                        "made": {}, "classes": {}, "owner": {}, "at": {}}
            # What this file says it means by a name. `imports` is every
            # `from MOD import name`; `aliases` is what an import binds that a
            # `NAME.attr()` call can be read through, recorded as
            # `[module, level, package]`. Both spellings bind one: `import os`
            # binds `os`, and `from os import path` binds `path` to the module
            # `os.path`. `package` is the part before the imported name, and
            # it is what says whether the binding is a module of this tree at
            # all: `os` is not, `.config` is, and `from .config import
            # settings` is then left alone, because what it binds may be an
            # object rather than a module and an object's method is not
            # something this pass can place.
            # `refrom` is the third table and the narrowest: every module a
            # `from MOD import name` line takes `name` from, under the name it
            # binds, and only where the line renames nothing. It is what says
            # where a file that carries a name but does not declare it got it
            # from, so `mapper.py`'s `from ._mapper.build import build` leads
            # to the file that has the `def`. Every such line is kept, because
            # a module written twice in a `try`/`except ImportError` pair (this
            # package writes each of its own imports both ways) offers two
            # spellings and either may be the one that resolves.
            imports, aliases, refrom = {}, {}, {}
            for tree_node in ast.walk(tree):
                if isinstance(tree_node, ast.ImportFrom):
                    package = tree_node.module or ""
                    for alias in tree_node.names:
                        imports[alias.asname or alias.name] = [package, tree_node.level]
                        aliases[alias.asname or alias.name] = [
                            f"{package}.{alias.name}" if package else alias.name,
                            tree_node.level, package]
                        if alias.asname in (None, alias.name):
                            # `from M import name` and the redundant
                            # `from M import name as name`, which is how a
                            # typed package spells a deliberate re-export.
                            source_line = [package, tree_node.level]
                            lines = refrom.setdefault(alias.name, [])
                            if source_line not in lines:
                                lines.append(source_line)
                elif isinstance(tree_node, ast.Import):
                    for alias in tree_node.names:
                        if alias.asname:
                            aliases[alias.asname] = [alias.name, 0, alias.name]
                        elif "." not in alias.name:
                            aliases[alias.name] = [alias.name, 0, alias.name]
            # What each class in the file holds, and which class a method
            # name belongs to, so `self.name(...)` can be answered by the
            # class the method is in. A method name two classes in one file
            # both declare belongs to neither as far as this table is
            # concerned: `?` is what "the file says two things" looks like.
            classes, owner = {}, {}
            for tree_node in ast.walk(tree):
                if not isinstance(tree_node, ast.ClassDef):
                    continue
                # How the base was written, kept rather than flattened to
                # a name: `class D(Base)` is answered by what this file
                # imports as `Base`, `class D(other.Base)` by what it imports
                # as `other`, and `class D(Generic[T])` by nothing at all.
                bases = []
                for block_text in tree_node.bases:
                    if isinstance(block_text, ast.Name):
                        bases.append(["n", block_text.id])
                    elif isinstance(block_text, ast.Attribute) \
                            and isinstance(block_text.value, ast.Name):
                        bases.append(["a", block_text.value.id, block_text.attr])
                    else:
                        bases.append(["?"])
                methods = sorted({entry_key.name for entry_key in tree_node.body if isinstance(
                    entry_key, (ast.FunctionDef, ast.AsyncFunctionDef))})
                classes[tree_node.name] = {"bases": bases, "methods": methods}
                for method in methods:
                    owner[method] = ("?" if owner.get(method, tree_node.name)
                                     != tree_node.name else tree_node.name)
            # Which function each function is written inside, so a nested one
            # can be told what the name it never binds itself holds: `seen =
            # set()` in the enclosing function is what `seen.add(word)` inside
            # the nested `add` is calling. An explicit stack rather than
            # recursion, because the depth here is the depth of the file's
            # syntax tree.
            holder_of = {}
            pending = [(tree, None)]
            while pending:
                tree_node, holder = pending.pop()
                for child in ast.iter_child_nodes(tree_node):
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        holder_of[child] = holder
                        pending.append((child, child))
                    else:
                        pending.append((child, holder))

            defs, calls, names, mods, recv, made, location = [], {}, {}, {}, {}, {}, {}
            built_of, recv_of = {}, {}
            for tree_node in ast.walk(tree):
                if not isinstance(tree_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                defs.append(tree_node.name)
                targets, bare, reported, on_what, built = set(), set(), {}, {}, {}
                # The first line this function calls each name on, which is
                # the line an `xrefs` row carries. The first rather than any:
                # a name called three times is one edge, and the earliest
                # site is the one a reader finds by reading downwards.
                first = {}

                def note_call(callee: str, lineno: int, first=first) -> None:
                    was = first.get(callee)
                    if was is None or lineno < was:
                        first[callee] = lineno

                for candidate in ast.walk(tree_node):
                    for bound, shape in _bound_shapes(candidate):
                        built.setdefault(bound, set()).add(shape)
                    if not isinstance(candidate, ast.Call):
                        continue
                    if isinstance(candidate.func, ast.Name):
                        targets.add(candidate.func.id)
                        bare.add(candidate.func.id)
                        note_call(candidate.func.id, candidate.lineno)
                    elif isinstance(candidate.func, ast.Attribute):
                        targets.add(candidate.func.attr)
                        note_call(candidate.func.attr, candidate.lineno)
                        # What the call was made on: a bare name, the shape
                        # a `setdefault` handed back, or `?` for a receiver
                        # nothing written here places.
                        on_what.setdefault(candidate.func.attr, set()).add(
                            _receiver_token(candidate.func.value))
                        through = aliases.get(getattr(candidate.func.value, "id", ""))
                        if through:
                            affected = reported.setdefault(candidate.func.attr, [])
                            if through not in affected:
                                affected.append(through)
                calls[tree_node.name] = sorted(token_text for token_text in targets if token_text)
                names[tree_node.name] = sorted(block_text for block_text in bare if block_text)
                if reported:
                    mods[tree_node.name] = {entry_key: sorted(entry_value) for entry_key, entry_value in reported.items()}
                # Unconditionally, like `calls` and `names` above: two
                # functions of one name share a key here, and a later one
                # must replace an earlier one's tables rather than leave them
                # standing to be read beside its own calls.
                recv[tree_node.name] = {entry_key: sorted(entry_value) for entry_key, entry_value in on_what.items()}
                location[tree_node.name] = {entry_key: entry_value for entry_key, entry_value in sorted(first.items()) if entry_key}
                built_of[tree_node] = built
                recv_of[tree_node] = on_what
            for tree_node, built in built_of.items():
                # A name the function never binds is the enclosing function's,
                # so a nested `def add(word)` calling `seen.add(word)` is
                # calling the `seen = set()` written around it. A name it does
                # bind is its own, and the enclosing one is out of reach.
                whole, holder = dict(built), holder_of.get(tree_node)
                while holder is not None:
                    for bound, shapes in built_of.get(holder, {}).items():
                        whole.setdefault(bound, shapes)
                    holder = holder_of.get(holder)
                # Only the names something was actually called on are kept.
                # The rest is every local variable in the file, which this
                # pass has no question about and the parse cache would carry
                # around from build to build.
                asked = {outcome for group in recv_of.get(tree_node, {}).values()
                         for outcome in group}
                made[tree_node.name] = {entry_key: sorted(entry_value) for entry_key, entry_value in whole.items()
                                   if entry_key in asked}
            return {"defs": defs, "calls": calls, "names": names,
                    "imports": imports, "mods": mods, "refrom": refrom,
                    "aliases": aliases, "recv": recv, "made": made,
                    "classes": classes, "owner": owner, "at": location}

        _stats("python")
        # `func_edges_3`, because the record under this key now holds the
        # line each call was first made on as well, which is what an `xrefs`
        # row carries. The kind is part of the cache key, so a record whose
        # shape changed is a record this build recomputes; the alternative,
        # waiting for the version in the cache file's header to change, makes
        # the correctness of a stored record depend on a release number
        # moving in the same commit that changed its shape.
        func_info = _cached(full, "func_edges_3", _func_calls_of)
        raw_calls_by_rel[rel] = func_info
        for symbol_name in func_info["defs"]:
            defined_at.setdefault(symbol_name, rel)
            homes_py.setdefault(symbol_name, set()).add(rel)
        for class_name in func_info.get("classes") or ():
            class_homes_py.setdefault(class_name, set()).add(rel)
    # Every Python file the walk indexed, which is what says whether a module
    # a caller imported is a module of this tree at all. `ast`, `os` and
    # `requests` name no file here; `where_are_we.mapper` names one.
    py_files = set(raw_calls_by_rel)

    # Which indexed file a module names, answered once per build. The scan
    # behind it reads every Python file the walk indexed, and the answer
    # depends only on the module, the level and the directory the importing
    # file sits in, so a thousand callers of one facade ask it once between
    # them rather than a thousand times each, at each hop.
    _carrier_memo: dict = {}

    def _carriers(module: str, level: int, rel: str) -> set:
        """The indexed files a module named from `rel` resolves to."""
        lookup_key = (module, level, os.path.dirname(rel))
        matched = _carrier_memo.get(lookup_key)
        if matched is None:
            matched = _carrier_memo[lookup_key] = _module_homes(module, level, rel, py_files)
        return matched

    # And the walk over those files, per facade and name. Every caller of
    # `mapper.build(...)` asks the same question of `mapper.py`.
    _reexport_memo: dict = {}

    def _reexport_home(start: str, symbol_name: str, where: set,
                       flavour: str = "def") -> set:
        """The file a facade takes `name` from, following its import lines.

        `hooks.py` calls `mapper.build(...)`; `mapper.py` is a file of this
        tree that declares no `build` and carries
        `from ._mapper.build import build`, so the call reaches
        `_mapper/build.py` and the edge names that one file rather than every
        file with a `def build`.

        Three steps: the facade, a facade behind it, and one behind that, so
        `F -> G -> H -> I` resolves and a longer chain gives up rather than
        walking a repository. A module that names several homes, a module
        that names none, and a hop back to a file already visited each end
        the walk with the empty set, which is the caller's signal to keep the
        candidate list it already had.

        `where` is the name's homes, so it is a function of `name` and of
        which table those homes came from, and the answer is memoised on
        `(start, name, flavour)`. `flavour` is what keeps a class named
        `Store` and a function named `Store` from sharing an answer.
        """
        lookup_key = (start, symbol_name, flavour)
        if lookup_key in _reexport_memo:
            return _reexport_memo[lookup_key]
        visited, position_at = {start}, start
        answer: set = set()
        for _step in range(3):
            lines = ((raw_calls_by_rel.get(position_at) or {}).get("refrom") or {}).get(symbol_name)
            if not lines:
                break
            declares, carries = set(), set()
            for mod, lvl in lines:
                declares |= _module_homes(mod, lvl, position_at, where)
                carries |= _carriers(mod, lvl, position_at)
            if declares:
                if len(declares) == 1:
                    answer = declares
                break
            if len(carries) != 1:
                break
            position_at = next(iter(carries))
            if position_at in visited:
                break
            visited.add(position_at)
        _reexport_memo[lookup_key] = answer
        return answer

    def _is_builtin_here(rel: str, shape: str, aliases: dict) -> bool:
        """Whether one recorded binding shape really means a builtin here.

        A literal always does. A call to a bare name does when the name is
        one of the builtins and this tree has neither a definition nor an
        import of its own by that name, so a repository with a `def list` is
        believed about its own `list`. A call to `NAME.attr` does when `attr`
        is one of the container factories and `NAME` is bound to a module
        outside this tree, which is what makes `collections.defaultdict(...)`
        the standard library's and `models.Counter(...)` not.
        """
        if shape == "":
            return True
        if shape.startswith("n:"):
            symbol_name = shape[2:]
            bound = aliases.get(symbol_name)
            if symbol_name in _MAKES_A_BUILTIN:
                return symbol_name not in homes_py and bound is None
            return (symbol_name in _MAKES_A_STDLIB_CONTAINER and bound is not None
                    and not _module_is_here(bound[2], bound[1], rel, py_files))
        if shape.startswith("a:"):
            through, _, attr = shape[2:].partition(".")
            bound = aliases.get(through)
            return (attr in _MAKES_A_STDLIB_CONTAINER | _MAKES_A_BUILTIN
                    and bound is not None
                    and not _module_is_here(bound[2], bound[1], rel, py_files))
        return False

    def _class_homes(rel: str, details: dict, binder: str, class_name: str):
        """Which indexed files the base class `rel` named could be in.

        `None` where the file offers no evidence at all: a bare `Base` it
        never imported, or `other.Base` where nothing binds `other`. A name
        that matches a class somewhere in the tree is not evidence, and an
        edge written off one would be the map passing a guess off as a
        lookup.

        The module the import names is resolved the way a receiver is: the
        files it names that declare the class, and failing that, the one file
        it names read as a facade that re-exports it.
        """
        where = class_homes_py.get(class_name) or set()
        if binder == class_name:
            source_line = (details.get("imports") or {}).get(class_name)
            module, level = (source_line[0], source_line[1]) if source_line else (None, 0)
        else:
            bound = (details.get("aliases") or {}).get(binder)
            module, level = (bound[0], bound[1]) if bound else (None, 0)
        if module is None:
            return None
        hits = _module_homes(module, level, rel, where)
        if hits:
            return hits
        carriers = _carriers(module, level, rel)
        if len(carriers) == 1:
            return _reexport_home(next(iter(carriers)), class_name, where,
                                  "class")
        return set()

    def _self_home(rel: str, func_name: str, symbol_name: str):
        """Where `self.name(...)` or `cls.name(...)` inside a method goes.

        `None` where the class the method is in declares `name`, or a base of
        it declared in the same file does: the call stays inside the file and
        this graph is the cross-file one. Otherwise the files whose class of
        that base name declares it, one hop up, which is an answer when there
        is exactly one and the caller's cue to keep the candidate list
        otherwise.

        A base the file gives no import evidence for ends the whole question
        with the empty set. An unplaceable base may be the one that declares
        the name, so "exactly one of the bases declares it" is not something
        this can say once one of them is unreadable.
        """
        details = raw_calls_by_rel.get(rel) or {}
        classes = details.get("classes") or {}
        holder = (details.get("owner") or {}).get(func_name)
        mine = classes.get(holder) if holder and holder != "?" else None
        if mine is None:
            return set()
        if symbol_name in mine["methods"]:
            return None
        hits = set()
        for base in mine["bases"]:
            if base[0] == "n":
                beside = classes.get(base[1])
                if beside is not None:
                    if symbol_name in beside["methods"]:
                        return None
                    continue
                homes = _class_homes(rel, details, base[1], base[1])
            elif base[0] == "a":
                homes = _class_homes(rel, details, base[1], base[2])
            else:
                homes = None
            if homes is None:
                return set()
            for home in homes:
                there = ((raw_calls_by_rel.get(home) or {}).get("classes")
                         or {}).get(base[-1])
                if there and symbol_name in there["methods"]:
                    hits.add(home)
        return hits

    for rel, details in raw_calls_by_rel.items():
        imports = details.get("imports") or {}
        mods_by_func = details.get("mods") or {}
        bare_by_func = details.get("names") or {}
        recv_by_func = details.get("recv") or {}
        made_by_func = details.get("made") or {}
        aliases_here = details.get("aliases") or {}
        at_by_func = details.get("at") or {}
        for func_name, raw_targets in (details.get("calls") or {}).items():
            bare = set(bare_by_func.get(func_name) or ())
            mods = mods_by_func.get(func_name) or {}
            on_what = recv_by_func.get(func_name) or {}
            built = made_by_func.get(func_name) or {}
            at_here = at_by_func.get(func_name) or {}
            for symbol_name in raw_targets:
                where = homes_py.get(symbol_name) or set()
                # The rule that placed this edge, as far as the walk has got:
                # one file declares the name, or several do and nothing below
                # says which. Each rule that settles the list overwrites this
                # where it settles it, and there is no second variable saying
                # the same thing: `resolution == "ambiguous"` is the mark.
                resolution = ("ambiguous" if _count("python", symbol_name, homes_py)
                              else "sole_declarer")
                if not where:
                    continue
                if rel in where and (symbol_name in bare or len(where) == 1):
                    # A call inside the file that declares the name, and the
                    # graph is the cross-file one. Either this file is the
                    # name's only home, or the call is a plain name and a
                    # plain name reaches the local definition. An attribute
                    # call to a name other files also declare keeps its edge
                    # unless the receiver settles it below: what a receiver
                    # holds is not known here.
                    continue
                # Where the call names a module, what it names: the module
                # the name was imported from for a plain call, and every
                # module this function calls the name on for an attribute
                # call. `[module, level, package]`, the package being what
                # says whether the module belongs to this tree.
                # `said_from` is the rule that will have answered if one of
                # those modules settles the list, recorded here where the
                # table is chosen rather than worked out again from the same
                # condition further down.
                if symbol_name in bare:
                    from_mod = imports.get(symbol_name)
                    reported = [[from_mod[0], from_mod[1], from_mod[0]]] if from_mod else []
                    said_from = "import_line"
                else:
                    reported = mods.get(symbol_name) or []
                    said_from = "receiver_import"
                if reported and not any(_module_is_here(pkg, lvl, rel, py_files,
                                                    where)
                                    for _mod, lvl, pkg in reported):
                    # `ast.walk(...)`, `os.walk(...)`, `requests.get(...)`,
                    # `from os import path` and then `path.join(...)`: the
                    # caller bound every receiver it calls this name on to a
                    # module of a package no file of this tree is in. Whatever
                    # `walk` this tree declares, this call is not to it. The
                    # test is against every indexed file rather than against
                    # the name's homes, because a module that re-exports a
                    # name (`mapper.build`, defined in `_mapper/build.py`) is
                    # a file here and its edge is real.
                    continue
                # What the call was made on, when every site in this function
                # agrees and the function never calls the name plainly.
                affected = set(on_what.get(symbol_name) or ()) if symbol_name not in bare else set()

                def _built(token, rel=rel, built=built, aliases_here=aliases_here):
                    """Whether one receiver token is a builtin here.

                    A token beginning `=` carries its own shape, from a
                    `setdefault` whose second argument said what comes back.
                    Any other token is a name, and the shapes the function
                    bound it to are what answer, all of them.
                    """
                    if token.startswith("="):
                        return _is_builtin_here(rel, token[1:], aliases_here)
                    shapes = built.get(token)
                    return bool(shapes) and all(
                        _is_builtin_here(rel, shape, aliases_here)
                        for shape in shapes)

                if affected and all(_built(outcome) for outcome in affected):
                    # `out = set()` and then `out.add(key)`, `text = ""` and
                    # then `text.strip()`, `d.setdefault(k, set()).add(v)`:
                    # the function built the receiver itself, out of a
                    # builtin, so the method is the builtin's and no `def add`
                    # in this tree is what runs. A name the function also
                    # binds to something else is not this case, because one of
                    # its shapes is not a builtin.
                    continue
                if affected and affected <= {"self", "cls"}:
                    inherited = _self_home(rel, func_name, symbol_name)
                    if inherited is None:
                        # The class the method is in declares the name, or a
                        # base of it in the same file does. The call stays in
                        # the file and this graph is the cross-file one.
                        continue
                    if len(inherited) == 1:
                        # One base, in one other file, declares it. That is
                        # where the call lands.
                        where, resolution = inherited, "base_class"
                if resolution == "ambiguous":
                    # The caller named the module it meant. One home under the
                    # modules it named is an answer, not a guess.
                    hits: set = set()
                    for mod, lvl, _pkg in reported:
                        hits |= _module_homes(mod, lvl, rel, where)
                    if len(hits) == 1:
                        # The `from M import name` line of a plain call, and
                        # the module a receiver was bound to for an attribute
                        # call: two rules reading two tables, and the row
                        # carries whichever of them chose `said`.
                        where, resolution = hits, said_from
                    elif not hits:
                        # None of the modules the caller named declares the
                        # name, and one of them may still be a facade that
                        # re-exports it. One module, one file, and that file's
                        # own import lines say where the name comes from.
                        carriers: set = set()
                        for mod, lvl, _pkg in reported:
                            carriers |= _carriers(mod, lvl, rel)
                        if len(carriers) == 1:
                            through = _reexport_home(next(iter(carriers)),
                                                     symbol_name, where)
                            if len(through) == 1:
                                where, resolution = through, "re_export"
                _edge("python", rel, func_name, symbol_name, where, resolution=resolution,
                      source_line=at_here.get(symbol_name))

    # Same call graph for TypeScript, JavaScript and Go: there is no AST here,
    # so a definition is found by pattern and a call graph body by matching
    # braces from the definition line, capped at 400 lines. ts/js and go are
    # kept as separate name tables, so a callee only counts when it is
    # defined in another file of the same language group.
    ts_js_ext = (".ts", ".tsx", ".js", ".jsx")
    _js_not_a_method = {"if", "for", "while", "switch", "catch", "else", "do",
                         "function", "return", "yield", "await", "typeof",
                         "new", "delete", "instanceof"}

    def _tsjs_def_names(body_text: str) -> list:
        matches = [(match.group(1), body_text.count("\n", 0, match.start()))
                 for match in re.finditer(
                     r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+(\w+)\s*\(",
                     body_text, re.MULTILINE)]
        matches.extend((match.group(1), body_text.count("\n", 0, match.start()))
                     for match in re.finditer(
                         r"^\s*(?:export\s+)?const\s+(\w+)\s*=\s*(?:async\s*)?\(",
                         body_text, re.MULTILINE))
        matches.extend((match.group(1), body_text.count("\n", 0, match.start()))
                     for match in re.finditer(r"^  (\w+)\s*\([^)]*\)\s*\{", body_text, re.MULTILINE)
                     if match.group(1) not in _js_not_a_method)
        return matches

    def _go_def_names(body_text: str) -> list:
        matches = [(match.group(1), body_text.count("\n", 0, match.start()))
                 for match in re.finditer(r"^func\s+(\w+)\s*\(", body_text, re.MULTILINE)]
        matches.extend((match.group(1), body_text.count("\n", 0, match.start()))
                     for match in re.finditer(r"^func\s+\([^)]*\)\s+(\w+)\s*\(", body_text, re.MULTILINE))
        return matches

    def _brace_body(lines: list, start: int) -> str:
        depth, started, collected = 0, False, []
        for index in range(start, min(start + 400, len(lines))):
            source_line = lines[index]
            collected.append(source_line)
            for character in source_line:
                if character == "{":
                    depth += 1
                    started = True
                elif character == "}":
                    depth -= 1
            if started and depth <= 0:
                break
        return "\n".join(collected)

    def _tsjs_imports(body_text: str) -> dict:
        """Which module each name in this file was imported from.

        `import { charge } from "./a"`, `import charge from "./a"`, and the
        several names one clause can carry. The specifier is kept as written
        and resolved against the importing file in `_spec_homes`.
        """
        collected: dict[str, str] = {}
        for match in re.finditer(r"^\s*import\s+([^;'\"]+?)\s+from\s+['\"]([^'\"]+)['\"]",
                              body_text, re.MULTILINE):
            for piece in re.findall(r"\w+", match.group(1)):
                collected.setdefault(piece, match.group(2))
        return collected

    def _spec_homes(spec: str, rel: str, where) -> set:
        """Which of `where` a module specifier written in `rel` names.

        Relative specifiers only: `./a` next to `b.ts` is `a.ts` or
        `a/index.ts`, while `lodash` is a package this walk never read.
        """
        if not spec.startswith("."):
            return set()
        base = os.path.dirname(rel.replace(os.sep, "/"))
        target = os.path.normpath(os.path.join(base, spec)).replace(os.sep, "/")
        hits = set()
        for home in where:
            stem = home.replace(os.sep, "/")
            heading, dot, _ext = stem.rpartition(".")
            if dot and "/" not in _ext:
                stem = heading
            if stem in (target, f"{target}/index"):
                hits.add(home)
        return hits

    defs_by_file: dict[str, list] = {}
    for rel in code_files:
        if rel.endswith(ts_js_ext):
            finder, homes, lang = _tsjs_def_names, homes_tsjs, "ts_js"
        elif rel.endswith(".go"):
            finder, homes, lang = _go_def_names, homes_go, "go"
        else:
            continue
        _stats(lang)
        body_text = _read(rel)
        if not body_text:
            continue
        defs = finder(body_text)
        if defs:
            defs_by_file[rel] = defs
        for symbol_name, _ in defs:
            homes.setdefault(symbol_name, set()).add(rel)

    for rel, defs in defs_by_file.items():
        is_tsjs = rel.endswith(ts_js_ext)
        homes = homes_tsjs if is_tsjs else homes_go
        lang = "ts_js" if is_tsjs else "go"
        body_text = _read(rel)
        if not body_text:
            continue
        imported = _tsjs_imports(body_text) if is_tsjs else {}
        lines = body_text.splitlines()
        for symbol_name, line_idx in defs:
            fn_body = _brace_body(lines, line_idx)
            # The first line each callee is called on, absolute and
            # one-based: the body starts at the signature line, so a match's
            # own newline count is its offset from it.
            first: dict = {}
            for match in re.finditer(r"\b(\w+)\s*\(", fn_body):
                first.setdefault(match.group(1),
                                 line_idx + 1 + fn_body.count("\n", 0, match.start()))
            for callee in sorted(first):
                where = homes.get(callee) or set()
                resolution = ("ambiguous" if _count(lang, callee, homes)
                              else "sole_declarer")
                if not where or rel in where:
                    # This file declares the callee itself. There is no
                    # receiver to read here, and the body scan starts at the
                    # signature line, so a function's own name reads as a
                    # call: an edge out of this file would be that misread.
                    continue
                if resolution == "ambiguous":
                    hits = _spec_homes(imported.get(callee) or "", rel, where)
                    if len(hits) == 1:
                        where, resolution = hits, "import_line"
                _edge(lang, rel, symbol_name, callee, where, resolution=resolution,
                      source_line=first[callee])

    # `call_graph_files`, from the rows the two passes wrote. One cap across
    # both languages, tie-broken by key so ties do not depend on os.walk
    # order. `call_stats` is not capped with it: it counts what the walk
    # looked at, and a coverage number computed from the sixty keys that
    # survived would be a measure of the cap rather than of the walk. Neither
    # cap touches `xrefs`, for the same reason.
    func_calls = _graph_from_xrefs(xrefs)
    func_calls = dict(sorted(func_calls.items(),
                            key=lambda pair: (-len(pair[1]), pair[0]))[:CALL_GRAPH_KEYS])

    # Every extractor, in registry order, merged into one dict. There is no
    # call site per topic and no unwrap per topic: `extract.EXTRACTORS` is the
    # list, and a new one is added there rather than here. What is still by
    # hand is the result key below, because `framework_map.json`'s key order
    # is part of the file and these twenty sit interleaved with topics this
    # function computes itself.
    extracted: dict = {}
    for _name, extractor in extract.EXTRACTORS:
        extracted.update(extractor(ctx))

    # Who owns a file, by who last touched it most.
    blame_owners = {}
    # Only the git call is guarded. The accumulation below used to be inside
    # the same try, and a partial accumulation is worse than none: an
    # exception half way through left blame_owners holding the first N files
    # and the map presented that as the answer for the whole repository.
    collected = ""
    try:
        # encoding and errors for the same reason as git_history above: an
        # author name the locale cannot decode must not end the build.
        collected = subprocess.run(
            ["git", "-C", repo, "log", "--since=365.days", "--name-only",
             "--pretty=format:%an"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=90, check=False).stdout
    except (OSError, subprocess.SubprocessError, ValueError):  # a map without owners is still a map
        collected = ""
    who = None
    counts: dict[str, dict] = {}
    for source_line in collected.splitlines():
        if not source_line.strip():
            continue
        if "/" not in source_line and "." not in source_line.split()[-1][-6:]:
            who = source_line.strip()
        elif who:
            counts.setdefault(source_line.strip(), {})
            counts[source_line.strip()][who] = counts[source_line.strip()].get(who, 0) + 1
    for file_path, people in list(counts.items()):
        top = sorted(people.items(), key=lambda pair: -pair[1])[:2]
        if top:
            blame_owners[file_path] = [f"{number} ({candidate})" for number, candidate in top]
    blame_owners = dict(sorted(blame_owners.items(),
                               key=lambda pair: -len(pair[1]))[:40])

    # Documentation that talks about things the code no longer has.
    doc_drift = []
    known = set(defined_at) | {os.path.basename(entry_item) for entry_item in code_files}
    for rel in code_files:
        if not rel.endswith(".md"):
            continue
        body_text = _read(rel, 100000)
        doc_drift.extend(
            f"{rel} → {ref}"
            for ref in set(re.findall(r"`([\w./-]{4,60}\.(?:py|ts|js|go|sh))`", body_text))
            if not os.path.exists(os.path.join(repo, ref)) and os.path.basename(ref) not in known)
    doc_drift = sorted(set(doc_drift))[:25]

    # ---- everything else a repository might be written in ---------------
    # Each ecosystem is asked the same questions the rest were: where the cases
    # live, what is declared, what binds a name to code. Regexes, because the
    # alternative is a parser per language and a dependency per parser.
    ext_langs = {".ex": "Elixir", ".exs": "Elixir", ".erl": "Erlang",
                 ".dart": "Dart", ".groovy": "Groovy", ".clj": "Clojure",
                 ".hs": "Haskell", ".lua": "Lua", ".pl": "Perl", ".r": "R",
                 ".jl": "Julia", ".m": "Objective-C", ".fs": "F#",
                 ".vb": "VB.NET", ".sol": "Solidity", ".vue": "Vue",
                 ".svelte": "Svelte", ".ipynb": "Notebook"}
    for _base, _dirs, files in _tree(repo):
        for function_node in files:
            lang = ext_langs.get(os.path.splitext(function_node)[1])
            if lang:
                languages[lang] = languages.get(lang, 0) + 1

    more_suites: dict[str, dict] = {}

    def _collect(ext: str, pattern: str, label: str, group: int = 1) -> None:
        matches = {}
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            body_text = _slurp(other_path)
            hits = [heading_text if isinstance(heading_text, str) else heading_text[group - 1]
                    for heading_text in re.findall(pattern, body_text)][:20]
            if hits:
                matches[rel] = sorted(set(hits))[:20]
        if matches:
            more_suites[label] = dict(list(matches.items())[:25])

    _collect(".exs", r"\btest\s+[\"\']([^\"\']{3,80})", "exunit")
    _collect(".dart", r"\b(?:test|testWidgets)\(\s*[\"\']([^\"\']{3,80})", "flutter")
    _collect(".groovy", r"\bvoid\s+[\"\']?([\w ]{3,60})[\"\']?\s*\(\)\s*\{", "spock")
    _collect(".clj", r"\(deftest\s+([\w-]{3,60})", "clojure.test")
    _collect(".hs", r"\b(?:it|describe)\s+[\"\']([^\"\']{3,80})", "hspec")
    _collect(".lua", r"\b(?:it|describe)\s*\(\s*[\"\']([^\"\']{3,80})", "busted")
    _collect(".pl", r"\b(?:ok|is|subtest)\s*\(?\s*[\"\']([^\"\']{3,80})", "perl-test")
    _collect(".sol", r"\bfunction\s+(test\w+)\s*\(", "foundry")
    _collect(".jl", r"@testset\s+[\"\']([^\"\']{3,80})", "julia")
    _collect(".m", r"^-\s*\(void\)\s*(test\w+)", "xcunit-objc")
    _collect(".java", r"@(?:Test|RunWith\(AndroidJUnit4)[^\n]*\n\s*public\s+void\s+(\w+)",
             "espresso")
    _collect(".js", r"\b(?:element|device)\.\w+\([^)]*\).*?\b(?:it|describe)\(\s*[\"\']([^\"\']{3,60})",
             "detox")

    # Frontend beyond React.
    for ext, label in ((".vue", "vue"), (".svelte", "svelte")):
        comps = {}
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            body_text = _slurp(other_path)
            comps[rel] = (re.findall(r"(?:export\s+default\s*\{|<script[^>]*>)", body_text)[:1] and \
                [os.path.splitext(os.path.basename(rel))[0]]) or []
        comps = {entry_key: entry_value for entry_key, entry_value in comps.items() if entry_value}
        if comps:
            frontend.setdefault("components", [])
            frontend["components"] += [f"{entry_value[0]} ({label})" for entry_value in comps.values()][:40]
    angular = {}
    for other_path in _walk(repo, ".ts"):
        rel = os.path.relpath(other_path, repo)
        body_text = _slurp(other_path)
        decs = re.findall(r"@(Component|Injectable|NgModule|Directive)\(", body_text)
        if decs:
            angular[rel] = sorted(set(decs))
    if angular:
        frontend["angular"] = [f"{os.path.basename(entry_key)}: {', '.join(entry_value)}"
                               for entry_key, entry_value in list(angular.items())[:20]]
    stories = [os.path.relpath(other_path, repo) for ext in (".stories.tsx", ".stories.ts", ".stories.js")
               for other_path in _walk(repo, ext)][:30]
    if stories:
        frontend["storybook"] = stories

    # Data engineering.
    data_stack = {"dbt_models": [], "airflow_dags": {}, "spark_jobs": [], "notebooks": []}
    for other_path in _walk(repo, ".sql"):
        rel = os.path.relpath(other_path, repo)
        if "/models/" in "/" + rel or "dbt" in rel.lower():
            data_stack["dbt_models"].append(rel)
    for other_path in _walk(repo, ".py"):
        rel = os.path.relpath(other_path, repo)
        body_text = _slurp(other_path)
        if "DAG(" in body_text or "@dag" in body_text:
            tasks = re.findall(r"(?:task_id\s*=\s*[\"\']([\w.-]+)|@task\s*\n\s*def\s+(\w+))", body_text)
            data_stack["airflow_dags"][rel] = sorted({first_item or block_text for first_item, block_text in tasks})[:15]
        if re.search(r"SparkSession|spark\.read|pyspark", body_text):
            data_stack["spark_jobs"].append(rel)
    data_stack["notebooks"] = [os.path.relpath(other_path, repo) for other_path in _walk(repo, ".ipynb")][:25]
    data_stack = {entry_key: (entry_value[:25] if isinstance(entry_value, list) else dict(list(entry_value.items())[:15]))
                  for entry_key, entry_value in data_stack.items()}

    # Contracts beyond OpenAPI.
    for rel in code_files:
        low = rel.lower()
        if low.endswith((".avsc", ".avro")):
            contracts.setdefault("avro", []).append(rel)
        elif low.endswith(".thrift"):
            contracts.setdefault("thrift", []).append(rel)
        elif low.endswith((".wsdl", ".xsd")):
            contracts.setdefault("soap", []).append(rel)
        elif "asyncapi" in low:
            contracts.setdefault("asyncapi", []).append(rel)
        elif "pact" in low and low.endswith(".json"):
            contracts.setdefault("pact", []).append(rel)
        elif low.endswith(".schema.json") or "json-schema" in low:
            contracts.setdefault("json_schema", []).append(rel)
        elif "trpc" in low:
            contracts.setdefault("trpc", []).append(rel)
    contracts = {entry_key: sorted(set(entry_value))[:25] for entry_key, entry_value in contracts.items()}

    # Infrastructure beyond Terraform.
    for rel in code_files:
        body_text = _slurp(os.path.join(repo, rel))
        low = rel.lower()
        if low.endswith((".yaml", ".yml")) and re.search(r"AWSTemplateFormatVersion|Resources:", body_text):
            iac.setdefault(rel, []).extend(
                [("cloudformation", element) for element in re.findall(r"^\s{2,4}(\w+):\s*$", body_text, re.MULTILINE)[:10]])
        elif "pulumi" in low or re.search(r"\bpulumi\b", body_text[:2000], re.IGNORECASE):
            iac.setdefault(rel, []).append(("pulumi", os.path.basename(rel)))
        elif low.endswith(".bicep"):
            iac.setdefault(rel, []).extend(
                [("bicep", element) for element in re.findall(r"^resource\s+(\w+)", body_text, re.MULTILINE)[:10]])
        elif re.search(r"^\s*-\s*(?:hosts|name):", body_text, re.MULTILINE) and low.endswith((".yml", ".yaml")) \
                and re.search(r"\btasks:|\bansible", body_text, re.IGNORECASE):
            iac.setdefault(rel, []).extend(
                [("ansible", element) for element in re.findall(r"^\s*-\s*name:\s*(.+)$", body_text, re.MULTILINE)[:10]])
        elif low.endswith(".rb") and ("/recipes/" in "/" + low or "cookbook" in low):
            iac.setdefault(rel, []).append(("chef", os.path.basename(rel)))
        elif low.endswith(".pp"):
            iac.setdefault(rel, []).append(("puppet", os.path.basename(rel)))
    iac = {entry_key: entry_value[:12] for entry_key, entry_value in list(iac.items())[:25]}

    # CI beyond GitHub and GitLab.
    for rel in code_files:
        base_name = os.path.basename(rel)
        body_text = _slurp(os.path.join(repo, rel))
        if base_name == "Jenkinsfile":
            ci_section[rel] = {"jobs": re.findall(r"stage\s*\(\s*[\"\']([^\"\']+)", body_text)[:12],
                       "runs": re.findall(r"sh\s+[\"\']([^\"\']{3,60})", body_text)[:6]}
        elif "circleci" in rel.lower() and base_name.endswith((".yml", ".yaml")):
            ci_section[rel] = {"jobs": re.findall(r"^\s{2}([\w-]+):\s*$", body_text, re.MULTILINE)[:12],
                       "runs": re.findall(r"command:\s*(.{3,60})", body_text)[:6]}
        elif base_name in ("azure-pipelines.yml", ".travis.yml", "bitbucket-pipelines.yml") \
                or "buildkite" in rel.lower() or "drone" in rel.lower():
            ci_section[rel] = {"jobs": re.findall(r"^\s*-?\s*(?:job|label|name):\s*(.+)$", body_text, re.MULTILINE)[:12],
                       "runs": re.findall(r"^\s*-?\s*(?:script|command):\s*(.+)$", body_text, re.MULTILINE)[:6]}
    ci_section = dict(list(ci_section.items())[:15])

    # Environment by service, not one flat list: a compose file says which
    # variables each service is handed.
    env_by_service = {}
    for rel in (infra or {}):
        body_text = _slurp(os.path.join(repo, rel))
        if not body_text:
            continue
        current, bucket = None, {}
        for source_line in body_text.splitlines():
            section_match = re.match(r"^\s{2}([a-z][\w-]*):\s*$", source_line)
            if section_match:
                current = section_match.group(1)
                continue
            if current:
                entry_value = re.match(r"^\s{4,8}([A-Z][A-Z0-9_]{2,}):", source_line)
                if entry_value:
                    bucket.setdefault(current, []).append(entry_value.group(1))
        for svc, names in bucket.items():
            env_by_service[f"{os.path.basename(rel)}:{svc}"] = sorted(set(names))[:20]
    env_by_service = dict(list(env_by_service.items())[:25])

    # The repository's own conventions, from the templates it makes people fill in.
    templates = {}
    for symbol_name in (".github/PULL_REQUEST_TEMPLATE.md", ".github/pull_request_template.md",
                 ".gitlab/merge_request_templates", ".github/ISSUE_TEMPLATE"):
        full_path = os.path.join(repo, symbol_name)
        if os.path.isfile(full_path):
            body_text = _slurp(full_path, 4000)
            templates[symbol_name] = re.findall(r"^#{1,3}\s+(.+)$|^-\s*\[ \]\s*(.+)$", body_text, re.MULTILINE)[:12]
            templates[symbol_name] = [first_item or block_text for first_item, block_text in templates[symbol_name]]
        elif os.path.isdir(full_path):
            templates[symbol_name] = sorted(os.listdir(full_path))[:10]

    # Lock files: what is actually installed, as opposed to what a manifest
    # would accept.
    locked = {}
    for symbol_name in ("poetry.lock", "uv.lock", "yarn.lock", "pnpm-lock.yaml",
                 "package-lock.json", "go.sum", "Cargo.lock", "composer.lock",
                 "Gemfile.lock"):
        full_path = os.path.join(repo, symbol_name)
        if not os.path.exists(full_path):
            continue
        body_text = _slurp(full_path, 300000)
        pins = re.findall(r'name\s*=\s*"([\w.-]+)"\s*\nversion\s*=\s*"([\w.+-]+)"', body_text)
        pins += re.findall(r'^\s{4}"?([\w@/.-]+)"?:\s*\n\s+version\s+"([\w.+-]+)"', body_text, re.MULTILINE)
        pins += re.findall(r'^([\w./-]+)\s+v([\w.+-]+)', body_text, re.MULTILINE)
        locked[symbol_name] = [f"{first_item}=={block_text}" for first_item, block_text in pins[:60]] or [f"{body_text.count(chr(10))} lines"]
    locked = {entry_key: entry_value[:40] for entry_key, entry_value in locked.items()}

    # Kubernetes beyond kinds: what keeps a pod alive and what it is allowed.
    k8s_runtime = {}
    for rel in (k8s or {}):
        body_text = _slurp(os.path.join(repo, rel))
        if not body_text:
            continue
        k8s_runtime[rel] = {
            "probes": re.findall(r"(livenessProbe|readinessProbe|startupProbe)", body_text)[:6],
            "resources": re.findall(r"(?:cpu|memory):\s*[\"\']?([\w.]+)", body_text)[:8],
            "replicas": re.findall(r"replicas:\s*(\d+)", body_text)[:4],
            "images": re.findall(r"image:\s*([\w./:-]+)", body_text)[:6],
        }
    k8s_runtime = {entry_key: entry_value for entry_key, entry_value in list(k8s_runtime.items())[:15] if any(entry_value.values())}

    # Assets: what ships that is not code.
    assets: dict[str, int] = {}
    for _base, _dirs, files in _tree(repo):
        for function_node in files:
            ext = os.path.splitext(function_node)[1].lower()
            if ext in (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico",
                       ".woff", ".woff2", ".ttf", ".otf", ".mp4", ".webm", ".mp3",
                       ".pdf", ".onnx", ".pt", ".pkl", ".h5", ".parquet"):
                assets[ext] = assets.get(ext, 0) + 1
    assets = dict(sorted(assets.items(), key=lambda pair: -pair[1])[:15])

    # Which schema belongs to which topic, where the code says both in one place.
    topic_schemas = {}
    for rel, topics in (messaging or {}).items():
        body_text = _slurp(os.path.join(repo, rel))
        schemas = re.findall(r"[\"\']([\w./-]+\.(?:avsc|json|proto))[\"\']", body_text)[:6]
        if schemas and topics:
            topic_schemas[rel] = {"topics": topics[:6], "schemas": sorted(set(schemas))[:6]}
    topic_schemas = dict(list(topic_schemas.items())[:15])

    # Where a flag is actually branched on, not merely defined.
    flag_uses: dict[str, list] = {}
    known_flags = set((contract_details or {}).get("flags") or [])
    for rel in code_files:
        body_text = _slurp(os.path.join(repo, rel))
        if not body_text:
            continue
        hits = re.findall(r"(?:is_enabled|isEnabled|feature_?flag|variation|getFlag|flags?\.)"
                          r"\W{0,4}[\"\']([\w._-]{3,50})[\"\']", body_text)[:10]
        hits += [file_path for file_path in known_flags if file_path in body_text][:5]
        if hits:
            flag_uses[rel] = sorted(set(hits))[:10]
    flag_uses = dict(list(flag_uses.items())[:20])

    # Lines, not just files: a hundred shell scripts and a hundred thousand lines
    # of TypeScript are not the same repository.
    loc: dict[str, int] = {}
    comments: dict[str, int] = {}
    for base, _dirs, files in _tree(repo):
        for function_node in files:
            lang = LANG.get(os.path.splitext(function_node)[1]) or ext_langs.get(os.path.splitext(function_node)[1])
            if not lang:
                continue
            body_text = _slurp(os.path.join(base, function_node), 300000)
            lines_ = body_text.splitlines()
            loc[lang] = loc.get(lang, 0) + len(lines_)
            comments[lang] = comments.get(lang, 0) + sum(
                1 for text_line in lines_ if text_line.strip().startswith(("#", "//", "/*", "*", "--")))
    loc = dict(sorted(loc.items(), key=lambda pair: -pair[1])[:15])

    # Files nothing imports: candidates for deletion, and a warning against
    # imitating them.
    referenced = set()
    for rel in code_files:
        body_text = _slurp(os.path.join(repo, rel))
        for symbol_name in re.findall(r"(?:from|import|require\(|include)\s*[\"\']?([\w./-]+)", body_text):
            referenced.add(os.path.basename(symbol_name).split(".")[0])
    dead_files = []
    for rel in code_files:
        if not rel.endswith((".py", ".ts", ".js", ".go")):
            continue
        stem = os.path.splitext(os.path.basename(rel))[0]
        if stem in ("__init__", "main", "index", "conftest", "setup"):
            continue
        if stem not in referenced and "test" not in rel.lower():
            dead_files.append(rel)
    dead_files = sorted(dead_files)[:40]

    # Cycles between top-level packages: the thing that makes a refactor hurt.
    cycles = []
    for first_item, deps in (import_graph or {}).items():
        for block_text in deps:
            if first_item in (import_graph.get(block_text) or []) and f"{block_text} ↔ {first_item}" not in cycles:
                cycles.append(f"{first_item} ↔ {block_text}")
    cycles = cycles[:20]

    # The tools that police this repository, and what they enforce.
    quality_tools = {}
    for symbol_name in ("ruff.toml", ".ruff.toml", "setup.cfg", ".flake8", ".eslintrc",
                 ".eslintrc.json", ".eslintrc.js", "eslint.config.js", ".prettierrc",
                 ".editorconfig", ".pre-commit-config.yaml", "mypy.ini", ".golangci.yml",
                 "rubocop.yml", ".rubocop.yml", "pyproject.toml"):
        full_path = os.path.join(repo, symbol_name)
        if not os.path.exists(full_path):
            continue
        body_text = _slurp(full_path, 20000)
        rules = re.findall(r"^\s*(?:select|extend-select|rules?|plugins?|repos?|"
                           r"enable|linters)\s*[:=]\s*(.{0,120})", body_text, re.MULTILINE)[:6]
        hooks = re.findall(r"^\s*-\s*id:\s*([\w.-]+)", body_text, re.MULTILINE)[:12]
        if rules or hooks:
            quality_tools[symbol_name] = [element.strip() for element in (rules + hooks)][:12]
    if os.path.isdir(os.path.join(repo, ".husky")):
        quality_tools[".husky"] = sorted(os.listdir(os.path.join(repo, ".husky")))[:8]

    # Release history: the tags and what the changelog says about them.
    try:
        tag_listing = subprocess.run(["git", "-C", repo, "for-each-ref", "--sort=-creatordate",
                              "--format=%(refname:short) %(creatordate:short)",
                              "refs/tags", "--count=25"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=30, check=False).stdout
    except (OSError, subprocess.SubprocessError, ValueError):
        tag_listing = ""
    releases = [text_line.strip() for text_line in tag_listing.splitlines() if text_line.strip()][:25]
    changelog_entries = []
    for symbol_name in ("CHANGELOG.md", "CHANGES.md", "HISTORY.md"):
        full_path = os.path.join(repo, symbol_name)
        if os.path.exists(full_path):
            changelog_entries = re.findall(r"^#{1,3}\s*\[?v?([\d.]+)\]?\s*(?:-|—|\()?\s*([\d-]{0,10})",
                                           _slurp(full_path, 60000), re.MULTILINE)[:20]
            break

    # The documentation site, where there is one.
    docs_site = {}
    for symbol_name in ("mkdocs.yml", "docusaurus.config.js", "docusaurus.config.ts",
                 "sphinx/conf.py", "docs/conf.py", "book.toml"):
        full_path = os.path.join(repo, symbol_name)
        if os.path.exists(full_path):
            body_text = _slurp(full_path, 20000)
            docs_site[symbol_name] = re.findall(r"^\s*-\s*([\w /.-]+):\s*[\w/.-]+\.md|title:\s*(.+)",
                                         body_text, re.MULTILINE)[:15]
            docs_site[symbol_name] = [first_item or block_text for first_item, block_text in docs_site[symbol_name]][:15]

    # Environment parity: what CI sets that the example file never mentions.
    ci_env, example_env = set(), set()
    for path in (ci_section or {}):
        body_text = _slurp(os.path.join(repo, path))
        ci_env.update(re.findall(r"^\s*([A-Z][A-Z0-9_]{2,}):\s", body_text, re.MULTILINE))
        ci_env.update(re.findall(r"secrets\.([A-Z][A-Z0-9_]{2,})", body_text))
    for symbol_name in (".env.example", ".env.sample", ".env.template", "tests/.envrc", ".envrc"):
        full_path = os.path.join(repo, symbol_name)
        if os.path.exists(full_path):
            example_env.update(re.findall(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]{2,})=",
                                          _slurp(full_path), re.MULTILINE))
    env_parity = {"in_ci_only": sorted(ci_env - example_env)[:30],
                  "in_example_only": sorted(example_env - ci_env)[:30]}

    # How much of this is tests.
    test_files = [reply for reply in code_files
                  if "test" in reply.lower() or "spec" in reply.lower() or reply.endswith(".feature")]
    ratio = {"code_files": len(code_files), "test_files": len(test_files),
             "share": f"{len(test_files) * 100 // max(len(code_files), 1)}%"}

    # Which binary serves which routes, where a repository has more than one.
    binaries_routes = {}
    for rel in code_files:
        if os.path.basename(rel) not in ("main.go", "main.py", "app.py", "index.ts"):
            continue
        pkg_dir = os.path.dirname(rel)
        mine = [outcome for outcome in (routes_served or []) if pkg_dir and pkg_dir.split(os.sep)[-1] in outcome]
        binaries_routes[rel] = mine[:12] or ["(routes not attributable by directory)"]
    binaries_routes = dict(list(binaries_routes.items())[:10])

    tags: dict[str, int] = {}
    for file_path in features.values():
        for token_text in file_path["tags"]:
            tags[token_text] = tags.get(token_text, 0) + 1

    stated = _manifest(repo)

    # Which definitions matter structurally, from the graph the two tables
    # above already describe: files as nodes, an edge from a file that
    # mentions a name to the file that declares it. Unpersonalised here,
    # because a stored ranking cannot know which files a reader has open;
    # `--rank FILE` recomputes the same walk with the vector concentrated on
    # those files, from these same two keys read back off disk.
    #
    # Read from the lines as the map will hold them, which is redacted: a
    # ranking computed from text no reader of the published file can see is a
    # map disagreeing with itself, and `--rank` recomputing from the file on
    # disk would disagree with the key stored beside it. Measured when this
    # was written, before `index_lines` redacted: 1,788 of 32,649 lines change
    # under redaction and the two orders differ in their first row, because
    # the top definitions are within half a percent of each other.
    #
    # `index_lines` now redacts as it records, so on every path but one
    # `LINES` is already that text and reading it directly is what keeps the
    # ranking honest. The exception is `build(redact_lines=False)`, which the
    # golden fixture builder passes because a fixture holds nothing to protect
    # and the base64-like rule occasionally matches a stretch of the temporary
    # path the run was given; there, and only there, this redacts its own copy,
    # so a fixture's ranking is of the same text every other ranking is of.
    #
    # Redacting unconditionally would also be correct, since the pass is
    # idempotent: measured over this repository's 36,207 lines it changes none
    # of them a second time. It would also cost 0.60 s of pattern matching on
    # every build, warm ones included, which is the whole of what caching the
    # redaction bought.
    spans = spans_index()
    ranked = rank.rows({"spans": spans, "repo": repo,
                        "lines": LINES if state.REDACT_LINES else
                        {path: redact(map_rows, contiguous=True)
                         for path, map_rows in LINES.items()}})

    # One sha256 over every indexed file's path and content hash. The
    # fingerprint says when the tree was last written to; this says what it
    # holds, and the two disagree exactly where an mtime can be put back.
    #
    # Computed here, at the end, so that every file a parser was handed is
    # already hashed and only the walk is left. The files no parser touched
    # are hashed here for the first time, and on a cold build they are most
    # of the reading this does.
    pairs = content_pairs(repo)
    if hashes_before_map:
        moved, added = [], []
        for rel, sha in pairs:
            was = hashes_before_map.get(os.path.join(repo, rel.replace("/", os.sep)))
            if was is None:
                added.append(rel)
            elif was != sha:
                moved.append(rel)
        state.HASHES_MOVED[:] = sorted(moved)
        state.HASHES_ADDED[:] = sorted(added)
        # A path the last build hashed and nothing holds now. The saved cache
        # drops a file that had already gone by the time it was written, so
        # what is left here is what went since.
        state.HASHES_GONE[:] = sorted(
            os.path.relpath(full, repo).replace(os.sep, "/")
            for full in hashes_before_map
            if full.startswith(repo + os.sep) and not os.path.exists(full))

    # The other two edges of `xrefs`. A `declares` row is a `spans` site,
    # written by `declares_rows` because `--also` rebuilds them from the
    # merged index after the extra roots are walked. An `imports` row is one
    # import line of one file, kept for the package pairs `import_graph`
    # summarises: the pair without the line is that key written out again in
    # seven fields, and the line is the half of it this table adds.
    xrefs += declares_rows(spans)
    for (package, other, path), source_line in sorted(import_sites.items()):
        if other not in (import_graph.get(package) or ()):
            # A pair the cap above dropped. `import_graph` is the summary and
            # this table does not disagree with it.
            continue
        xrefs.append({"subject": _full(path), "edge": "imports",
                      "object": other, "file": _full(other),
                      "candidates": [_full(other)], "line": source_line,
                      "resolution": "import_statement"})
    xrefs = sort_xrefs(xrefs)

    layers = {
        "schema": "where-are-we/1",
        "repo": repo,
        # The tree by what it says rather than by when it was last written
        # to: see `walk.content_root`, which is this same digest.
        "content_root": _root_of(pairs),
        "stated": stated,
        "layers": {
            "features": _layer_line(sorted(features), "Gherkin features"),
            "steps": _layer_line(sorted(steps), "step definitions the features bind to"),
            "page_objects": _layer_line(page_objects, "classes that own selectors and page actions"),
            "driver": _layer_line(drivers, "browser/session driver: waits, screenshots"),
            "environment": _layer_line(envs, "hooks and per-scenario setup"),
        },
        "public_api": api,
        # name -> file:line, for everything this walk defined. A question about a
        # name is a question about where it is, and an answer without the line
        # sends the reader to grep for it anyway.
        "definitions": dict(sorted(DEFINITIONS.items())),
        # Every home of every name, not only the first one walked, each with
        # the line it ends on where a parser knew it. `definitions` keeps its
        # shape; this is where a name declared in two files says so.
        "spans": spans,
        # The top definitions of this repository by PageRank over its own
        # file graph, best first. Not a word match: this is what the graph
        # says is load-bearing, which is the other half of the question
        # `ask` answers.
        "rank": ranked,
        # What was looked at, so "not found" can say where it looked.
        "indexed": dict(sorted(INDEXED.items())),
        # Which files were walked. The text itself is NOT stored: a map
        # without its repository answers nothing, so the checkout is always
        # there to be read, and the copy was most of this file's size - 20 MB
        # of one 87 MB map, with a nested `also` carrying its own 35. See
        # where_are_we/source.py, which every reader of the text goes through.
        "files": sorted(LINES),
        "feature_links": feature_links,
        "data_files": data_files,
        "testids": testids,
        "helpers": helpers,
        "reporting": reporting,
        "hooks": hooks,
        "quarantine": quarantine,
        "product": product,
        "locators": locators,
        "timings": timings,
        "behave_config": behave_cfg,
        "coverage_docs": coverage_docs,
        "env_setup": env_setup,
        "backend": backend,
        "api_tests": api_tests,
        "conventions": conventions,
        "scenario_history": history,
        "dir_readmes": dir_readmes,
        "duplicates": duplicates,
        "near_duplicates": near_duplicates,
        "call_graph": call_graph,
        "artefacts": artefacts,
        "unused_steps": unused_steps,
        "unused_api": unused_api,
        "debts": debts,
        "git_history": git_history,
        "git_commits": git_commits,
        "ticket_links": ticket_links,
        "dependencies": deps,
        "ci": ci_section,
        "required_env": required_env,
        "auth": auth,
        "concurrency": concurrency,
        "failure_signatures": failure_signatures,
        "safe_data": safe_data,
        "slow_steps": slow_steps,
        "tag_meaning": tag_meaning,
        "fragile_locators": fragile,
        "testid_owners": testid_owners,
        "rules_corpus": rules_corpus,
        "ui_strings": ui_strings,
        "infrastructure": infra,
        "schemas": schemas,
        "owners": owners,
        "env_differences": env_differences,
        "past_runs": past_bugs,
        "visual_baselines": baselines,
        "feature_style": feature_style,
        "pytest_tests": pytest_tests,
        "fixtures": fixtures,
        "markers": sorted(set(markers))[:30],
        "js_tests": js_tests,
        "test_config": test_config,
        "other_suites": other_suites,
        "contracts": contracts,
        "contract_details": contract_details,
        "languages": languages,
        "entry": map_entry,
        "exports": exports,
        "routes_served": routes_served,
        "models": models,
        "import_graph": import_graph,
        "workspaces": workspaces,
        "messaging": messaging,
        "grpc": grpc_services,
        "schedules": schedules,
        "kubernetes": k8s,
        "iac": iac,
        "cache_keys": cache_keys,
        "permissions": permissions,
        "observability": observability,
        "error_types": error_types,
        "cli_commands": cli_commands,
        "frontend": frontend,
        "adrs": adrs,
        "coverage_reports": coverage,
        "hotspots": hotspots,
        "dependency_licenses": dep_licenses,
        "call_graph_files": func_calls,
        "call_graph_stats": dict(sorted(call_stats.items())),
        # The same graph as rows, plus the declarations and the package
        # imports: every edge with the rule that placed it, uncapped.
        # `call_graph_files` above is rendered from the `calls` rows here.
        "xrefs": xrefs,
        "data_flow": extracted["data_flow"],
        "blame_owners": blame_owners,
        "coverage_by_file": extracted["coverage_by_file"],
        "deprecations": extracted["deprecations"],
        "api_versions": sorted(extracted["api_versions"])[:10],
        "doc_drift": doc_drift,
        "more_suites": more_suites,
        "data_stack": data_stack,
        "build_systems": extracted["build_systems"],
        "stores": extracted["stores"],
        "obs_config": extracted["obs_config"],
        "perf_suites": extracted["perf_suites"],
        "factories": extracted["factories"],
        "db_constraints": extracted["db_constraints"],
        "generated": extracted["generated"],
        "types_declared": extracted["types_declared"],
        "env_by_service": env_by_service,
        "client_policies": extracted["client_policies"],
        "transactions": extracted["transactions"],
        "logging_config": extracted["logging_config"],
        "templates": templates,
        "license_headers": extracted["license_headers"],
        "locked": locked,
        "status_codes": extracted["status_codes"],
        "outbound": extracted["outbound"],
        "k8s_runtime": k8s_runtime,
        "assets": assets,
        "topic_schemas": topic_schemas,
        "flag_uses": flag_uses,
        "time_assumptions": extracted["time_assumptions"],
        "complexity": extracted["complexity"],
        "clones": extracted["clones"],
        "loc": loc,
        "comment_lines": comments,
        "dead_files": dead_files,
        "cycles": cycles,
        "sdks": extracted["sdks"],
        "quality_tools": quality_tools,
        "releases": releases,
        "changelog_entries": changelog_entries,
        "docs_site": docs_site,
        "env_parity": env_parity,
        "test_ratio": ratio,
        "binaries_routes": binaries_routes,
        "ci_tags": ci_tags,
        "entry_points": entry_points,
        "docs": docs,
        "module_docs": module_docs,
        "tags": dict(sorted(tags.items(), key=lambda pair: -pair[1])[:60]),
        "environment": {entry_key: sorted(entry_value) for entry_key, entry_value in sorted(env_names.items())},
        # Anything the repository stated about itself replaces the guess.
        **({"layers": {
            "features": _layer_line(sorted(features), "Gherkin features"),
            "steps": _layer_line(sorted(steps), "step definitions the features bind to"),
            "page_objects": _layer_line(page_objects, "classes that own selectors and page actions"),
            "driver": _layer_line(drivers, "browser/session driver: waits, screenshots"),
            "environment": _layer_line(envs, "hooks and per-scenario setup")
        , **stated["layers"]}} if isinstance(stated.get("layers"), dict) else {}),
        "symbols": symbols,
        "steps": steps,
        "features": features,
        "page_objects": page_objects,
        "drivers": drivers,
        "behave_environment_files": envs,
        "scripts": scripts,
        "counts": {
            "step_modules": len(steps),
            "steps": sum(len(entry_value) for entry_value in steps.values()),
            "features": len(features),
            "scenarios": sum(len(entry_value["scenarios"]) for entry_value in features.values()),
        },
    }

    # Every file a parser was only handed the first AST_LIMIT bytes of, named
    # once, sorted, and bounded: a repository of very large modules should not
    # push the rest of the map's head off the screen with one bullet each.
    if state.CUT_FILES:
        shown = sorted(state.CUT_FILES)
        more = len(shown) - 8
        note = (f"only the first {AST_LIMIT // (1024 * 1024)} MB was parsed of: "
                + ", ".join(shown[:8])
                + (f", and {more} more" if more > 0 else "")
                + ". Whole lines up to that point are in the map and nothing "
                  "after it is")
        if note not in TRUNCATED:
            TRUNCATED.append(note)

    if not no_cache and state.PARSE_CACHE_WRITES:
        _save_parse_cache(out_dir)
    # Both are one build's settings, not the process's: a caller that turned
    # either off for its own build must not decide the next one's behaviour.
    state.PARSE_CACHE_READS = True
    state.PARSE_CACHE_WRITES = True
    state.REDACT_LINES = True
    # Not restored: it is not a setting, it is what this build did to the map
    # it is about to hand back, and `redact()` is the next thing to read it.
    state.LINES_REDACTED = redact_lines
    if state.DEBUG_PARSES:
        print(f"parsed {len(state.PARSED_FILES)} files", file=sys.stderr)
        # The pre-filter's own number. A tree nobody touched parses nothing
        # because it hashes nothing, and a line that reported only the parses
        # could not tell that from a tree that was hashed and found unchanged.
        print(f"hashed {state.HASH_COUNT - hashes_before} files", file=sys.stderr)
    return layers
