
import ast
import http.client
import os
import re
import subprocess
import sys
import urllib.request
from collections.abc import Collection, Iterable

from where_are_we._mapper import extract, rank, state
from where_are_we._mapper.declare import (
    _kind_of,
    _step_texts,
    index_declarations,
    record_span,
    spans_index,
)
from where_are_we._mapper.parse import _parse_source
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
    _tree,
    _walk,
    content_pairs,
    redact_text_lines,
    skipped,
    sweep_out_dir,
)
from where_are_we.model import (
    AliasRef,
    Backend,
    CallStats,
    CasesByRunner,
    CiWorkflow,
    ClassFacts,
    Concurrency,
    ContractDetails,
    CountByName,
    CoverageDoc,
    DataStack,
    DirReadme,
    DocEntry,
    EnvParity,
    EnvSetup,
    Extracted,
    FeatureEntry,
    FeatureLink,
    FeatureStyle,
    Frontend,
    HookInfo,
    ImportRef,
    InfrastructureEntry,
    JsonObject,
    JsonValue,
    K8sManifest,
    K8sRuntime,
    LinesByFile,
    MapDocument,
    NearDuplicate,
    Observability,
    PairsByFile,
    PastRun,
    Product,
    PublicApi,
    PytestAst,
    PythonFileFacts,
    ScenarioEntry,
    ScenarioRuns,
    ScenarioTally,
    SlowStep,
    SpansByName,
    StringPair,
    SuiteFile,
    SuitesByRunner,
    SymbolsEntry,
    Testids,
    TestRatio,
    TextByName,
    TicketLink,
    TopicSchema,
    XrefRow,
    descending_value_length,
    findall_texts,
    group_text,
    parse_json,
)

CALL_GRAPH_KEYS = 60
STEP_GRAPH_KEYS = 120


DIRS_NAMED = 3
MAX_GROUP_SIZE = 400
MIN_GROUP_ITEM_LENGTH = 3
MIN_JACCARD_OVERLAP = 0.8
MIN_SELECTOR_SHAPES = 3
MIN_TABLE_COLUMNS = 4
SETDEFAULT_ARGUMENTS = 2


def _capture_pairs(pattern: str, body_text: str, flags: int = 0) -> list[tuple[str, str]]:
    return [(group_text(matched, 1), group_text(matched, 2)) for matched in re.finditer(pattern, body_text, flags)]


def _first_texts(pattern: str, body_text: str, flags: int = 0) -> list[str]:
    compiled = re.compile(pattern, flags)
    return [next((captured for captured in (group_text(matched, index) for index in range(1, compiled.groups + 1))
                  if captured), "")
            for matched in compiled.finditer(body_text)]


def _layer_line(paths: list[str], what: str) -> str:
    if not paths:
        return f"{what}: none found"
    dirs = sorted({os.path.dirname(path_item) or "." for path_item in paths})
    where = ", ".join(dirs[:3]) + (f" (+{len(dirs)-3} more)" if len(dirs) > DIRS_NAMED else "")
    return f"{what} — {len(paths)} files under {where}"


_MAKES_A_BUILTIN = {"bool", "bytearray", "bytes", "complex", "dict",
                    "enumerate", "float", "frozenset", "int", "list",
                    "memoryview", "object", "range", "reversed", "set",
                    "sorted", "str", "tuple", "zip"}
_MAKES_A_STDLIB_CONTAINER = {"Counter", "OrderedDict", "defaultdict", "deque"}

_LITERAL_NODES = (ast.Constant, ast.Dict, ast.DictComp, ast.GeneratorExp,
                  ast.JoinedStr, ast.List, ast.ListComp, ast.Set,
                  ast.SetComp, ast.Tuple)


def _value_shape(entry_value: ast.expr | None) -> str:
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


def _receiver_token(entry_value: ast.expr | None) -> str:
    if isinstance(entry_value, ast.Name):
        return entry_value.id
    if isinstance(entry_value, ast.Call) and isinstance(entry_value.func, ast.Attribute) \
            and entry_value.func.attr == "setdefault" and len(entry_value.args) == SETDEFAULT_ARGUMENTS \
            and not entry_value.keywords:
        shape = _value_shape(entry_value.args[1])
        if shape != "?":
            return f"={shape}"
    return "?"


def _bound_shapes(tree_node: ast.AST) -> list[tuple[str, str]]:
    collected: list[tuple[str, str]] = []

    def _target(where: ast.expr, entry_value: ast.expr | None) -> None:
        if isinstance(where, ast.Name):
            collected.append((where.id, _value_shape(entry_value)))
        elif isinstance(where, (ast.Tuple, ast.List)):
            pieces = entry_value.elts if isinstance(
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
        collected.extend((symbol_name, "?") for symbol_name in tree_node.names)
    if isinstance(tree_node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        arguments = tree_node.args
        positional = arguments.posonlyargs + arguments.args
        first = len(positional) - len(arguments.defaults)
        for index, arg in enumerate(positional):
            collected.append((arg.arg, _value_shape(arguments.defaults[index - first])
                        if index >= first else "?"))
        for arg, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=False):
            collected.append((arg.arg, _value_shape(default) if default is not None
                        else "?"))
        collected.extend((extra.arg, "") for extra in (arguments.vararg, arguments.kwarg) if extra is not None)
    return collected


def declares_rows(spans: SpansByName) -> list[XrefRow]:
    collected: list[XrefRow] = []
    for symbol_name in sorted(spans):
        for site in spans[symbol_name] or ():
            path = site["file"]
            collected.append({"subject": path, "edge": "declares", "object": symbol_name,
                        "file": path, "candidates": [],
                        "line": site["start"], "resolution": "declaration"})
    return collected


def _xref_order(outcome: XrefRow) -> tuple[str, str, int, str, str]:
    return (outcome["subject"], outcome["object"], outcome["line"], outcome["edge"], outcome["resolution"])


def _most_seconds_first(pair: tuple[str, ScenarioTally]) -> float:
    return -pair[1]["total_s"]


def _most_similar_first(duplicate: NearDuplicate) -> float:
    return -duplicate["similarity"]


def _slowest_step_first(pair: tuple[str, SlowStep]) -> float:
    return -pair[1]["avg_s"]


def _highest_count_first(pair: tuple[str, int]) -> int:
    return -pair[1]


def _most_calls_first(pair: tuple[str, list[str]]) -> tuple[int, str]:
    return (-len(pair[1]), pair[0])


def sort_xrefs(map_rows: list[XrefRow]) -> list[XrefRow]:
    return sorted(map_rows, key=_xref_order)


SELECTOR_SHAPE = re.compile(
    r"""[A-Z_0-9]*(?:XPATH|SELECTOR|LOCATOR|CSS)[A-Z_0-9]*\s*=(?!=)"""
    r"""|data-testid=["'{]"""
    r"""|By\.[A-Z]""")


def _name_id(expression: ast.expr) -> str:
    return expression.id if isinstance(expression, ast.Name) else ""


def _http_opener() -> urllib.request.OpenerDirector:
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.ProxyHandler(), urllib.request.HTTPHandler(),
                    urllib.request.HTTPSHandler(),
                    urllib.request.HTTPDefaultErrorHandler(),
                    urllib.request.HTTPRedirectHandler(),
                    urllib.request.HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


def _string_list(cached_json: JsonValue) -> list[str]:
    if not isinstance(cached_json, list):
        return []
    return [element for element in cached_json if isinstance(element, str)]


def _lines_by_file(cached_json: JsonValue) -> LinesByFile:
    if not isinstance(cached_json, dict):
        return {}
    return {file_name: _string_list(lines) for file_name, lines in cached_json.items()}


def _symbols_entry(cached_json: JsonValue) -> SymbolsEntry | None:
    if not isinstance(cached_json, dict):
        return None
    return {"constants": _string_list(cached_json.get("constants")),
            "functions": _string_list(cached_json.get("functions"))}


def _public_api_entry(cached_json: JsonValue) -> PublicApi:
    api_entry: PublicApi = {"api": [], "defs": [], "spans": []}
    if not isinstance(cached_json, dict):
        return api_entry
    api_entry["api"] = _string_list(cached_json.get("api"))
    cached_definitions = cached_json.get("defs")
    if isinstance(cached_definitions, list):
        for definition in cached_definitions:
            match definition:
                case [str() as symbol_name, str() as location]:
                    api_entry["defs"].append((symbol_name, location))
    cached_spans = cached_json.get("spans")
    if isinstance(cached_spans, list):
        for span in cached_spans:
            match span:
                case [str() as symbol_name, int() as start, (int() | None) as end, str() as kind]:
                    api_entry["spans"].append((symbol_name, start, end, kind))
    return api_entry


def _hook_infos(cached_json: JsonValue) -> dict[str, HookInfo]:
    if not isinstance(cached_json, dict):
        return {}
    infos: dict[str, HookInfo] = {}
    for file_name, hook_json in cached_json.items():
        if isinstance(hook_json, dict):
            hook_doc = hook_json.get("doc")
            infos[file_name] = {"doc": hook_doc if isinstance(hook_doc, str) else "",
                           "calls": _string_list(hook_json.get("calls"))}
    return infos


def _pytest_ast(cached_json: JsonValue) -> PytestAst:
    if not isinstance(cached_json, dict):
        return {"cases": [], "fixs": [], "markers": []}
    return {"cases": _string_list(cached_json.get("cases")), "fixs": _string_list(cached_json.get("fixs")),
            "markers": _string_list(cached_json.get("markers"))}


def _import_ref(cached_json: JsonValue) -> ImportRef | None:
    match cached_json:
        case [str() as module, int() as level]:
            return {"module": module, "level": level}
    return None


def _alias_ref(cached_json: JsonValue) -> AliasRef | None:
    match cached_json:
        case [str() as qualified, int() as level, str() as module]:
            return {"qualified": qualified, "level": level, "module": module}
    return None


def _count_by_name(cached_json: JsonValue) -> CountByName:
    if not isinstance(cached_json, dict):
        return {}
    return {entry_name: count for entry_name, count in cached_json.items()
            if isinstance(count, int) and not isinstance(count, bool)}


def _text_by_name(cached_json: JsonValue) -> TextByName:
    if not isinstance(cached_json, dict):
        return {}
    return {entry_name: entry_text for entry_name, entry_text in cached_json.items()
            if isinstance(entry_text, str)}


def _lines_by_func(cached_json: JsonValue) -> dict[str, LinesByFile]:
    if not isinstance(cached_json, dict):
        return {}
    return {func_name: _lines_by_file(by_callee) for func_name, by_callee in cached_json.items()}


def _counts_by_func(cached_json: JsonValue) -> dict[str, CountByName]:
    if not isinstance(cached_json, dict):
        return {}
    return {func_name: _count_by_name(by_callee) for func_name, by_callee in cached_json.items()}


def _class_facts(cached_json: JsonValue) -> dict[str, ClassFacts]:
    if not isinstance(cached_json, dict):
        return {}
    classes: dict[str, ClassFacts] = {}
    for class_name, class_json in cached_json.items():
        if not isinstance(class_json, dict):
            continue
        cached_bases = class_json.get("bases")
        bases = ([_string_list(base) for base in cached_bases] if isinstance(cached_bases, list) else [])
        classes[class_name] = {"bases": bases, "methods": _string_list(class_json.get("methods"))}
    return classes


def _python_file_facts(cached_json: JsonValue) -> PythonFileFacts:
    facts: PythonFileFacts = {"defs": [], "calls": {}, "names": {}, "imports": {}, "mods": {},
                              "refrom": {}, "aliases": {}, "recv": {}, "made": {}, "classes": {},
                              "owner": {}, "at": {}}
    if not isinstance(cached_json, dict):
        return facts
    facts["defs"] = _string_list(cached_json.get("defs"))
    facts["calls"] = _lines_by_file(cached_json.get("calls"))
    facts["names"] = _lines_by_file(cached_json.get("names"))
    cached_imports = cached_json.get("imports")
    if isinstance(cached_imports, dict):
        for imported_name, import_json in cached_imports.items():
            import_ref = _import_ref(import_json)
            if import_ref is not None:
                facts["imports"][imported_name] = import_ref
    cached_mods = cached_json.get("mods")
    if isinstance(cached_mods, dict):
        for func_name, by_callee in cached_mods.items():
            if not isinstance(by_callee, dict):
                continue
            facts["mods"][func_name] = {
                callee: [alias_ref for alias_ref in map(_alias_ref, alias_jsons) if alias_ref is not None]
                for callee, alias_jsons in by_callee.items() if isinstance(alias_jsons, list)}
    cached_refrom = cached_json.get("refrom")
    if isinstance(cached_refrom, dict):
        for imported_name, import_jsons in cached_refrom.items():
            if isinstance(import_jsons, list):
                facts["refrom"][imported_name] = [import_ref for import_ref in map(_import_ref, import_jsons)
                                         if import_ref is not None]
    cached_aliases = cached_json.get("aliases")
    if isinstance(cached_aliases, dict):
        for alias_name, alias_json in cached_aliases.items():
            alias_ref = _alias_ref(alias_json)
            if alias_ref is not None:
                facts["aliases"][alias_name] = alias_ref
    facts["recv"] = _lines_by_func(cached_json.get("recv"))
    facts["made"] = _lines_by_func(cached_json.get("made"))
    facts["classes"] = _class_facts(cached_json.get("classes"))
    facts["owner"] = _text_by_name(cached_json.get("owner"))
    facts["at"] = _counts_by_func(cached_json.get("at"))
    return facts


def build(repo: str, out_dir: str | None = None,
          *, keep_indexes: bool = False, force: bool = False,
          redact_lines: bool = True) -> MapDocument:
    state.reset(keep_indexes=keep_indexes)

    if out_dir is None:
        out_dir = os.getenv("RUN_DIR")
    no_cache = state.NO_CACHE or out_dir is None
    state.PARSE_CACHE_READS = not force
    state.REDACT_LINES = redact_lines
    if out_dir is not None:
        sweep_out_dir(out_dir)
    if not no_cache and out_dir is not None:
        _load_parse_cache(out_dir)
    state.PARSED_FILES = set()
    hashes_before = state.HASH_COUNT if state.HASH_MARK is None else state.HASH_MARK
    state.HASH_MARK = None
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

    features: dict[str, FeatureEntry] = {}
    for path_item in _walk(repo, ".feature"):
        rel = os.path.relpath(path_item, repo)
        try:
            body_text = _slurp(path_item)
        except OSError:
            continue
        scenarios: list[ScenarioEntry] = []
        for index, source_line in enumerate(body_text.splitlines(), 1):
            match = re.match(r"\s*Scenario(?: Outline)?:\s*(.+)$", source_line)
            if match:
                scenarios.append({"line": index, "name": group_text(match, 1).strip()})
        features[rel] = {
            "scenarios": scenarios,
            "tags": sorted(set(findall_texts(r"@([\w.-]+)", body_text))),
        }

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
            or len(list(SELECTOR_SHAPE.finditer(source_text))) >= MIN_SELECTOR_SHAPES)
        if looks_like_page and "class " in source_text:
            page_objects.append(rel)
    page_objects = sorted(page_objects)
    drivers = [os.path.relpath(path_item, repo) for path_item in _walk(repo, ".py")
               if "driver" in os.path.basename(path_item).lower()]
    envs = [os.path.relpath(path_item, repo) for path_item in _walk(repo, "environment.py")]
    scripts = [os.path.relpath(path_item, repo) for path_item in _walk(repo, ".sh")
               if "/scripts/" in "/" + os.path.relpath(path_item, repo)]

    env_names: dict[str, list[str]] = {}
    for path_item in _walk(repo, ".envrc") + _walk(repo, "environment.py") + _walk(repo, ".sh"):
        rel = os.path.relpath(path_item, repo)
        try:
            body_text = _slurp(path_item)
        except OSError:
            continue
        for symbol_name in set(findall_texts(r"\b([A-Z][A-Z0-9]{1,}_[A-Z0-9_]{2,}|ENV|HEADLESS)\b", body_text)):
            env_names.setdefault(symbol_name, [])
            if rel not in env_names[symbol_name]:
                env_names[symbol_name].append(rel)

    symbols: dict[str, SymbolsEntry] = {}
    for rel in steps:
        full = os.path.join(repo, rel)

        def _symbols_of(full: str = full) -> JsonObject | None:
            tree = _parse_source(full)
            if tree is None:
                return None
            consts: list[str] = []
            funcs: list[str] = []
            for statement in tree.body:
                if isinstance(statement, ast.Assign):
                    consts.extend(token_text.id for token_text in statement.targets
                                  if isinstance(token_text, ast.Name) and token_text.id.isupper())
                elif (isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
                      and not statement.name.startswith("__")):
                    funcs.append(statement.name)
            return {"constants": [*sorted(consts)], "functions": [*sorted(funcs)]}

        found_symbols = _symbols_entry(_cached(full, "symbols", _symbols_of))
        if found_symbols and (found_symbols["constants"] or found_symbols["functions"]):
            symbols[rel] = found_symbols

    def _public_api(rel: str) -> list[str]:
        full = os.path.join(repo, rel)

        def _api_of(full: str = full, rel: str = rel) -> JsonObject:
            tree = _parse_source(full)
            if tree is None:
                return {"api": [], "defs": [], "spans": []}
            collected: list[str] = []
            defs: list[JsonValue] = []
            spans: list[JsonValue] = []
            for syntax_node in ast.walk(tree):
                if isinstance(syntax_node, ast.ClassDef):
                    for substring in syntax_node.body:
                        if isinstance(substring, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                                and not substring.name.startswith("_"):
                            arguments = [first_item.arg for first_item in substring.args.args if first_item.arg != "self"]
                            collected.append(f"{syntax_node.name}.{substring.name}({', '.join(arguments)})")
                            defs.append([f"{syntax_node.name}.{substring.name}", f"{rel}:{substring.lineno}"])
                            spans.append([f"{syntax_node.name}.{substring.name}", substring.lineno,
                                          substring.end_lineno, "function"])
                    defs.append([f"class {syntax_node.name}", f"{rel}:{syntax_node.lineno}"])
                    spans.append([f"class {syntax_node.name}", syntax_node.lineno,
                                  syntax_node.end_lineno, "class"])
            return {"api": [*sorted(collected)], "defs": defs, "spans": spans}

        api_result = _public_api_entry(_cached(full, "public_api", _api_of))
        for symbol_name, loc in api_result["defs"]:
            DEFINITIONS.setdefault(symbol_name, loc)
        for symbol_name, start, end, kind in api_result["spans"]:
            record_span(symbol_name, full, start, end, kind)
        return api_result["api"]

    api = {rel: _public_api(rel) for rel in page_objects + drivers}
    api = {entry_key: entry_value for entry_key, entry_value in api.items() if entry_value}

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

    docs: dict[str, DocEntry] = {}
    for rel in [os.path.relpath(path_item, repo) for path_item in _walk(repo, ".md")]:
        if "/docs/" not in "/" + rel and not rel.lower().startswith("readme"):
            continue
        try:
            body_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        docs[rel] = {"headings": findall_texts(r"^#{1,3}\s+(.+)$", body_text, re.MULTILINE)[:30],
                     "bytes": len(body_text)}

    module_docs: TextByName = {}
    for rel in list(steps) + page_objects + drivers + envs:
        full = os.path.join(repo, rel)

        def _doc_of(full: str = full) -> str | None:
            tree = _parse_source(full)
            if tree is None:
                return None
            return ast.get_docstring(tree)

        dir_name = _cached(full, "module_doc", _doc_of)
        if isinstance(dir_name, str) and dir_name:
            module_docs[rel] = dir_name.strip().split("\n\n")[0][:400]

    phrase_owner: dict[str, str] = {}
    for rel, texts in steps.items():
        for token_text in texts:
            phrase_owner.setdefault(re.sub(r"\{[^}]*\}", "", token_text).strip().lower(), rel)
    feature_links: dict[str, FeatureLink] = {}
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
            phrase = re.sub(r'"[^"]*"', "", group_text(match, 1)).strip().lower()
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
            for page_object_path in page_objects:
                symbol_name = os.path.basename(page_object_path)[:-3]
                if symbol_name != "__init__" and symbol_name in source_text:
                    pages.add(page_object_path)
        feature_links[rel] = {"step_modules": sorted(mods), "page_objects": sorted(pages)}

    data_files = [os.path.relpath(path_item, repo) for path_item in
                  _walk(repo, ".json") + _walk(repo, ".csv") + _walk(repo, ".yaml")
                  if any(entry_key in "/" + os.path.relpath(path_item, repo)
                         for entry_key in ("/data/", "/fixtures/", "/testdata/", "/snapshots/"))]

    suite_testids: list[str] = []
    product_testids: list[str] = []
    for page_object_path in page_objects + list(steps):
        try:
            source_text = _slurp(os.path.join(repo, page_object_path))
        except OSError:
            continue
        suite_testids += findall_texts(r"data-testid=[\"\']([\w:.-]+)", source_text)
    for root in _product_roots():
        if not os.path.isdir(root):
            continue
        for other_path in _walk(root, ".tsx") + _walk(root, ".ts"):
            try:
                source_text = _slurp(other_path)
            except OSError:
                continue
            product_testids += findall_texts(r"data-testid=[\"\'{]{1,2}([\w:.-]+)", source_text)
        break
    testids: Testids = {"suite": sorted(set(suite_testids))[:400],
                        "product": sorted(set(product_testids))[:400]}

    helpers: LinesByFile = {}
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

    reporting: LinesByFile = {}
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

    hooks: dict[str, HookInfo] = {}
    for rel in envs:
        full = os.path.join(repo, rel)

        def _hooks_of(full: str = full, rel: str = rel) -> JsonObject:
            tree = _parse_source(full)
            if tree is None:
                return {}
            matches: JsonObject = {}
            for statement in tree.body:
                if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and statement.name.startswith(("before_", "after_")):
                    document = (ast.get_docstring(statement) or "").strip().split("\n")[0]
                    calls = sorted({choice.func.attr for choice in ast.walk(statement)
                                    if isinstance(choice, ast.Call) and isinstance(choice.func, ast.Attribute)})
                    matches[f"{rel}:{statement.name}"] = {"doc": document[:200], "calls": [*calls[:12]]}
            return matches

        hooks.update(_hook_infos(_cached(full, "hooks", _hooks_of)))

    quarantine: LinesByFile = {}
    for rel, file_path in features.items():
        marked = [token_text for token_text in file_path["tags"]
                  if any(entry_key in token_text.lower() for entry_key in ("skip", "wip", "flaky", "quarantine",
                                                  "known", "broken", "disabled"))]
        if marked:
            quarantine[rel] = marked

    product_routes: list[str] = []
    product_storage_keys: list[str] = []
    product_api_paths: list[str] = []
    for src_root in _product_roots():
        if not os.path.isdir(src_root):
            continue
        for product_file in _walk(src_root, ""):
            index_declarations(product_file, "product")
        for other_path in _walk(src_root, ".tsx") + _walk(src_root, ".ts"):
            try:
                source_text = _slurp(other_path)
            except OSError:
                continue
            product_routes += findall_texts(r"path=[\"\']([/][\w/:-]*)", source_text)
            product_storage_keys += findall_texts(r"localStorage\.(?:get|set|remove)Item\(\s*[\"\'`]([\w.:-]+)", source_text)
            product_storage_keys += findall_texts(r"[\"\'`]([a-z][\w-]{2,}-[\w.-]+)[\"\'`]", source_text)
            product_api_paths += findall_texts(r"[\"\'`](/api/v\d[\w/{}-]*)", source_text)
            _rel = os.path.relpath(other_path, src_root)
            for pattern in (
                r"^\s*export\s+(?:default\s+)?const\s+([A-Za-z_$][\w$]*)",
                r"^\s*export\s+(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)",
                r"^\s*export\s+(?:default\s+)?class\s+([A-Za-z_$][\w$]*)",
                r"^\s*export\s+(?:type|interface)\s+([A-Za-z_$][\w$]*)",
                r"^\s*(?:export\s+)?enum\s+([A-Za-z_$][\w$]*)",
            ):
                for export_match in re.finditer(pattern, source_text, re.MULTILINE):
                    declaration_line = source_text[:export_match.start()].count("\n") + 1
                    DEFINITIONS.setdefault(group_text(export_match, 1), f"{other_path}:{declaration_line}")
                    record_span(group_text(export_match, 1), other_path, declaration_line, None,
                                _kind_of(group_text(export_match, 0), group_text(export_match, 1)))
    product: Product = {"routes": sorted(set(product_routes))[:120],
                        "storage_keys": sorted(set(product_storage_keys))[:120],
                        "api_paths": sorted(set(product_api_paths))[:120]}

    locators: dict[str, list[str]] = {}
    timings: dict[str, list[str]] = {}
    for _p in _walk(repo, ""):
        index_declarations(_p, "suite")
    for rel in page_objects + list(steps) + drivers:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        locator_matches = _capture_pairs(r"^([A-Z_0-9]*(?:XPATH|SELECTOR|LOCATOR|CSS)[A-Z_0-9]*)\s*=\s*(.+)$",
                                     source_text, re.MULTILINE)
        if locator_matches:
            locators[rel] = [f"{entry_key} = {entry_value.strip()[:90]}" for entry_key, entry_value in locator_matches[:25]]
        timing_matches = _capture_pairs(r"^([A-Z_0-9]*(?:TIMEOUT|SETTLE|WAIT|RETRY|BUDGET|DEADLINE|POLL)[A-Z_0-9]*)\s*=\s*(.+)$",
                                    source_text, re.MULTILINE)
        if timing_matches:
            timings[rel] = [f"{entry_key} = {entry_value.strip()[:60]}" for entry_key, entry_value in timing_matches[:25]]

    behave_cfg: TextByName = {}
    for symbol_name in ("behave.ini", "setup.cfg", "tox.ini", "pytest.ini", ".behaverc"):
        full_path = os.path.join(repo, symbol_name)
        if os.path.exists(full_path):
            try:
                behave_cfg[symbol_name] = _slurp(full_path)[:2000]
            except OSError:
                continue

    coverage_docs: dict[str, CoverageDoc] = {}
    for other_path in _walk(repo, ".md"):
        rel = os.path.relpath(other_path, repo)
        if "coverage" not in rel.lower():
            continue
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        coverage_docs[rel] = {
            "tickets": sorted(set(findall_texts(r"\b(APF-\d+)\b", body_text)))[:120],
            "headings": findall_texts(r"^#{1,3}\s+(.+)$", body_text, re.MULTILINE)[:40],
        }

    env_setup: dict[str, EnvSetup] = {}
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
            "flags": sorted(set(findall_texts(r"--[a-z][a-z0-9-]+", source_text)))[:20],
            "urls": sorted(set(findall_texts(r"https?://[\w.:%-]+", source_text)))[:12],
            "ports": sorted(set(findall_texts(r":(\d{4,5})\b", source_text)))[:12],
        }

    backend_endpoints: list[str] = []
    backend_tables: list[str] = []
    for rel in list(steps) + list(helpers):
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        backend_endpoints += findall_texts(r"[\"\'`](/api/v\d[\w/{}.-]*)", source_text)
        backend_tables += findall_texts(r"\bFROM\s+([a-z_][\w.]*)", source_text, re.IGNORECASE)
    backend: Backend = {
        "endpoints": sorted(set(backend_endpoints))[:40],
        "tables": sorted(set(backend_tables))[:40],
        "seed_scripts": sorted(set([outcome for outcome in scripts
                                    if any(entry_key in os.path.basename(outcome)
                                           for entry_key in ("seed", "fixture", "snapshot", "data"))][:12]))[:40],
    }

    api_tests = [os.path.relpath(other_path, repo) for other_path in _walk(repo, ".feature")
                 if "/api" in "/" + os.path.relpath(other_path, repo).lower()][:40]

    conventions: TextByName = {}
    for symbol_name in ("CONTRIBUTING.md", "README.md", "AGENTS.md", "CLAUDE.md"):
        full_path = os.path.join(repo, symbol_name)
        if os.path.exists(full_path):
            try:
                conventions[symbol_name] = _slurp(full_path)[:1500]
            except OSError:
                continue

    scenario_tally: dict[str, ScenarioTally] = {}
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
                for symbol_name, secs in _capture_pairs(
                        r'<testcase[^>]*name="([^"]+)"[^>]*time="([\d.]+)"', body_text):
                    tally = scenario_tally.setdefault(symbol_name, {"runs": 0, "total_s": 0.0, "failed": 0})
                    tally["runs"] += 1
                    tally["total_s"] += float(secs)
                for symbol_name in findall_texts(
                        r'<testcase[^>]*name="([^"]+)"[^>]*>\s*<(?:failure|error)', body_text):
                    scenario_tally.setdefault(symbol_name, {"runs": 0, "total_s": 0.0, "failed": 0})
                    scenario_tally[symbol_name]["failed"] += 1
    history: dict[str, ScenarioRuns] = {
        entry_key: {"runs": entry_value["runs"], "avg_s": round(entry_value["total_s"] / max(entry_value["runs"], 1)),
                    "failed": entry_value["failed"]}
        for entry_key, entry_value in sorted(scenario_tally.items(),
                                             key=_most_seconds_first)[:120]}

    dir_readmes: dict[str, DirReadme] = {}
    for base, _dirs, files in _tree(repo):
        for function_node in files:
            if function_node.lower() not in ("readme.md", "readme.rst", "readme.txt"):
                continue
            rel = os.path.relpath(os.path.join(base, function_node), repo)
            try:
                body_text = _slurp(os.path.join(base, function_node))
            except OSError:
                continue
            first_line = next((lineno_value.strip() for lineno_value in body_text.splitlines()
                               if lineno_value.strip() and not lineno_value.startswith("#")), "")
            dir_readmes[os.path.dirname(rel) or "."] = {
                "path": rel,
                "summary": first_line[:300],
                "headings": findall_texts(r"^#{1,3}\s+(.+)$", body_text, re.MULTILINE)[:12],
            }

    def _norm(token_text: str) -> str:
        token_text = re.sub(r"\{[^}]*\}", "{}", token_text.lower())
        token_text = re.sub(r"[\"\']", "", token_text)
        return re.sub(r"\s+", " ", token_text).strip()

    by_norm: PairsByFile = {}
    for rel, texts in steps.items():
        for token_text in texts:
            by_norm.setdefault(_norm(token_text), []).append((rel, token_text))
    duplicates: PairsByFile = {entry_key: entry_value for entry_key, entry_value in by_norm.items()
                               if len({outcome for outcome, _ in entry_value}) > 1 or len(entry_value) > 1}

    STOP = {"the", "a", "an", "is", "are", "to", "of", "in", "on", "for", "and", "{}"}

    def _tokens(token_text: str) -> frozenset[str]:
        words = frozenset(word for word in findall_texts(r"[a-z]+", _norm(token_text)) if word not in STOP)
        return words | {f"__args{token_text.count('{')}"}

    item_list = [(rel, token_text, _tokens(token_text)) for rel, texts in steps.items() for token_text in texts]
    item_list = [member for member in item_list if len(member[2]) >= MIN_GROUP_ITEM_LENGTH]
    buckets: dict[str, list[tuple[str, str, frozenset[str]]]] = {}
    for rel, token_text, toks in item_list:
        for word in sorted(toks)[:3]:
            buckets.setdefault(word, []).append((rel, token_text, toks))
    near: list[NearDuplicate] = []
    seen_pairs: set[tuple[str, ...]] = set()
    for group in buckets.values():
        if len(group) > MAX_GROUP_SIZE:
            continue
        for index in range(len(group)):
            for inner_index in range(index + 1, len(group)):
                first_item, block_text = group[index], group[inner_index]
                if first_item[0] == block_text[0] and first_item[1] == block_text[1]:
                    continue
                pair_key = tuple(sorted((first_item[1], block_text[1])))
                if pair_key in seen_pairs:
                    continue
                inter = len(first_item[2] & block_text[2])
                union = len(first_item[2] | block_text[2])
                if union and inter / union >= MIN_JACCARD_OVERLAP:
                    seen_pairs.add(pair_key)
                    if first_item[1] == block_text[1] and first_item[0] == block_text[0]:
                        continue
                    near.append({"a": first_item[1], "a_in": first_item[0], "b": block_text[1], "b_in": block_text[0],
                                 "similarity": round(inter / union, 2)})
    near_duplicates = sorted(near, key=_most_similar_first)[:80]

    call_graph: LinesByFile = {}
    for rel in steps:
        full = os.path.join(repo, rel)

        def _call_graph_of(full: str = full, rel: str = rel) -> JsonObject:
            tree = _parse_source(full)
            if tree is None:
                return {}
            matches: JsonObject = {}
            for statement in tree.body:
                if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                calls = sorted({char_item.func.attr for char_item in ast.walk(statement)
                                if isinstance(char_item, ast.Call) and isinstance(char_item.func, ast.Attribute)})
                if calls:
                    matches[f"{os.path.basename(rel)}:{statement.name}"] = [*calls[:12]]
            return matches

        call_graph.update(_lines_by_file(_cached(full, "call_graph", _call_graph_of)))
    call_graph = dict(list(call_graph.items())[:STEP_GRAPH_KEYS])

    artefacts: LinesByFile = {}
    for rel in list(steps) + envs + scripts + drivers:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        for artefact_path in findall_texts(r"[\"\']([\w./-]*(?:report|screenshot|junit|allure|video|trace|log)[\w./-]*)[\"\']",
                                        source_text, re.IGNORECASE):
            if "/" in artefact_path or artefact_path.endswith((".xml", ".json", ".html", ".png", ".log")):
                artefacts.setdefault(artefact_path, [])
                if rel not in artefacts[artefact_path]:
                    artefacts[artefact_path].append(rel)
    artefacts = {entry_key: entry_value[:3] for entry_key, entry_value in list(artefacts.items())[:40]}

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

    debts = {}
    for rel in list(steps) + page_objects + list(features) + drivers + envs:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        matches = _lines_matching(source_text, ('@skip', '@wip', 'fixme', 'hack', 'todo', 'xxx'), 6)
        if matches:
            debts[rel] = [element.strip()[:140] for element in matches]

    git_history: LinesByFile = {}
    ticket_links: dict[str, TicketLink] = {}
    log = ""
    try:
        log = subprocess.run(
            ["git", "-C", repo, "log", "--since=90.days", "--name-only",
             "--pretty=format:%H|%an|%ad|%s", "--date=short"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, check=False).stdout
    except (OSError, subprocess.SubprocessError, ValueError):
        log = ""
    commit_header: tuple[str, str, str] | None = None
    commit_ticket: str | None = None
    for source_line in log.splitlines():
        if "|" in source_line and len(source_line.split("|")) >= MIN_TABLE_COLUMNS:
            _commit_hash, who, when, subj = source_line.split("|", 3)
            commit_header = (who, when, subj)
            commit_ticket = None
            for token_text in findall_texts(r"\b([A-Z]{2,6}-\d+)\b", subj):
                ticket_links.setdefault(token_text, {"subject": subj, "files": []})
                commit_ticket = token_text
        elif source_line.strip() and commit_header is not None:
            commit_who, commit_when, commit_subject = commit_header
            git_history.setdefault(source_line.strip(), []).append(
                f"{commit_when} {commit_who}: {commit_subject[:60]}")
            if commit_ticket:
                ticket_links[commit_ticket]["files"].append(source_line.strip())
    git_commits: CountByName = {entry_key: len(entry_value) for entry_key, entry_value in git_history.items()}
    git_history = {entry_key: entry_value[:5] for entry_key, entry_value in
                   sorted(git_history.items(), key=descending_value_length)[:40]}
    git_commits = {entry_key: git_commits[entry_key] for entry_key in git_history}
    ticket_links = {entry_key: {"subject": entry_value["subject"], "files": sorted(set(entry_value["files"]))[:8]}
                    for entry_key, entry_value in list(ticket_links.items())[:40]}

    deps: PairsByFile = {}
    for symbol_name in ("requirements.txt", "pyproject.toml", "uv.lock", "Pipfile", "package.json"):
        full_path = os.path.join(repo, symbol_name)
        if os.path.exists(full_path):
            try:
                body_text = _slurp(full_path)
            except OSError:
                continue
            deps[symbol_name] = [*sorted(set(_capture_pairs(
                r"^\s*[\"\']?([A-Za-z][\w.-]+)[\"\']?\s*[=><~^]{1,2}\s*[\"\']?([\d][\w.+-]*)",
                body_text, re.MULTILINE)))[:40]]
    ci_section: dict[str, CiWorkflow] = {}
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
                "jobs": findall_texts(r"^\s{0,4}([a-z][\w-]*):\s*$", body_text, re.MULTILINE)[:12],
                "runs": findall_texts(r"(?:behave|pytest|run_[\w]+\.sh)[^\n]{0,60}", body_text)[:6],
            }

    required_env = sorted({node_count for node_count, files in env_names.items()
                           if any(file_path.endswith(".envrc") for file_path in files)})[:60]

    helpers_paths = list((helpers or {}).keys())
    auth: LinesByFile = {}
    for rel in list(steps) + envs + page_objects + drivers + helpers_paths:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        auth_lines = _lines_matching(source_text, ('auth', 'cognito', 'cookie', 'log_in', 'login', 'okta', 'session', 'sign_in', 'sso', 'token'), 4)
        if auth_lines:
            auth[rel] = [heading_text.strip()[:130] for heading_text in auth_lines]
    auth = dict(list(auth.items())[:12])

    shared_state: list[str] = []
    concurrency_notes: list[str] = []
    for rel in list(steps) + envs + page_objects:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        shared_state.extend(f"{os.path.basename(rel)}:{shared_name}" for shared_name in
                            findall_texts(r"^([A-Z_0-9]+)\s*=\s*(?:\{|\[|dict\(|list\()", source_text, re.MULTILINE))
        concurrency_notes.extend(f"{os.path.basename(rel)}: {note_line.strip()[:110]}" for note_line in
                                 _lines_matching(source_text, ('lock', 'mutex', 'not.thread.safe', 'serial', 'shared', 'singleton'), 2))
    serial_tags = sorted({token_text for file_path in features.values() for token_text in file_path["tags"]
                          if any(entry_key in token_text.lower() for entry_key in
                                 ("serial", "isolated", "nonparallel", "single"))})
    concurrency: Concurrency = {"shared_state": shared_state[:20], "serial_tags": serial_tags[:20],
                                "notes": concurrency_notes[:20]}

    failure_signatures: LinesByFile = {}
    for rel in list(steps) + page_objects + drivers + envs:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        for msg in findall_texts(r"(?:assert[^,\n]*,\s*|raise \w+\(\s*)f?[\"\']([^\"\']{25,140})",
                              source_text)[:6]:
            failure_signatures.setdefault(msg.strip(), []).append(os.path.basename(rel))
    failure_signatures = {entry_key: sorted(set(entry_value))[:3]
                          for entry_key, entry_value in list(failure_signatures.items())[:60]}

    safe_data: LinesByFile = {}
    for rel in data_files[:40]:
        try:
            with open(os.path.join(repo, rel), encoding="utf-8", errors="replace") as handle:
                body_text = handle.read(20000)
        except OSError:
            continue
        ids = findall_texts(r"[\"\'](?:id|productId|lineItemId|o1_?product)[\"\']\s*:\s*[\"\']?(\w{3,})",
                         body_text, re.IGNORECASE)[:20]
        if ids:
            safe_data[rel] = sorted(set(ids))[:20]
    for rel in list(features)[:60]:
        try:
            body_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        nums = findall_texts(r"\b(\d{4,7})\b", body_text)
        if nums:
            safe_data.setdefault("used in features", [])
            safe_data["used in features"] = sorted(set(safe_data["used in features"] + nums))[:40]

    slow_steps: dict[str, SlowStep] = {}
    for symbol_name, meta in list(history.items())[:120]:
        for rel, texts in steps.items():
            for token_text in texts:
                step_prefix = re.sub(r"\{[^}]*\}", "", token_text).strip()[:30].lower()
                if step_prefix and step_prefix in symbol_name.lower():
                    slow_step = slow_steps.setdefault(token_text, {"avg_s": 0, "seen": 0,
                                                                   "module": os.path.basename(rel)})
                    slow_step["avg_s"] = max(slow_step["avg_s"], meta["avg_s"])
                    slow_step["seen"] += 1
    slow_steps = dict(sorted(slow_steps.items(), key=_slowest_step_first)[:30])

    tag_meaning: TextByName = {}
    for rel in (docs or {}):
        try:
            body_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        for tag, sense in _capture_pairs(r"[`@](\w[\w.-]{2,})[`]?\s*[—:-]\s*([^\n]{10,120})", body_text)[:40]:
            tag_meaning.setdefault(tag, sense.strip())

    fragile: LinesByFile = {}
    for rel, locator_lines in locators.items():
        flagged = [element for element in locator_lines
                   if re.search(r"(?:deprecated|fragile|flaky|legacy|fallback|old)", element, re.IGNORECASE)]
        if flagged:
            fragile[rel] = flagged[:8]

    testid_owners: TextByName = {}
    for root in _product_roots():
        if not os.path.isdir(root):
            continue
        for other_path in _walk(root, ".tsx"):
            try:
                source_text = _slurp(other_path)
            except OSError:
                continue
            for tid in set(findall_texts(r"data-testid=[\"\'{]{1,2}([\w:.-]+)", source_text)):
                testid_owners.setdefault(tid, os.path.basename(other_path))
    testid_owners = dict(list(testid_owners.items())[:200])

    rules_corpus: list[str] = []
    for root in (os.getenv("RULES_REPO", "/rules"), os.path.join(repo, ".cursor", "rules")):
        if not os.path.isdir(root):
            continue
        for base, dirs, files in os.walk(root):
            dirs[:] = [dir_name for dir_name in dirs if not skipped(base, dir_name)]
            rules_corpus += [os.path.splitext(file_path)[0] for file_path in files if file_path.endswith(".mdc")]
    rules_corpus = sorted(set(rules_corpus))[:200]

    ui_strings: list[str] = []
    for root in _product_roots():
        if not os.path.isdir(root):
            continue
        for other_path in (_walk(root, ".tsx") + _walk(root, ".ts"))[:400]:
            try:
                source_text = _slurp(other_path)
            except OSError:
                continue
            ui_strings += findall_texts(r">\s*([A-Z][A-Za-z ]{4,40})\s*<", source_text)
    ui_strings = sorted(set(ui_strings))[:150]

    infra: dict[str, InfrastructureEntry] = {}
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
                "services": findall_texts(r"^\s{2}([a-z][\w-]*):\s*$", body_text, re.MULTILINE)[:20],
                "ports": sorted(set(findall_texts(r"(\d{2,5}):(?:\d{2,5})", body_text)))[:15],
                "health": findall_texts(r"(?:healthcheck|test:)\s*(.{0,80})", body_text)[:4],
            }
    for rel in scripts:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        health = findall_texts(r"https?://[\w.:%-]*/(?:health|healthz|health_check|ping)[\w/]*", source_text)
        if health:
            infra.setdefault("health endpoints", {"services": [], "ports": [], "health": []})
            infra["health endpoints"]["health"] = sorted(set(
                infra["health endpoints"]["health"] + health))[:12]

    schema_columns: dict[str, set[str]] = {}
    for sql_path in list(steps) + list(_walk(repo, ".sql")):
        rel = os.path.relpath(sql_path, repo) if os.path.isabs(sql_path) else sql_path
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        for tbl, cols in _capture_pairs(r"SELECT\s+(.{5,300}?)\s+FROM\s+([a-z_][\w.]*)",
                                    source_text, re.IGNORECASE | re.DOTALL)[:20]:
            symbol_name = cols.strip()
            fields = [candidate.strip().split()[-1] for candidate in tbl.split(",")][:12]
            schema_columns.setdefault(symbol_name, set()).update(file_path for file_path in fields if re.match(r"^\w+$", file_path))
    schemas: LinesByFile = {entry_key: sorted(entry_value)[:20] for entry_key, entry_value in list(schema_columns.items())[:25]}

    owners: LinesByFile = {}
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

    env_differences: LinesByFile = {}
    for rel in list(steps) + envs + scripts:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        env_lines = _lines_matching(source_text, ('dev', 'envs==s"\':uat', 'local', 'prod'), 4)
        if env_lines:
            env_differences[rel] = [heading_text.strip()[:120] for heading_text in env_lines]
    env_differences = dict(list(env_differences.items())[:15])

    past_bugs: list[PastRun] = []
    base_url = os.getenv("RUNS_API_READ", "")
    if base_url:
        run_rows: JsonValue = []
        try:
            opened = _http_opener().open(f"{base_url}/r/runs?limit=40", timeout=10)
            if isinstance(opened, http.client.HTTPResponse):
                with opened:
                    run_rows = parse_json(opened.read().decode() or "[]")
        except (OSError, http.client.HTTPException, ValueError):
            run_rows = []
        if not isinstance(run_rows, list):
            run_rows = []
        for map_row in run_rows:
            if isinstance(map_row, dict) and map_row.get("verdict"):
                summary_value = map_row.get("summary") or ""
                past_bugs.append({"run": map_row.get("id"), "ticket": map_row.get("ticket"),
                                  "verdict": map_row.get("verdict"),
                                  "summary": summary_value[:160] if isinstance(summary_value, str) else ""})
    past_bugs = past_bugs[:20]

    baselines = [os.path.relpath(other_path, repo) for other_path in
                 _walk(repo, ".png") + _walk(repo, ".jpg")
                 if any(entry_key in "/" + os.path.relpath(other_path, repo).lower()
                        for entry_key in ("baseline", "expected", "golden", "snapshot"))][:40]

    feature_style: FeatureStyle = {}
    for rel in list(features)[:1]:
        try:
            body_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        feature_style = {
            "sample": rel,
            "first_scenario": "\n".join(body_text.splitlines()[:40])[:1200],
            "uses_outlines": "Scenario Outline" in body_text,
            "example_headers": findall_texts(r"^\s*\|(.+)\|\s*$", body_text, re.MULTILINE)[:3],
        }

    pytest_tests: LinesByFile = {}
    fixtures: LinesByFile = {}
    markers: list[str] = []
    for other_path in _walk(repo, ".py"):
        rel = os.path.relpath(other_path, repo)
        base = os.path.basename(other_path)
        if not (base.startswith("test_") or base.endswith("_test.py") or base == "conftest.py"):
            continue

        def _pytest_of(other_path: str = other_path) -> JsonObject:
            tree = _parse_source(other_path)
            if tree is None:
                return {"cases": [], "fixs": [], "markers": []}
            cases: list[str] = []
            fixs: list[str] = []
            marks: list[str] = []
            for ast_node in ast.walk(tree):
                if not isinstance(ast_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                decs: list[str] = []
                for dir_name in ast_node.decorator_list:
                    file_path = dir_name.func if isinstance(dir_name, ast.Call) else dir_name
                    decs.append(file_path.attr if isinstance(file_path, ast.Attribute) else _name_id(file_path))
                if ast_node.name.startswith("test"):
                    cases.append(ast_node.name + (f" [{', '.join(decs)}]" if decs else ""))
                    marks += [element for element in decs if element not in ("parametrize", "fixture")]
                elif "fixture" in decs:
                    fixs.append(ast_node.name)
            return {"cases": [*cases], "fixs": [*fixs], "markers": [*marks]}

        pytest_found = _pytest_ast(_cached(other_path, "pytest_ast", _pytest_of))
        if pytest_found["cases"]:
            pytest_tests[rel] = pytest_found["cases"][:30]
        if pytest_found["fixs"]:
            fixtures[rel] = pytest_found["fixs"][:30]
        markers += pytest_found["markers"]

    js_tests: LinesByFile = {}
    for ext in (".spec.ts", ".spec.js", ".test.ts", ".test.js"):
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            try:
                body_text = _slurp(other_path)
            except OSError:
                continue
            names = findall_texts(r"(?:describe|it|test)\s*\(\s*[\"\'`]([^\"\'`]{3,80})", body_text)
            if names:
                js_tests[rel] = names[:25]

    test_config: LinesByFile = {}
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

    other_suites: SuitesByRunner = {}

    cypress: dict[str, SuiteFile] = {}
    for ext in (".cy.ts", ".cy.js", ".e2e.ts", ".e2e.js"):
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            try:
                body_text = _slurp(other_path)
            except OSError:
                continue
            cypress[rel] = findall_texts(r"(?:describe|it|context)\s*\(\s*[\"\'`]([^\"\'`]{3,80})",
                                      body_text)[:20]
    if cypress:
        other_suites["cypress"] = dict(list(cypress.items())[:30])

    robot: dict[str, SuiteFile] = {}
    for other_path in _walk(repo, ".robot"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        cases = findall_texts(r"^(\S.+)$", body_text.split("*** Test Cases ***")[-1], re.MULTILINE)[:20] \
            if "*** Test Cases ***" in body_text else []
        kws = findall_texts(r"^(\S.+)$", body_text.split("*** Keywords ***")[-1], re.MULTILINE)[:20] \
            if "*** Keywords ***" in body_text else []
        robot[rel] = {"tests": [candidate.strip() for candidate in cases][:15],
                      "keywords": [entry_key.strip() for entry_key in kws][:15]}
    if robot:
        other_suites["robot"] = dict(list(robot.items())[:20])

    jvm: dict[str, SuiteFile] = {}
    for ext in (".java", ".kt"):
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            try:
                body_text = _slurp(other_path)
            except OSError:
                continue
            cases = findall_texts(r"@(?:Test|ParameterizedTest)[^\n]*\n\s*(?:public\s+)?\w[\w<>\[\] ]*\s+(\w+)\s*\(",
                               body_text)
            glue = findall_texts(r"@(?:Given|When|Then|And)\s*\(\s*[\"\']([^\"\']{5,90})", body_text)
            if cases or glue:
                jvm[rel] = {"tests": cases[:20], "step_glue": glue[:20]}

    for ext in (".scala",):
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            try:
                body_text = _slurp(other_path)
            except OSError:
                continue
            cases = findall_texts(r'(?:test|it|should)\s*\(\s*[\"\']([^\"\']{3,90})', body_text)
            glue = findall_texts(r'(?:Given|When|Then|And)\s*\(\s*[\"\']([^\"\']{5,90})', body_text)
            if cases or glue:
                jvm[rel] = {"tests": cases[:20], "step_glue": glue[:20]}
    if jvm:
        other_suites["jvm"] = dict(list(jvm.items())[:40])

    cucumber_js: dict[str, SuiteFile] = {}
    for ext in (".ts", ".js", ".tsx", ".mjs"):
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            if any(entry_key in "/" + rel.lower() for entry_key in ("node_modules", "/dist/", "/build/")):
                continue
            try:
                body_text = _slurp(other_path)
            except OSError:
                continue
            phrases = _first_texts(
                r"\b(?:Given|When|Then|defineStep)\s*\(\s*(?:/([^/]{5,90})/|[\"\'`]([^\"\'`]{5,90}))",
                body_text)
            if phrases:
                cucumber_js[rel] = phrases[:25]
    if cucumber_js:
        other_suites["cucumber-js"] = dict(list(cucumber_js.items())[:40])

    go_tests: dict[str, SuiteFile] = {}
    for other_path in _walk(repo, "_test.go"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        go_tests[rel] = findall_texts(r"^func\s+(Test\w+|Benchmark\w+|Fuzz\w+)\s*\(", body_text, re.MULTILINE)[:25]
    if go_tests:
        other_suites["go"] = dict(list(go_tests.items())[:30])

    rspec: dict[str, SuiteFile] = {}
    for other_path in _walk(repo, "_spec.rb"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        rspec[rel] = findall_texts(r"(?:describe|context|it)\s+[\"\']([^\"\']{3,80})", body_text)[:20]
    if rspec:
        other_suites["rspec"] = dict(list(rspec.items())[:30])

    dotnet: dict[str, SuiteFile] = {}
    for ext in (".cs",):
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            try:
                body_text = _slurp(other_path)
            except OSError:
                continue
            cases = findall_texts(r"\[(?:Fact|Theory|Test|TestMethod)\][\s\S]{0,200}?\b(\w+)\s*\(", body_text)[:20]
            glue = findall_texts(r"\[(?:Given|When|Then)\(@?[\"\']([^\"\']{5,90})", body_text)[:20]
            if cases or glue:
                dotnet[rel] = {"tests": cases, "step_glue": glue}
    if dotnet:
        other_suites["dotnet"] = dict(list(dotnet.items())[:30])

    php: dict[str, SuiteFile] = {}
    for other_path in _walk(repo, ".php"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        cases = findall_texts(r"function\s+(test\w+)\s*\(", body_text)[:20]
        glue = findall_texts(r"@(?:Given|When|Then)\s+(.{5,90})", body_text)[:20]
        if cases or glue:
            php[rel] = {"tests": cases, "step_glue": [group_items.strip() for group_items in glue]}
    if php:
        other_suites["php"] = dict(list(php.items())[:30])

    rust: dict[str, SuiteFile] = {}
    for other_path in _walk(repo, ".rs"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        cases = findall_texts(r"#\[(?:test|tokio::test)\]\s*(?:async\s+)?fn\s+(\w+)", body_text)[:20]
        if cases:
            rust[rel] = cases
    if rust:
        other_suites["rust"] = dict(list(rust.items())[:30])

    swift: dict[str, SuiteFile] = {}
    for other_path in _walk(repo, ".swift"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        cases = findall_texts(r"func\s+(test\w+)\s*\(", body_text)[:20]
        if cases:
            swift[rel] = cases
    if swift:
        other_suites["swift"] = dict(list(swift.items())[:30])

    ruby_cucumber: dict[str, SuiteFile] = {}
    for other_path in _walk(repo, ".rb"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        glue = findall_texts(r"^(?:Given|When|Then)\s*[(/]\s*[\"\'/]?([^\"\'/\n]{5,90})", body_text, re.MULTILINE)[:20]
        if glue:
            ruby_cucumber[rel] = glue
    if ruby_cucumber:
        other_suites["cucumber-ruby"] = dict(list(ruby_cucumber.items())[:30])

    declarative: LinesByFile = {}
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

    contracts: LinesByFile = {"openapi": [], "graphql": [], "migrations": [], "mocks": [],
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
                contracts["images"] += findall_texts(r"(?:image|FROM)\s*:?\s*([\w./-]+:[\w.-]+)", body_text)[:20]
    for rel in list(steps) + scripts + envs:
        try:
            source_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        contracts["secret_paths"] += findall_texts(
            r"(?:vault|secretsmanager|ssm|aws_secret|SecretId)\W{1,4}([\w/.-]{4,60})", source_text, re.IGNORECASE)[:10]
    contracts = {entry_key: sorted(set(entry_value))[:30] for entry_key, entry_value in contracts.items()}

    contract_endpoints: list[str] = []
    contract_graphql: list[str] = []
    contract_migration_tables: list[str] = []
    contract_i18n_keys: list[str] = []
    contract_flags: list[str] = []
    for rel in contracts.get("openapi", []):
        try:
            body_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        if rel.endswith(".json"):
            try:
                document = parse_json(body_text)
                paths = document.get("paths") if isinstance(document, dict) else None
                if isinstance(paths, dict):
                    for path_, operations in paths.items():
                        if isinstance(operations, dict):
                            contract_endpoints.extend(f"{method.upper()} {path_}" for method in operations)
            except ValueError:
                pass
        else:
            route_path: str | None = None
            for source_line in body_text.splitlines():
                route_match = re.match(r"^\s{2}(/[\w/{}.-]+):\s*$", source_line)
                if route_match:
                    route_path = group_text(route_match, 1)
                elif route_path and re.match(r"^\s{4}(get|post|put|patch|delete):", source_line):
                    contract_endpoints.append(
                        f"{source_line.strip().rstrip(':').upper()} {route_path}")
    for rel in contracts.get("graphql", []):
        try:
            body_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        contract_graphql += findall_texts(
            r"^\s*(?:type|input|enum|interface)\s+(\w+)", body_text, re.MULTILINE)[:40]
    for rel in contracts.get("migrations", []):
        try:
            body_text = _slurp(os.path.join(repo, rel))
        except OSError:
            continue
        for tbl, cols in _capture_pairs(r"CREATE TABLE(?:\s+IF NOT EXISTS)?\s+([\w.\"]+)\s*\(([^;]{0,600})",
                                    body_text, re.IGNORECASE):
            names = findall_texts(r"^\s*[\"`]?(\w+)[\"`]?\s+\w", cols, re.MULTILINE)[:15]
            contract_migration_tables.append(f"{tbl.strip()}({', '.join(names)})")
    for rel in contracts.get("i18n", [])[:10]:
        try:
            with open(os.path.join(repo, rel), encoding="utf-8", errors="replace") as handle:
                body_text = handle.read(60000)
        except OSError:
            continue
        contract_i18n_keys += findall_texts(r'[\"\'](\w[\w.-]{2,40})[\"\']\s*:', body_text)[:40]
    for rel in contracts.get("feature_flags", [])[:10]:
        try:
            with open(os.path.join(repo, rel), encoding="utf-8", errors="replace") as handle:
                body_text = handle.read(40000)
        except OSError:
            continue
        contract_flags += findall_texts(r'[\"\'](\w[\w._-]{2,50})[\"\']\s*[:=]', body_text)[:40]
    contract_details: ContractDetails = {
        "endpoints": sorted(set(contract_endpoints))[:60],
        "graphql": sorted(set(contract_graphql))[:60],
        "migration_tables": sorted(set(contract_migration_tables))[:60],
        "i18n_keys": sorted(set(contract_i18n_keys))[:60],
        "flags": sorted(set(contract_flags))[:60],
    }

    ci_tags: LinesByFile = {}
    for path in (ci_section or {}):
        try:
            body_text = _slurp(os.path.join(repo, path))
        except OSError:
            continue
        tg2 = findall_texts(r"--tags[= ]+([^\s\"\']+)", body_text)
        if tg2:
            ci_tags[path] = sorted(set(tg2))[:12]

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
    languages = dict(sorted(languages.items(), key=_highest_count_first))

    map_entry: dict[str, list[str] | list[StringPair]] = {}
    for rel in ("main.py", "app.py", "manage.py", "__main__.py", "index.ts",
                "index.js", "src/index.ts", "src/main.ts", "main.go", "cmd",
                "Makefile", "package.json", "Cargo.toml", "go.mod", "Dockerfile"):
        full_path = os.path.join(repo, rel)
        if not os.path.exists(full_path):
            continue
        if rel == "package.json":
            try:
                package = parse_json(_slurp(full_path))
                package_scripts = package.get("scripts") if isinstance(package, dict) else None
                script_pairs: list[StringPair] = []
                if isinstance(package_scripts, dict):
                    script_pairs = [(npm_script, npm_command) for npm_script, npm_command in package_scripts.items()
                                    if isinstance(npm_command, str)]
                map_entry["package.json scripts"] = script_pairs[:15]
            except (OSError, ValueError):
                pass
        elif rel == "Makefile":
            try:
                body_text = _slurp(full_path)
            except OSError:
                body_text = ""
            map_entry["make targets"] = findall_texts(r"^([a-zA-Z][\w.-]*):(?!=)", body_text, re.MULTILINE)[:20]
        elif rel == "Dockerfile":
            try:
                body_text = _slurp(full_path)
            except OSError:
                body_text = ""
            cmds = findall_texts(r"^(?:CMD|ENTRYPOINT)\s+(.+)$", body_text, re.MULTILINE)[:4]
            if cmds:
                map_entry["container starts with"] = cmds
        else:
            map_entry[rel] = ["present"]
    go_binaries = [os.path.relpath(other_path, repo) for other_path in _walk(repo, ".go")
                   if os.path.basename(other_path) == "main.go"]
    if go_binaries:
        map_entry["go binaries"] = go_binaries
    map_entry = {entry_key: entry_value[:15] for entry_key, entry_value in map_entry.items()}

    exports: LinesByFile = {}
    for other_path in _walk(repo, ".py"):
        rel = os.path.relpath(other_path, repo)
        if "/test" in "/" + rel or "/steps/" in "/" + rel:
            continue

        def _exports_of(other_path: str = other_path) -> JsonValue:
            tree = _parse_source(other_path)
            if tree is None:
                return []
            return [number.name for number in tree.body
                    if isinstance(number, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                    and not number.name.startswith("_")]

        exported_names = _string_list(_cached(other_path, "exports_py", _exports_of))
        if exported_names:
            exports[rel] = exported_names[:20]
    for ext in (".ts", ".tsx", ".js"):
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            if any(entry_key in "/" + rel for entry_key in ("node_modules", "/dist/", ".spec.", ".test.")):
                continue
            try:
                body_text = _slurp(other_path)
            except OSError:
                continue
            names = findall_texts(r"export\s+(?:default\s+)?(?:async\s+)?"
                               r"(?:function|class|const|interface|type)\s+(\w+)", body_text)
            if names:
                exports[rel] = names[:20]
    for other_path in _walk(repo, ".go"):
        rel = os.path.relpath(other_path, repo)
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        names = findall_texts(r"^func\s+(?:\([^)]*\)\s*)?([A-Z]\w+)", body_text, re.MULTILINE)
        names += findall_texts(r"^type\s+([A-Z]\w+)", body_text, re.MULTILINE)
        if names:
            exports[rel] = sorted(set(names))[:20]
    exports = dict(sorted(exports.items(), key=descending_value_length)[:60])

    routes_served: list[str] = []
    for other_path in _walk(repo, ".py") + _walk(repo, ".ts") + _walk(repo, ".js") \
            + _walk(repo, ".go") + _walk(repo, ".java") + _walk(repo, ".rb"):
        rel = os.path.relpath(other_path, repo)
        if any(entry_key in "/" + rel for entry_key in ("node_modules", "/dist/")):
            continue
        body_text = _slurp(other_path)
        served_in = os.path.basename(rel)
        routes_served.extend(
            f"{verb.upper()} {route}  ({served_in})"
            for verb, route in _capture_pairs(
                r"@(?:app|router|blueprint|bp)\.(get|post|put|patch|delete)\(\s*[\"\']([^\"\']+)",
                body_text, re.IGNORECASE))
        routes_served.extend(
            f"{verb.upper()} {route}  ({served_in})"
            for verb, route in _capture_pairs(
                r"(?:app|router)\.(get|post|put|patch|delete)\(\s*[\"\'`]([^\"\'`]+)", body_text))
        routes_served.extend(
            f"{route}  ({served_in})"
            for route in findall_texts(r"(?:HandleFunc|Handle)\(\s*[\"\']([^\"\']+)", body_text))
        routes_served.extend(
            f"{route}  ({served_in})"
            for route in findall_texts(
                r"@(?:Get|Post|Put|Patch|Delete|RequestMapping)\w*\(\s*[\"\']([^\"\']+)", body_text))
        routes_served.extend(
            f"{verb.upper()} {route}  ({served_in})"
            for verb, route in _capture_pairs(
                r"^\s*(get|post|put|patch|delete)\s+[\"\']([^\"\']+)", body_text, re.MULTILINE))
    routes_served = sorted(set(routes_served))[:80]

    models: LinesByFile = {}
    for other_path in _walk(repo, ".py"):
        rel = os.path.relpath(other_path, repo)
        body_text = _slurp(other_path)
        for cls in findall_texts(r"class\s+(\w+)\s*\((?:[\w.]*(?:Base|Model|Document)[\w.]*)\)", body_text):
            fields = findall_texts(r"^\s{4}(\w+)\s*[:=]\s*(?:Column|models\.|Field|mapped_column)", body_text, re.MULTILINE)
            models[f"{cls} ({os.path.basename(rel)})"] = sorted(set(fields))[:15]
    for other_path in _walk(repo, ".prisma"):
        try:
            body_text = _slurp(other_path)
        except OSError:
            continue
        for symbol_name, fields_block in _capture_pairs(r"model\s+(\w+)\s*\{([^}]*)\}", body_text):
            models[f"{symbol_name} (prisma)"] = findall_texts(r"^\s*(\w+)\s+\w", fields_block, re.MULTILINE)[:15]
    models = dict(list(models.items())[:30])

    import_targets: dict[str, set[str]] = {}
    import_sites: dict[tuple[str, str, str], int] = {}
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
        for import_match in re.finditer(r"(?:^from\s+([\w.]+)|^import\s+([\w.]+)|from\s+[\"\']([^\"\']+))",
                                        body_text, re.MULTILINE):
            symbol_name = (group_text(import_match, 1) or group_text(import_match, 2) or group_text(import_match, 3)) \
                .lstrip("./").split(".")[0].split("/")[0]
            if symbol_name in tops and symbol_name != top:
                import_targets.setdefault(top, set()).add(symbol_name)
                site = (top, symbol_name, other_path)
                import_sites.setdefault(
                    site, body_text.count("\n", 0, import_match.start()) + 1)
    import_graph: LinesByFile = {entry_key: sorted(entry_value)[:10] for entry_key, entry_value in sorted(import_targets.items())[:25]}

    workspaces: list[JsonValue] = []
    pkg_json = os.path.join(repo, "package.json")
    if os.path.exists(pkg_json):
        try:
            package_manifest = parse_json(_slurp(pkg_json))
            workspaces_section = package_manifest.get("workspaces") if isinstance(package_manifest, dict) else None
            declared_workspaces = workspaces_section.get("packages") if isinstance(workspaces_section, dict) else workspaces_section
            if isinstance(declared_workspaces, list):
                workspaces = declared_workspaces
        except (OSError, ValueError):
            pass
    for symbol_name in ("pnpm-workspace.yaml", "lerna.json", "turbo.json", "go.work", "Cargo.toml"):
        if os.path.exists(os.path.join(repo, symbol_name)):
            workspaces.append(symbol_name)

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

    ctx = extract.Ctx(repo=repo, code_files=tuple(code_files), read=_read)

    messaging: LinesByFile = {}
    grpc_services: LinesByFile = {}
    schedules: LinesByFile = {}
    k8s: dict[str, K8sManifest] = {}
    iac: PairsByFile = {}
    cache_keys: list[str] = []
    permissions: LinesByFile = {}
    observability: Observability = {"metrics": [], "log_fields": [], "spans": []}
    error_types: TextByName = {}
    cli_commands: LinesByFile = {}
    frontend: Frontend = {"components": [], "stores": [], "hooks": []}
    adrs: list[str] = []
    coverage: LinesByFile = {}
    source_sizes: list[tuple[str, int]] = []
    dep_licenses: LinesByFile = {}

    for rel in code_files:
        body_text = _read(rel)
        if not body_text:
            continue
        base_name = os.path.basename(rel)
        low = rel.lower()

        topics = findall_texts(r"(?:topic|queue|exchange|subject|channel)\W{1,4}[\"\']([\w.\-/]{3,60})[\"\']",
                            body_text, re.IGNORECASE)[:10]
        if topics:
            messaging.setdefault(rel, [])
            messaging[rel] = sorted(set(messaging[rel] + topics))[:12]

        if rel.endswith(".proto"):
            for svc, block in _capture_pairs(r"service\s+(\w+)\s*\{([^}]*)\}", body_text):
                grpc_services[svc] = findall_texts(r"rpc\s+(\w+)", block)[:20]

        cron = findall_texts(r"[\"\']?((?:[\d*/,\-]+\s+){4}[\d*/,\-]+)[\"\']?", body_text)[:6]
        dag = findall_texts(r"(?:DAG|schedule_interval|@daily|@hourly|CronJob|crontab)\W{0,4}([\w@*/ ,\-:]{3,40})",
                         body_text)[:6]
        if cron or dag:
            schedules[rel] = sorted(set(cron + dag))[:8]

        if rel.endswith((".yaml", ".yml")) and re.search(r"^kind:\s*\w+", body_text, re.MULTILINE):
            kinds = findall_texts(r"^kind:\s*(\w+)", body_text, re.MULTILINE)
            names = findall_texts(r"^\s{2}name:\s*([\w.-]+)", body_text, re.MULTILINE)
            k8s[rel] = {"kinds": sorted(set(kinds))[:8], "names": sorted(set(names))[:8]}

        if rel.endswith(".tf"):
            iac[rel] = [*_capture_pairs(r'^resource\s+"([\w.-]+)"\s+"([\w.-]+)"', body_text, re.MULTILINE)[:15]]

        cache_keys += findall_texts(r"(?:redis|cache)\w*\.(?:get|set|setex|hset|expire)\(\s*[\"\'`f]{0,2}([\w:{}.\-]{3,50})",
                                 body_text, re.IGNORECASE)[:10]

        perms = _first_texts(r"(?:@(?:requires?|has_perm|roles?|scope|authorize)\w*\(\s*[\"\']([^\"\']{2,40})"
                                r"|PERMISSION\w*\s*=\s*[\"\']([^\"\']{2,40}))", body_text)[:10]
        if perms:
            permissions[rel] = sorted(set(perms))[:12]

        observability["metrics"] += findall_texts(r"(?:Counter|Gauge|Histogram|Summary|metrics?\.\w+)\(\s*[\"\']([\w.:_-]{3,60})",
                                               body_text)[:8]
        observability["spans"] += findall_texts(r"(?:start_span|start_as_current_span|tracer\.\w+)\(\s*[\"\']([\w.:_-]{3,60})",
                                             body_text)[:8]
        observability["log_fields"] += findall_texts(r"log\w*\.(?:info|warn|error|debug)\([^)]*?[\"\'](\w{3,30})[\"\']\s*:",
                                                  body_text)[:8]

        for exc in findall_texts(r"class\s+(\w*(?:Error|Exception)\w*)\s*[\(:]", body_text)[:10]:
            error_types.setdefault(exc, os.path.basename(rel))

        cmds = findall_texts(r"@(?:click|app|cli)\.command\(\s*(?:[\"\']([^\"\']+)[\"\'])?", body_text)[:10]
        cmds += findall_texts(r"add_parser\(\s*[\"\']([^\"\']+)", body_text)[:10]
        cmds += findall_texts(r"Use:\s*[\"\']([\w -]+)", body_text)[:10]
        cmds = [candidate for candidate in cmds if candidate]
        if cmds:
            cli_commands[rel] = sorted(set(cmds))[:12]

        if rel.endswith((".tsx", ".jsx")):
            comp = findall_texts(r"(?:export\s+(?:default\s+)?(?:function|const)\s+)([A-Z]\w+)", body_text)[:10]
            frontend["components"] += [f"{candidate} ({base_name})" for candidate in comp]
        if re.search(r"create(?:Store|Slice)|configureStore|zustand|useReducer", body_text):
            frontend["stores"].append(rel)
        frontend["hooks"] += findall_texts(r"export\s+(?:default\s+)?(?:function|const)\s+(use[A-Z]\w+)", body_text)[:10]

        if ("/adr" in "/" + low or re.match(r"^\d{3,4}-", base_name)) and rel.endswith(".md"):
            title = next((text_line.strip("# ").strip() for text_line in body_text.splitlines() if text_line.startswith("#")), base_name)
            adrs.append(f"{rel} — {title[:90]}")

        if base_name in ("coverage.xml", "lcov.info", "coverage-summary.json"):
            pct = _first_texts(r'line-rate="([\d.]+)"|"pct"\s*:\s*([\d.]+)|LF:(\d+)', body_text)[:3]
            coverage[rel] = pct or ["present"]

        if base_name in ("package.json", "requirements.txt", "go.mod", "Cargo.toml", "pom.xml"):
            dep_licenses[rel] = findall_texts(r"[\"\']?license[\"\']?\s*[:=]\s*[\"\']?([\w.\-+ ]{2,30})",
                                           body_text, re.IGNORECASE)[:8]

    for rel in code_files:
        try:
            size = os.path.getsize(os.path.join(repo, rel))
        except OSError:
            continue
        if rel.endswith((".py", ".ts", ".tsx", ".js", ".go", ".java", ".rb", ".cs")):
            source_sizes.append((rel, size))
    hotspots: list[str] = [f"{completed} ({string_item // 1024} KB)" for completed, string_item in
                           sorted(source_sizes, key=_highest_count_first)[:20]]

    observability = {
        "metrics": sorted(set(observability["metrics"]))[:30],
        "log_fields": sorted(set(observability["log_fields"]))[:30],
        "spans": sorted(set(observability["spans"]))[:30],
    }
    cache_keys = sorted(set(cache_keys))[:30]
    frontend = {
        "components": sorted(set(frontend["components"]))[:30],
        "stores": sorted(set(frontend["stores"]))[:30],
        "hooks": sorted(set(frontend["hooks"]))[:30],
    }

    xrefs: list[XrefRow] = []

    def _full(rel_path: str) -> str:
        return os.path.join(repo, rel_path)
    defined_at: dict[str, str] = {}
    homes_py: dict[str, set[str]] = {}
    class_homes_py: dict[str, set[str]] = {}
    homes_tsjs: dict[str, set[str]] = {}
    homes_go: dict[str, set[str]] = {}
    call_stats: dict[str, CallStats] = {}

    def _stats(lang: str) -> CallStats:
        return call_stats.setdefault(lang, {"sites": 0, "resolved": 0,
                                            "ambiguous": 0, "edges": 0,
                                            "marked": 0})

    def _count(lang: str, symbol_name: str, homes: dict[str, set[str]]) -> str:
        row_cells = _stats(lang)
        row_cells["sites"] += 1
        where = homes.get(symbol_name) or set()
        if where:
            row_cells["resolved"] += 1
        if len(where) > 1:
            row_cells["ambiguous"] += 1
            return "?"
        return ""

    def _edge(lang: str, rel: str, func: str, symbol_name: str, where: Collection[str],
              *, resolution: str, source_line: int) -> None:
        marked = resolution == "ambiguous"
        if marked:
            _stats(lang)["marked"] += 1
        else:
            _stats(lang)["edges"] += 1
        xrefs.append({"subject": f"{_full(rel)}:{func}", "edge": "calls",
                      "object": symbol_name,
                      "file": (None if marked or len(where) != 1
                               else _full(min(where))),
                      "candidates": sorted(_full(word) for word in where),
                      "line": source_line, "resolution": resolution})

    def _edge_text(row_entry: XrefRow) -> str:
        files = "|".join(sorted({os.path.basename(word)
                                 for word in row_entry["candidates"]}))
        mark = "?" if row_entry["resolution"] == "ambiguous" else ""
        return f"{row_entry['object']} ({files}){mark}"

    def _graph_from_xrefs(map_rows: list[XrefRow]) -> LinesByFile:
        runs: list[tuple[str, set[str]]] = []
        for map_row in map_rows:
            if map_row["edge"] != "calls":
                continue
            if runs and runs[-1][0] == map_row["subject"]:
                runs[-1][1].add(_edge_text(map_row))
            else:
                runs.append((map_row["subject"], {_edge_text(map_row)}))
        collected: LinesByFile = {}
        for subject, texts in runs:
            rel, _, func = subject.rpartition(":")
            collected[f"{os.path.basename(rel)}:{func}"] = sorted(texts)[:8]
        return collected

    def _module_target(module: str, level: int, rel: str) -> str | None:
        pieces = [path_item for path_item in (module or "").split(".") if path_item]
        if not level:
            return "/".join(pieces) or None
        here = rel.replace(os.sep, "/").split("/")[:-1]
        parent_dir = level - 1
        if parent_dir > len(here):
            return None
        return "/".join(here[:len(here) - parent_dir] + pieces)

    def _module_homes(module: str, level: int, rel: str, where: Iterable[str]) -> set[str]:
        target = _module_target(module, level, rel)
        if target is None:
            return set()
        hits: set[str] = set()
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

    def _module_is_here(module: str, level: int, rel: str, files: Collection[str],
                        homes: Collection[str] | None = None) -> bool:
        target = _module_target(module, level, rel)
        if target is None:
            return False
        if not target:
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

    def _alias_sort_key(reference: AliasRef) -> tuple[str, int, str]:
        return (reference["qualified"], reference["level"], reference["module"])

    raw_calls_by_rel: dict[str, PythonFileFacts] = {}
    for rel in code_files:
        if not rel.endswith(".py"):
            continue
        full = os.path.join(repo, rel)

        def _func_calls_of(rel: str = rel) -> JsonObject:
            try:
                tree = ast.parse(_read(rel))
            except (SyntaxError, ValueError):
                return {"defs": [], "calls": {}, "names": {}, "imports": {},
                        "mods": {}, "refrom": {}, "aliases": {}, "recv": {},
                        "made": {}, "classes": {}, "owner": {}, "at": {}}
            imports: dict[str, ImportRef] = {}
            aliases: dict[str, AliasRef] = {}
            refrom: dict[str, list[ImportRef]] = {}
            for tree_node in ast.walk(tree):
                if isinstance(tree_node, ast.ImportFrom):
                    package = tree_node.module or ""
                    for alias in tree_node.names:
                        imports[alias.asname or alias.name] = {"module": package, "level": tree_node.level}
                        aliases[alias.asname or alias.name] = {
                            "qualified": f"{package}.{alias.name}" if package else alias.name,
                            "level": tree_node.level, "module": package}
                        if alias.asname in (None, alias.name):
                            source_line: ImportRef = {"module": package, "level": tree_node.level}
                            lines = refrom.setdefault(alias.name, [])
                            if source_line not in lines:
                                lines.append(source_line)
                elif isinstance(tree_node, ast.Import):
                    for alias in tree_node.names:
                        if alias.asname:
                            aliases[alias.asname] = {"qualified": alias.name, "level": 0, "module": alias.name}
                        elif "." not in alias.name:
                            aliases[alias.name] = {"qualified": alias.name, "level": 0, "module": alias.name}
            classes: dict[str, ClassFacts] = {}
            owner: TextByName = {}
            for tree_node in ast.walk(tree):
                if not isinstance(tree_node, ast.ClassDef):
                    continue
                bases: list[list[str]] = []
                for base_node in tree_node.bases:
                    if isinstance(base_node, ast.Name):
                        bases.append(["n", base_node.id])
                    elif isinstance(base_node, ast.Attribute) \
                            and isinstance(base_node.value, ast.Name):
                        bases.append(["a", base_node.value.id, base_node.attr])
                    else:
                        bases.append(["?"])
                methods = sorted({member.name for member in tree_node.body if isinstance(
                    member, (ast.FunctionDef, ast.AsyncFunctionDef))})
                classes[tree_node.name] = {"bases": bases, "methods": methods}
                for method in methods:
                    owner[method] = ("?" if owner.get(method, tree_node.name)
                                     != tree_node.name else tree_node.name)
            holder_of: dict[ast.AST, ast.FunctionDef | ast.AsyncFunctionDef | None] = {}
            pending: list[tuple[ast.AST, ast.FunctionDef | ast.AsyncFunctionDef | None]] = [(tree, None)]
            while pending:
                tree_node, holder = pending.pop()
                for child in ast.iter_child_nodes(tree_node):
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        holder_of[child] = holder
                        pending.append((child, child))
                    else:
                        pending.append((child, holder))

            defs: list[str] = []
            calls: LinesByFile = {}
            names: LinesByFile = {}
            mods: dict[str, dict[str, list[AliasRef]]] = {}
            recv: dict[str, LinesByFile] = {}
            made: dict[str, LinesByFile] = {}
            location: dict[str, CountByName] = {}
            built_of: dict[ast.FunctionDef | ast.AsyncFunctionDef, dict[str, set[str]]] = {}
            recv_of: dict[ast.FunctionDef | ast.AsyncFunctionDef, dict[str, set[str]]] = {}
            for tree_node in ast.walk(tree):
                if not isinstance(tree_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                defs.append(tree_node.name)
                targets: set[str] = set()
                bare: set[str] = set()
                reported: dict[str, list[AliasRef]] = {}
                on_what: dict[str, set[str]] = {}
                built: dict[str, set[str]] = {}
                first: dict[str, int] = {}

                def note_call(callee: str, lineno: int, first: dict[str, int] = first) -> None:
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
                        on_what.setdefault(candidate.func.attr, set()).add(
                            _receiver_token(candidate.func.value))
                        through = aliases.get(_name_id(candidate.func.value))
                        if through:
                            affected = reported.setdefault(candidate.func.attr, [])
                            if through not in affected:
                                affected.append(through)
                calls[tree_node.name] = sorted(token_text for token_text in targets if token_text)
                names[tree_node.name] = sorted(bare_name for bare_name in bare if bare_name)
                if reported:
                    mods[tree_node.name] = {entry_key: sorted(entry_value, key=_alias_sort_key) for entry_key, entry_value in reported.items()}
                recv[tree_node.name] = {entry_key: sorted(entry_value) for entry_key, entry_value in on_what.items()}
                location[tree_node.name] = {entry_key: entry_value for entry_key, entry_value in sorted(first.items()) if entry_key}
                built_of[tree_node] = built
                recv_of[tree_node] = on_what
            for function_def, own_built in built_of.items():
                whole, holder = dict(own_built), holder_of.get(function_def)
                while holder is not None:
                    for bound, shapes in built_of.get(holder, {}).items():
                        whole.setdefault(bound, shapes)
                    holder = holder_of.get(holder)
                asked = {outcome for group in recv_of.get(function_def, {}).values()
                         for outcome in group}
                made[function_def.name] = {entry_key: sorted(entry_value) for entry_key, entry_value in whole.items()
                                           if entry_key in asked}
            return {"defs": [*defs],
                    "calls": {caller: [*targets] for caller, targets in calls.items()},
                    "names": {bare_name: [*bare_calls] for bare_name, bare_calls in names.items()},
                    "imports": {imported_name: [reference["module"], reference["level"]]
                                for imported_name, reference in imports.items()},
                    "mods": {func: {callee: [[reference["qualified"], reference["level"], reference["module"]]
                                             for reference in references]
                                    for callee, references in by_callee.items()}
                             for func, by_callee in mods.items()},
                    "refrom": {imported_name: [[reference["module"], reference["level"]] for reference in references]
                               for imported_name, references in refrom.items()},
                    "aliases": {alias_name: [reference["qualified"], reference["level"], reference["module"]]
                                for alias_name, reference in aliases.items()},
                    "recv": {func: {callee: [*receivers] for callee, receivers in by_callee.items()}
                             for func, by_callee in recv.items()},
                    "made": {func: {token: [*shapes] for token, shapes in by_token.items()}
                             for func, by_token in made.items()},
                    "classes": {class_name: {"bases": [[*base] for base in class_facts["bases"]],
                                             "methods": [*class_facts["methods"]]}
                                for class_name, class_facts in classes.items()},
                    "owner": dict(owner),
                    "at": {func: dict(lines_by_callee) for func, lines_by_callee in location.items()}}

        _stats("python")
        func_info = _python_file_facts(_cached(full, "func_edges_4", _func_calls_of))
        raw_calls_by_rel[rel] = func_info
        for symbol_name in func_info["defs"]:
            defined_at.setdefault(symbol_name, rel)
            homes_py.setdefault(symbol_name, set()).add(rel)
        for class_name in func_info["classes"]:
            class_homes_py.setdefault(class_name, set()).add(rel)
    py_files = set(raw_calls_by_rel)

    _carrier_memo: dict[tuple[str, int, str], set[str]] = {}

    def _carriers(module: str, level: int, rel: str) -> set[str]:
        lookup_key = (module, level, os.path.dirname(rel))
        matched = _carrier_memo.get(lookup_key)
        if matched is None:
            matched = _carrier_memo[lookup_key] = _module_homes(module, level, rel, py_files)
        return matched

    _reexport_memo: dict[tuple[str, str, str], set[str]] = {}

    def _reexport_home(start: str, symbol_name: str, where: set[str],
                       flavour: str = "def") -> set[str]:
        lookup_key = (start, symbol_name, flavour)
        if lookup_key in _reexport_memo:
            return _reexport_memo[lookup_key]
        visited, position_at = {start}, start
        answer: set[str] = set()
        for _step in range(3):
            position_facts = raw_calls_by_rel.get(position_at)
            import_lines = position_facts["refrom"].get(symbol_name) if position_facts else None
            if not import_lines:
                break
            declares: set[str] = set()
            carries: set[str] = set()
            for import_line in import_lines:
                declares |= _module_homes(import_line["module"], import_line["level"], position_at, where)
                carries |= _carriers(import_line["module"], import_line["level"], position_at)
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

    def _is_builtin_here(rel: str, shape: str, aliases: dict[str, AliasRef]) -> bool:
        if shape == "":
            return True
        if shape.startswith("n:"):
            symbol_name = shape[2:]
            bound = aliases.get(symbol_name)
            if symbol_name in _MAKES_A_BUILTIN:
                return symbol_name not in homes_py and bound is None
            return (symbol_name in _MAKES_A_STDLIB_CONTAINER and bound is not None
                    and not _module_is_here(bound["module"], bound["level"], rel, py_files))
        if shape.startswith("a:"):
            through, _, attr = shape[2:].partition(".")
            bound = aliases.get(through)
            return (attr in _MAKES_A_STDLIB_CONTAINER | _MAKES_A_BUILTIN
                    and bound is not None
                    and not _module_is_here(bound["module"], bound["level"], rel, py_files))
        return False

    def _class_homes(rel: str, details: PythonFileFacts, binder: str, class_name: str) -> set[str] | None:
        where = class_homes_py.get(class_name) or set()
        if binder == class_name:
            imported = details["imports"].get(class_name)
            module, level = (imported["module"], imported["level"]) if imported else (None, 0)
        else:
            bound = details["aliases"].get(binder)
            module, level = (bound["qualified"], bound["level"]) if bound else (None, 0)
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

    def _self_home(rel: str, func_name: str, symbol_name: str) -> set[str] | None:
        details = raw_calls_by_rel.get(rel)
        if details is None:
            return set()
        classes = details["classes"]
        holder = details["owner"].get(func_name)
        mine = classes.get(holder) if holder and holder != "?" else None
        if mine is None:
            return set()
        if symbol_name in mine["methods"]:
            return None
        hits: set[str] = set()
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
                home_facts = raw_calls_by_rel.get(home)
                there = home_facts["classes"].get(base[-1]) if home_facts else None
                if there and symbol_name in there["methods"]:
                    hits.add(home)
        return hits

    for rel, file_facts in raw_calls_by_rel.items():
        for func_name, raw_targets in file_facts["calls"].items():
            bare_names = set(file_facts["names"].get(func_name) or ())
            modules_by_symbol = file_facts["mods"].get(func_name) or {}
            receivers_by_symbol = file_facts["recv"].get(func_name) or {}
            built_by_token = file_facts["made"].get(func_name) or {}
            line_by_symbol = file_facts["at"].get(func_name) or {}
            for symbol_name in raw_targets:
                where = homes_py.get(symbol_name) or set()
                resolution = ("ambiguous" if _count("python", symbol_name, homes_py)
                              else "sole_declarer")
                if not where:
                    continue
                if rel in where and (symbol_name in bare_names or len(where) == 1):
                    continue
                if symbol_name in bare_names:
                    from_mod = file_facts["imports"].get(symbol_name)
                    reported_refs: list[AliasRef] = [
                        {"qualified": from_mod["module"], "level": from_mod["level"],
                         "module": from_mod["module"]}] if from_mod else []
                    said_from = "import_line"
                else:
                    reported_refs = modules_by_symbol.get(symbol_name) or []
                    said_from = "receiver_import"
                if reported_refs and not any(_module_is_here(reference["module"], reference["level"], rel, py_files,
                                                             where)
                                             for reference in reported_refs):
                    continue
                affected_receivers = set(receivers_by_symbol.get(symbol_name) or ()) if symbol_name not in bare_names else set()

                def _built(token: str, rel: str = rel, built: LinesByFile = built_by_token,
                           aliases_here: dict[str, AliasRef] = file_facts["aliases"]) -> bool:
                    if token.startswith("="):
                        return _is_builtin_here(rel, token[1:], aliases_here)
                    shapes = built.get(token) or []
                    return bool(shapes) and all(
                        _is_builtin_here(rel, shape, aliases_here)
                        for shape in shapes)

                if affected_receivers and all(_built(outcome) for outcome in affected_receivers):
                    continue
                if affected_receivers and affected_receivers <= {"self", "cls"}:
                    inherited = _self_home(rel, func_name, symbol_name)
                    if inherited is None:
                        continue
                    if len(inherited) == 1:
                        where, resolution = inherited, "base_class"
                if resolution == "ambiguous":
                    module_hits: set[str] = set()
                    for reference in reported_refs:
                        module_hits |= _module_homes(reference["qualified"], reference["level"], rel, where)
                    if len(module_hits) == 1:
                        where, resolution = module_hits, said_from
                    elif not module_hits:
                        carrying: set[str] = set()
                        for reference in reported_refs:
                            carrying |= _carriers(reference["qualified"], reference["level"], rel)
                        if len(carrying) == 1:
                            re_exported = _reexport_home(next(iter(carrying)),
                                                         symbol_name, where)
                            if len(re_exported) == 1:
                                where, resolution = re_exported, "re_export"
                _edge("python", rel, func_name, symbol_name, where, resolution=resolution,
                      source_line=line_by_symbol[symbol_name])

    ts_js_ext = (".ts", ".tsx", ".js", ".jsx")
    _js_not_a_method = {"if", "for", "while", "switch", "catch", "else", "do",
                         "function", "return", "yield", "await", "typeof",
                         "new", "delete", "instanceof"}

    def _tsjs_def_names(body_text: str) -> list[tuple[str, int]]:
        matches = [(group_text(match, 1), body_text.count("\n", 0, match.start()))
                 for match in re.finditer(
                     r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+(\w+)\s*\(",
                     body_text, re.MULTILINE)]
        matches.extend((group_text(match, 1), body_text.count("\n", 0, match.start()))
                     for match in re.finditer(
                         r"^\s*(?:export\s+)?const\s+(\w+)\s*=\s*(?:async\s*)?\(",
                         body_text, re.MULTILINE))
        matches.extend((group_text(match, 1), body_text.count("\n", 0, match.start()))
                     for match in re.finditer(r"^  (\w+)\s*\([^)]*\)\s*\{", body_text, re.MULTILINE)
                     if group_text(match, 1) not in _js_not_a_method)
        return matches

    def _go_def_names(body_text: str) -> list[tuple[str, int]]:
        matches = [(group_text(match, 1), body_text.count("\n", 0, match.start()))
                 for match in re.finditer(r"^func\s+(\w+)\s*\(", body_text, re.MULTILINE)]
        matches.extend((group_text(match, 1), body_text.count("\n", 0, match.start()))
                     for match in re.finditer(r"^func\s+\([^)]*\)\s+(\w+)\s*\(", body_text, re.MULTILINE))
        return matches

    def _brace_body(lines: list[str], start: int) -> str:
        depth, started = 0, False
        collected: list[str] = []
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

    def _tsjs_imports(body_text: str) -> TextByName:
        collected: dict[str, str] = {}
        for match in re.finditer(r"^\s*import\s+([^;'\"]+?)\s+from\s+['\"]([^'\"]+)['\"]",
                              body_text, re.MULTILINE):
            for piece in findall_texts(r"\w+", group_text(match, 1)):
                collected.setdefault(piece, group_text(match, 2))
        return collected

    def _spec_homes(spec: str, rel: str, where: Iterable[str]) -> set[str]:
        if not spec.startswith("."):
            return set()
        base = os.path.dirname(rel.replace(os.sep, "/"))
        target = os.path.normpath(os.path.join(base, spec)).replace(os.sep, "/")
        hits: set[str] = set()
        for home in where:
            stem = home.replace(os.sep, "/")
            heading, dot, _ext = stem.rpartition(".")
            if dot and "/" not in _ext:
                stem = heading
            if stem in (target, f"{target}/index"):
                hits.add(home)
        return hits

    defs_by_file: dict[str, list[tuple[str, int]]] = {}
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
            first_line_of: CountByName = {}
            for match in re.finditer(r"\b(\w+)\s*\(", fn_body):
                first_line_of.setdefault(group_text(match, 1),
                                         line_idx + 1 + fn_body.count("\n", 0, match.start()))
            for callee in sorted(first_line_of):
                where = homes.get(callee) or set()
                resolution = ("ambiguous" if _count(lang, callee, homes)
                              else "sole_declarer")
                if not where or rel in where:
                    continue
                if resolution == "ambiguous":
                    spec_hits = _spec_homes(imported.get(callee) or "", rel, where)
                    if len(spec_hits) == 1:
                        where, resolution = spec_hits, "import_line"
                _edge(lang, rel, symbol_name, callee, where, resolution=resolution,
                      source_line=first_line_of[callee])

    func_calls: LinesByFile = _graph_from_xrefs(xrefs)
    func_calls = dict(sorted(func_calls.items(),
                            key=_most_calls_first)[:CALL_GRAPH_KEYS])

    extracted: Extracted = {}
    for _name, extractor in extract.EXTRACTORS:
        extracted.update(extractor(ctx))

    blame_owners: LinesByFile = {}
    collected = ""
    try:
        collected = subprocess.run(
            ["git", "-C", repo, "log", "--since=365.days", "--name-only",
             "--pretty=format:%an"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=90, check=False).stdout
    except (OSError, subprocess.SubprocessError, ValueError):
        collected = ""
    current_author: str | None = None
    counts: dict[str, CountByName] = {}
    for source_line in collected.splitlines():
        if not source_line.strip():
            continue
        if "/" not in source_line and "." not in source_line.split()[-1][-6:]:
            current_author = source_line.strip()
        elif current_author:
            counts.setdefault(source_line.strip(), {})
            counts[source_line.strip()][current_author] = counts[source_line.strip()].get(current_author, 0) + 1
    for changed_file, people in list(counts.items()):
        top_authors = sorted(people.items(), key=_highest_count_first)[:2]
        if top_authors:
            blame_owners[changed_file] = [f"{number} ({candidate})" for number, candidate in top_authors]
    blame_owners = dict(sorted(blame_owners.items(),
                               key=descending_value_length)[:40])

    doc_drift: list[str] = []
    known_names = set(defined_at) | {os.path.basename(entry_item) for entry_item in code_files}
    for rel in code_files:
        if not rel.endswith(".md"):
            continue
        body_text = _read(rel, 100000)
        doc_drift.extend(
            f"{rel} → {ref}"
            for ref in set(findall_texts(r"`([\w./-]{4,60}\.(?:py|ts|js|go|sh))`", body_text))
            if not os.path.exists(os.path.join(repo, ref)) and os.path.basename(ref) not in known_names)
    doc_drift = sorted(set(doc_drift))[:25]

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

    more_suites: CasesByRunner = {}

    def _collect(ext: str, pattern: str, label: str) -> None:
        matches: LinesByFile = {}
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            body_text = _slurp(other_path)
            headings = findall_texts(pattern, body_text)[:20]
            if headings:
                matches[rel] = sorted(set(headings))[:20]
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

    for ext, label in ((".vue", "vue"), (".svelte", "svelte")):
        comps: LinesByFile = {}
        for other_path in _walk(repo, ext):
            rel = os.path.relpath(other_path, repo)
            body_text = _slurp(other_path)
            comps[rel] = (findall_texts(r"(?:export\s+default\s*\{|<script[^>]*>)", body_text)[:1] and \
                [os.path.splitext(os.path.basename(rel))[0]]) or []
        comps = {entry_key: entry_value for entry_key, entry_value in comps.items() if entry_value}
        if comps:
            frontend["components"] += [f"{entry_value[0]} ({label})" for entry_value in comps.values()][:40]
    angular: LinesByFile = {}
    for other_path in _walk(repo, ".ts"):
        rel = os.path.relpath(other_path, repo)
        body_text = _slurp(other_path)
        decs = findall_texts(r"@(Component|Injectable|NgModule|Directive)\(", body_text)
        if decs:
            angular[rel] = sorted(set(decs))
    if angular:
        frontend["angular"] = [f"{os.path.basename(entry_key)}: {', '.join(entry_value)}"
                               for entry_key, entry_value in list(angular.items())[:20]]
    stories = [os.path.relpath(other_path, repo) for ext in (".stories.tsx", ".stories.ts", ".stories.js")
               for other_path in _walk(repo, ext)][:30]
    if stories:
        frontend["storybook"] = stories

    data_stack: DataStack = {"dbt_models": [], "airflow_dags": {}, "spark_jobs": [], "notebooks": []}
    for other_path in _walk(repo, ".sql"):
        rel = os.path.relpath(other_path, repo)
        if "/models/" in "/" + rel or "dbt" in rel.lower():
            data_stack["dbt_models"].append(rel)
    for other_path in _walk(repo, ".py"):
        rel = os.path.relpath(other_path, repo)
        body_text = _slurp(other_path)
        if "DAG(" in body_text or "@dag" in body_text:
            tasks = _first_texts(r"(?:task_id\s*=\s*[\"\']([\w.-]+)|@task\s*\n\s*def\s+(\w+))", body_text)
            data_stack["airflow_dags"][rel] = sorted(set(tasks))[:15]
        if re.search(r"SparkSession|spark\.read|pyspark", body_text):
            data_stack["spark_jobs"].append(rel)
    data_stack["notebooks"] = [os.path.relpath(other_path, repo) for other_path in _walk(repo, ".ipynb")][:25]
    data_stack = {
        "dbt_models": data_stack["dbt_models"][:25],
        "airflow_dags": dict(list(data_stack["airflow_dags"].items())[:15]),
        "spark_jobs": data_stack["spark_jobs"][:25],
        "notebooks": data_stack["notebooks"][:25],
    }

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

    for rel in code_files:
        body_text = _slurp(os.path.join(repo, rel))
        low = rel.lower()
        if low.endswith((".yaml", ".yml")) and re.search(r"AWSTemplateFormatVersion|Resources:", body_text):
            iac.setdefault(rel, []).extend(
                [("cloudformation", element) for element in findall_texts(r"^\s{2,4}(\w+):\s*$", body_text, re.MULTILINE)[:10]])
        elif "pulumi" in low or re.search(r"\bpulumi\b", body_text[:2000], re.IGNORECASE):
            iac.setdefault(rel, []).append(("pulumi", os.path.basename(rel)))
        elif low.endswith(".bicep"):
            iac.setdefault(rel, []).extend(
                [("bicep", element) for element in findall_texts(r"^resource\s+(\w+)", body_text, re.MULTILINE)[:10]])
        elif re.search(r"^\s*-\s*(?:hosts|name):", body_text, re.MULTILINE) and low.endswith((".yml", ".yaml")) \
                and re.search(r"\btasks:|\bansible", body_text, re.IGNORECASE):
            iac.setdefault(rel, []).extend(
                [("ansible", element) for element in findall_texts(r"^\s*-\s*name:\s*(.+)$", body_text, re.MULTILINE)[:10]])
        elif low.endswith(".rb") and ("/recipes/" in "/" + low or "cookbook" in low):
            iac.setdefault(rel, []).append(("chef", os.path.basename(rel)))
        elif low.endswith(".pp"):
            iac.setdefault(rel, []).append(("puppet", os.path.basename(rel)))
    iac = {entry_key: entry_value[:12] for entry_key, entry_value in list(iac.items())[:25]}

    for rel in code_files:
        base_name = os.path.basename(rel)
        body_text = _slurp(os.path.join(repo, rel))
        if base_name == "Jenkinsfile":
            ci_section[rel] = {"jobs": findall_texts(r"stage\s*\(\s*[\"\']([^\"\']+)", body_text)[:12],
                       "runs": findall_texts(r"sh\s+[\"\']([^\"\']{3,60})", body_text)[:6]}
        elif "circleci" in rel.lower() and base_name.endswith((".yml", ".yaml")):
            ci_section[rel] = {"jobs": findall_texts(r"^\s{2}([\w-]+):\s*$", body_text, re.MULTILINE)[:12],
                       "runs": findall_texts(r"command:\s*(.{3,60})", body_text)[:6]}
        elif base_name in ("azure-pipelines.yml", ".travis.yml", "bitbucket-pipelines.yml") \
                or "buildkite" in rel.lower() or "drone" in rel.lower():
            ci_section[rel] = {"jobs": findall_texts(r"^\s*-?\s*(?:job|label|name):\s*(.+)$", body_text, re.MULTILINE)[:12],
                       "runs": findall_texts(r"^\s*-?\s*(?:script|command):\s*(.+)$", body_text, re.MULTILINE)[:6]}
    ci_section = dict(list(ci_section.items())[:15])

    env_by_service: LinesByFile = {}
    for rel in (infra or {}):
        body_text = _slurp(os.path.join(repo, rel))
        if not body_text:
            continue
        current: str | None = None
        bucket: LinesByFile = {}
        for source_line in body_text.splitlines():
            section_match = re.match(r"^\s{2}([a-z][\w-]*):\s*$", source_line)
            if section_match:
                current = group_text(section_match, 1)
                continue
            if current:
                env_var_match = re.match(r"^\s{4,8}([A-Z][A-Z0-9_]{2,}):", source_line)
                if env_var_match:
                    bucket.setdefault(current, []).append(group_text(env_var_match, 1))
        for svc, names in bucket.items():
            env_by_service[f"{os.path.basename(rel)}:{svc}"] = sorted(set(names))[:20]
    env_by_service = dict(list(env_by_service.items())[:25])

    templates: LinesByFile = {}
    for symbol_name in (".github/PULL_REQUEST_TEMPLATE.md", ".github/pull_request_template.md",
                 ".gitlab/merge_request_templates", ".github/ISSUE_TEMPLATE"):
        full_path = os.path.join(repo, symbol_name)
        if os.path.isfile(full_path):
            body_text = _slurp(full_path, 4000)
            templates[symbol_name] = _first_texts(r"^#{1,3}\s+(.+)$|^-\s*\[ \]\s*(.+)$", body_text, re.MULTILINE)[:12]
        elif os.path.isdir(full_path):
            templates[symbol_name] = sorted(os.listdir(full_path))[:10]

    locked: LinesByFile = {}
    for symbol_name in ("poetry.lock", "uv.lock", "yarn.lock", "pnpm-lock.yaml",
                 "package-lock.json", "go.sum", "Cargo.lock", "composer.lock",
                 "Gemfile.lock"):
        full_path = os.path.join(repo, symbol_name)
        if not os.path.exists(full_path):
            continue
        body_text = _slurp(full_path, 300000)
        pins = _capture_pairs(r'name\s*=\s*"([\w.-]+)"\s*\nversion\s*=\s*"([\w.+-]+)"', body_text)
        pins += _capture_pairs(r'^\s{4}"?([\w@/.-]+)"?:\s*\n\s+version\s+"([\w.+-]+)"', body_text, re.MULTILINE)
        pins += _capture_pairs(r'^([\w./-]+)\s+v([\w.+-]+)', body_text, re.MULTILINE)
        locked[symbol_name] = [f"{first_item}=={block_text}" for first_item, block_text in pins[:60]] or [f"{body_text.count(chr(10))} lines"]
    locked = {entry_key: entry_value[:40] for entry_key, entry_value in locked.items()}

    k8s_runtime: dict[str, K8sRuntime] = {}
    for rel in (k8s or {}):
        body_text = _slurp(os.path.join(repo, rel))
        if not body_text:
            continue
        k8s_runtime[rel] = {
            "probes": findall_texts(r"(livenessProbe|readinessProbe|startupProbe)", body_text)[:6],
            "resources": findall_texts(r"(?:cpu|memory):\s*[\"\']?([\w.]+)", body_text)[:8],
            "replicas": findall_texts(r"replicas:\s*(\d+)", body_text)[:4],
            "images": findall_texts(r"image:\s*([\w./:-]+)", body_text)[:6],
        }
    k8s_runtime = {entry_key: entry_value for entry_key, entry_value in list(k8s_runtime.items())[:15] if any(entry_value.values())}

    assets: dict[str, int] = {}
    for _base, _dirs, files in _tree(repo):
        for function_node in files:
            ext = os.path.splitext(function_node)[1].lower()
            if ext in (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico",
                       ".woff", ".woff2", ".ttf", ".otf", ".mp4", ".webm", ".mp3",
                       ".pdf", ".onnx", ".pt", ".pkl", ".h5", ".parquet"):
                assets[ext] = assets.get(ext, 0) + 1
    assets = dict(sorted(assets.items(), key=_highest_count_first)[:15])

    topic_schemas: dict[str, TopicSchema] = {}
    schemas_in_map: list[str] | LinesByFile = schemas
    for rel, topics in (messaging or {}).items():
        body_text = _slurp(os.path.join(repo, rel))
        topic_schema_files = findall_texts(r"[\"\']([\w./-]+\.(?:avsc|json|proto))[\"\']", body_text)[:6]
        schemas_in_map = topic_schema_files
        if topic_schema_files and topics:
            topic_schemas[rel] = {"topics": topics[:6], "schemas": sorted(set(topic_schema_files))[:6]}
    topic_schemas = dict(list(topic_schemas.items())[:15])

    flag_uses: LinesByFile = {}
    known_flags = set(contract_details["flags"])
    for rel in code_files:
        body_text = _slurp(os.path.join(repo, rel))
        if not body_text:
            continue
        flag_hits = findall_texts(r"(?:is_enabled|isEnabled|feature_?flag|variation|getFlag|flags?\.)"
                               r"\W{0,4}[\"\']([\w._-]{3,50})[\"\']", body_text)[:10]
        flag_hits += [flag_name for flag_name in known_flags if flag_name in body_text][:5]
        if flag_hits:
            flag_uses[rel] = sorted(set(flag_hits))[:10]
    flag_uses = dict(list(flag_uses.items())[:20])

    code_lines: CountByName = {}
    comments: CountByName = {}
    for base, _dirs, files in _tree(repo):
        for function_node in files:
            lang = LANG.get(os.path.splitext(function_node)[1]) or ext_langs.get(os.path.splitext(function_node)[1])
            if not lang:
                continue
            body_text = _slurp(os.path.join(base, function_node), 300000)
            lines_ = body_text.splitlines()
            code_lines[lang] = code_lines.get(lang, 0) + len(lines_)
            comments[lang] = comments.get(lang, 0) + sum(
                1 for text_line in lines_ if text_line.strip().startswith(("#", "//", "/*", "*", "--")))
    code_lines = dict(sorted(code_lines.items(), key=_highest_count_first)[:15])

    referenced: set[str] = set()
    for rel in code_files:
        body_text = _slurp(os.path.join(repo, rel))
        for symbol_name in findall_texts(r"(?:from|import|require\(|include)\s*[\"\']?([\w./-]+)", body_text):
            referenced.add(os.path.basename(symbol_name).split(".")[0])
    dead_files: list[str] = []
    for rel in code_files:
        if not rel.endswith((".py", ".ts", ".js", ".go")):
            continue
        stem = os.path.splitext(os.path.basename(rel))[0]
        if stem in ("__init__", "main", "index", "conftest", "setup"):
            continue
        if stem not in referenced and "test" not in rel.lower():
            dead_files.append(rel)
    dead_files = sorted(dead_files)[:40]

    cycles: list[str] = []
    for importing_top, imported_tops in import_graph.items():
        for imported_top in imported_tops:
            if importing_top in (import_graph.get(imported_top) or []) and f"{imported_top} ↔ {importing_top}" not in cycles:
                cycles.append(f"{importing_top} ↔ {imported_top}")
    cycles = cycles[:20]

    quality_tools: LinesByFile = {}
    hooks_in_map: list[str] | dict[str, HookInfo] = hooks
    for symbol_name in ("ruff.toml", ".ruff.toml", "setup.cfg", ".flake8", ".eslintrc",
                 ".eslintrc.json", ".eslintrc.js", "eslint.config.js", ".prettierrc",
                 ".editorconfig", ".pre-commit-config.yaml", "mypy.ini", ".golangci.yml",
                 "rubocop.yml", ".rubocop.yml", "pyproject.toml"):
        full_path = os.path.join(repo, symbol_name)
        if not os.path.exists(full_path):
            continue
        body_text = _slurp(full_path, 20000)
        rules = findall_texts(r"^\s*(?:select|extend-select|rules?|plugins?|repos?|"
                           r"enable|linters)\s*[:=]\s*(.{0,120})", body_text, re.MULTILINE)[:6]
        config_hook_ids = findall_texts(r"^\s*-\s*id:\s*([\w.-]+)", body_text, re.MULTILINE)[:12]
        hooks_in_map = config_hook_ids
        if rules or config_hook_ids:
            quality_tools[symbol_name] = [element.strip() for element in (rules + config_hook_ids)][:12]
    if os.path.isdir(os.path.join(repo, ".husky")):
        quality_tools[".husky"] = sorted(os.listdir(os.path.join(repo, ".husky")))[:8]

    try:
        tag_listing = subprocess.run(["git", "-C", repo, "for-each-ref", "--sort=-creatordate",
                              "--format=%(refname:short) %(creatordate:short)",
                              "refs/tags", "--count=25"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=30, check=False).stdout
    except (OSError, subprocess.SubprocessError, ValueError):
        tag_listing = ""
    releases = [text_line.strip() for text_line in tag_listing.splitlines() if text_line.strip()][:25]
    changelog_entries: list[StringPair] = []
    for symbol_name in ("CHANGELOG.md", "CHANGES.md", "HISTORY.md"):
        full_path = os.path.join(repo, symbol_name)
        if os.path.exists(full_path):
            changelog_entries = [*_capture_pairs(r"^#{1,3}\s*\[?v?([\d.]+)\]?\s*(?:-|—|\()?\s*([\d-]{0,10})",
                                                 _slurp(full_path, 60000), re.MULTILINE)[:20]]
            break

    docs_site: LinesByFile = {}
    for symbol_name in ("mkdocs.yml", "docusaurus.config.js", "docusaurus.config.ts",
                 "sphinx/conf.py", "docs/conf.py", "book.toml"):
        full_path = os.path.join(repo, symbol_name)
        if os.path.exists(full_path):
            body_text = _slurp(full_path, 20000)
            docs_site[symbol_name] = _first_texts(r"^\s*-\s*([\w /.-]+):\s*[\w/.-]+\.md|title:\s*(.+)",
                                                     body_text, re.MULTILINE)[:15]

    ci_env: set[str] = set()
    example_env: set[str] = set()
    for path in (ci_section or {}):
        body_text = _slurp(os.path.join(repo, path))
        ci_env.update(findall_texts(r"^\s*([A-Z][A-Z0-9_]{2,}):\s", body_text, re.MULTILINE))
        ci_env.update(findall_texts(r"secrets\.([A-Z][A-Z0-9_]{2,})", body_text))
    for symbol_name in (".env.example", ".env.sample", ".env.template", "tests/.envrc", ".envrc"):
        full_path = os.path.join(repo, symbol_name)
        if os.path.exists(full_path):
            example_env.update(findall_texts(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]{2,})=",
                                          _slurp(full_path), re.MULTILINE))
    env_parity: EnvParity = {"in_ci_only": sorted(ci_env - example_env)[:30],
                  "in_example_only": sorted(example_env - ci_env)[:30]}

    test_files = [reply for reply in code_files
                  if "test" in reply.lower() or "spec" in reply.lower() or reply.endswith(".feature")]
    ratio: TestRatio = {"code_files": len(code_files), "test_files": len(test_files),
             "share": f"{len(test_files) * 100 // max(len(code_files), 1)}%"}

    binaries_routes: LinesByFile = {}
    for rel in code_files:
        if os.path.basename(rel) not in ("main.go", "main.py", "app.py", "index.ts"):
            continue
        pkg_dir = os.path.dirname(rel)
        mine = [outcome for outcome in (routes_served or []) if pkg_dir and pkg_dir.split(os.sep)[-1] in outcome]
        binaries_routes[rel] = mine[:12] or ["(routes not attributable by directory)"]
    binaries_routes = dict(list(binaries_routes.items())[:10])

    tags: dict[str, int] = {}
    for feature_entry in features.values():
        for token_text in feature_entry["tags"]:
            tags[token_text] = tags.get(token_text, 0) + 1

    stated = _manifest(repo)

    spans = spans_index()
    ranked = rank.rank_rows({"spans": spans, "repo": repo,
                        "lines": LINES if state.REDACT_LINES else
                        {path: redact_text_lines(map_rows)
                         for path, map_rows in LINES.items()}})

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
        state.HASHES_GONE[:] = sorted(
            os.path.relpath(full, repo).replace(os.sep, "/")
            for full in hashes_before_map
            if full.startswith(repo + os.sep) and not os.path.exists(full))

    xrefs += declares_rows(spans)
    for (package, other, path), import_line_number in sorted(import_sites.items()):
        if other not in (import_graph.get(package) or ()):
            continue
        xrefs.append({"subject": _full(path), "edge": "imports",
                      "object": other, "file": _full(other),
                      "candidates": [_full(other)], "line": import_line_number,
                      "resolution": "import_statement"})
    xrefs = sort_xrefs(xrefs)

    layer_lines: TextByName = {
        "features": _layer_line(sorted(features), "Gherkin features"),
        "steps": _layer_line(sorted(steps), "step definitions the features bind to"),
        "page_objects": _layer_line(page_objects, "classes that own selectors and page actions"),
        "driver": _layer_line(drivers, "browser/session driver: waits, screenshots"),
        "environment": _layer_line(envs, "hooks and per-scenario setup"),
    }
    stated_layers = stated.get("layers")
    if isinstance(stated_layers, dict):
        layer_lines |= {layer_name: layer_text for layer_name, layer_text in stated_layers.items()
                        if isinstance(layer_text, str)}

    layers: MapDocument = {
        "schema": "where-are-we/1",
        "repo": repo,
        "content_root": _root_of(pairs),
        "stated": stated,
        "layers": layer_lines,
        "public_api": api,
        "definitions": dict(sorted(DEFINITIONS.items())),
        "spans": spans,
        "rank": ranked,
        "indexed": dict(sorted(INDEXED.items())),
        "files": sorted(LINES),
        "feature_links": feature_links,
        "data_files": data_files,
        "testids": testids,
        "helpers": helpers,
        "reporting": reporting,
        "hooks": hooks_in_map,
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
        "schemas": schemas_in_map,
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
        "loc": code_lines,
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
        "tags": dict(sorted(tags.items(), key=_highest_count_first)[:60]),
        "environment": {entry_key: sorted(entry_value) for entry_key, entry_value in sorted(env_names.items())},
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

    if not no_cache and out_dir is not None and state.PARSE_CACHE_WRITES:
        _save_parse_cache(out_dir)
    state.PARSE_CACHE_READS = True
    state.PARSE_CACHE_WRITES = True
    state.REDACT_LINES = True
    state.LINES_REDACTED = redact_lines
    if state.DEBUG_PARSES:
        print(f"parsed {len(state.PARSED_FILES)} files", file=sys.stderr)
        print(f"hashed {state.HASH_COUNT - hashes_before} files", file=sys.stderr)
    return layers
