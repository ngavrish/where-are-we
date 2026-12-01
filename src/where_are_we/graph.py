"""What reaches what: the answers the map's own graph already holds.

Three questions over one walk. `affected` starts at the names a change
declares and climbs to the step functions above them, which is the test
selection. `reaches` starts at one name and climbs the same way, which is the
same question asked about a function rather than about a commit. `unreached`
runs that walk once in the other direction, down from every step function,
and names the product it never arrives at.

`xrefs` records every edge with the rule that placed it, `spans` every
declaration with its range, `steps` the phrases each step module binds and
`features` the scenarios of each feature file. Nothing here extracts anything
or opens a source file: it walks those tables upward, from the callee a
changed file declares to the callers that reach it, and stops at the step
functions, which is where a scenario begins.

Pure functions over one loaded map, so the command line, the MCP server and
`ask.more()` all answer from the same walk. The cutting to a budget, the tails
and the `more:aff:` handles are `ask.py`'s, which is where every other answer
in this project is cut.
"""

import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable

from where_are_we import source
from where_are_we._mapper import rank as _rank_graph

MAP_NAME = "framework_map.json"

# How many call hops upward one answer follows by default, and the most it
# will follow. Six because a step function is one hop from a page object
# method and three or four from a helper under it, so six covers the shape a
# suite actually has; past that the walk is reaching product code that no
# longer says anything about which test to run.
DEFAULT_DEPTH = 6
MAX_DEPTH = 12

# A Gherkin step line, and the keyword in front of the phrase. The same
# expression `_mapper/build.py` binds a feature to a step module with, because
# a scenario reached here and a scenario linked there have to be the same
# scenario.
_STEP_LINE = re.compile(r"\s*(?:Given|When|Then|And|But)\s+(.+)$")
_QUOTED = re.compile(r'"[^"]*"')
_PLACEHOLDER = re.compile(r"\{[^}]*\}")
# How much of a step phrase has to appear in a scenario's line. The map's own
# rule, from the same place: a phrase is normalised, cut to this, and looked
# for inside the line.
PHRASE_HEAD = 40

# The route rows the map writes end in the basename of the file serving them:
# `GET /invoice  (api.py)`. There is no handler name in that row, so a route
# is named here when the file it is served from is reached, which is what the
# block's head says out loud.
_ROUTE_FILE = re.compile(r"\(([^()]+)\)\s*$")

# A scenario outline's placeholder, in the name the map recorded. `re.escape`
# leaves the angle brackets alone, so this finds them after escaping.
_OUTLINE_SLOT = re.compile(r"<[^>]*>")

# What `_mapper/walk.py` writes in place of a value that looked like a
# secret. A line carrying it is not the line on disk, so `range` marks it
# rather than offering it as something an `Edit` can match on.
REDACTED = "[redacted]"

# How many `--name` arguments a behave selection prints one per scenario
# before it alternates each feature file's names into one argument instead.
# A command line has a length: 200 names of a suite's own scale is a few
# kilobytes, which every shell carries, and a selection ten times that is
# better sent as eight regular expressions than as two thousand arguments.
NAME_ARGS = 200


FILES_NAMED = 3


def load(map_dir: str) -> dict:
    """`framework_map.json` under `map_dir`, or `{}` when there is none.

    Every caller here is answering a question rather than building anything,
    so a missing or unreadable map is an empty map: the answer then says the
    graph holds nothing about these files, which is true, instead of raising
    at a reader who asked a fair question of a directory with no map in it.
    """
    try:
        with open(os.path.join(map_dir, MAP_NAME), encoding="utf-8") as handle:
            return json.load(handle) or {}
    except (OSError, ValueError):
        return {}


def changed_files(repo: str, ref: str = "HEAD") -> tuple:
    """`(files, problem)`: what `git diff --name-only <ref>` names in `repo`.

    The paths git prints are relative to the repository root, which is what
    every other file argument in this tool is relative to, so the list goes
    straight into `affected()`. `repo` is the repository the map was built
    from (the map's own `repo` key) rather than whatever directory the caller
    happens to be in: the answer is about the tree the graph describes.

    `problem` is a sentence when there is one and empty otherwise, so the
    caller prints it rather than a traceback: no git on the machine, no
    repository at that path, or a ref this checkout does not have.
    """
    if not repo:
        return [], "the map does not say which repository it was built from"
    if ref.startswith("-"):
        return [], f"{ref!r} is not a ref; it reads as an option to git"
    try:
        done = subprocess.run(["git", "-C", repo, "diff", "--name-only", ref, "--"],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return [], f"git diff --name-only {ref} in {repo} did not run: {exc}"
    if done.returncode != 0:
        detail = (done.stderr or "").strip().splitlines()
        return [], (f"git diff --name-only {ref} in {repo} failed: "
                    + (detail[0] if detail else f"exit {done.returncode}"))
    return [text_line.strip() for text_line in done.stdout.splitlines() if text_line.strip()], ""


def _subject_file(map_row: dict) -> str:
    """The file one `xrefs` row is about.

    A `calls` row's subject is `<file>:<func>` and every other row's subject
    is the file itself, which is the same split `ask.py` makes when it reads
    a resolution off this table.
    """
    subject = str(map_row.get("subject") or "")
    if map_row.get("edge") == "calls":
        return subject.rpartition(":")[0]
    return subject


def _normalise(phrase: str) -> str:
    """One step phrase as the map compares it: placeholders dropped, lowered."""
    return _PLACEHOLDER.sub("", phrase or "").strip().lower()


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _climb(map_doc: dict, seeds, depth=None, *, upward: bool = True,
           goal=None) -> dict:
    """The one walk over the map's `calls` rows, in whichever direction.

    `seeds` are `(file, name)` nodes at hop 0, and each hop takes the `calls`
    rows that touch a node of the frontier. Upward the row's object is the
    node's name and the row's settled file is the node's file, so the reached
    node is the caller; downward the row's subject is the node itself, so the
    reached node is the callee. A row that settled on no file counts either
    way when the node is among its candidates, which is the ambiguous edge
    naming every file that declares the callee: an answer that skipped it
    would say a scenario reaches nothing where the truth is that the graph
    does not know which of two files it reaches.

    Nodes are `(file, name)` pairs and the visited set carries across hops, so
    a cycle is walked once; the frontier is sorted at every hop, so the hop a
    node is first found at, and the edge that found it, are the same on every
    run. Downward, one node's rows are sorted by callee, call-site line and
    resolution before they are followed, which `path` needs to print the same
    chain every time and which the mapper's emission order happens to give
    already: measured over this repository's own graph and the golden suite,
    no calling node's rows are out of that order. Sorting them here rather
    than relying on that habit costs nothing and pins the determinism.
    `depth` of None walks until nothing new is found, which is what a question
    about the whole graph ("does anything at all reach this") needs and what a
    question about a change ("which tests, six hops out") does not.

    `goal`, when given, stops the walk at the end of the hop that first
    reaches one of those nodes. A node is recorded at the first hop it is
    found at, so the chain read back from a goal is the shortest one either
    way; what the early stop changes is how much of the graph was walked,
    which is the number `path` reports as its reach.

    Returns `{node: (hop, row, parent)}`. `parent` is the node this one was
    found from, so a chain of hops can be read back off it without the walk
    keeping paths.
    """
    index: dict = {}
    for map_row in map_doc.get("xrefs") or ():
        if map_row.get("edge") != "calls":
            continue
        object_section = map_row.get("object") if upward else str(map_row.get("subject") or "")
        index.setdefault(object_section, []).append(map_row)

    visited: dict = {}
    for tree_node in seeds:
        visited.setdefault(tree_node, (0, None, None))
    frontier = sorted(visited)
    hop = 0
    while frontier and (depth is None or hop < depth):
        hop += 1
        matches = []
        for tree_node in frontier:
            for reached, map_row in _next_nodes(index, tree_node, upward=upward):
                if reached in visited:
                    continue
                visited[reached] = (hop, map_row, tree_node)
                matches.append(reached)
        frontier = sorted(matches)
        if goal and any(tree_node in goal for tree_node in frontier):
            break
    return visited


def _next_nodes(index: dict, tree_node: tuple, *, upward: bool):
    """The nodes one hop from `node`, with the row that gets there."""
    holder, symbol_name = tree_node
    if upward:
        for map_row in index.get(symbol_name, ()):
            settled = map_row.get("file")
            if settled != holder and not (
                    settled is None and holder in (map_row.get("candidates") or ())):
                continue
            caller_file, _, caller_name = str(
                map_row.get("subject") or "").rpartition(":")
            yield (caller_file, caller_name), map_row
        return
    line_section = sorted(index.get(f"{holder}:{symbol_name}", ()),
                  key=lambda outcome: (str(outcome.get("object") or ""), outcome.get("line") or 0,
                                 str(outcome.get("resolution"))))
    for map_row in line_section:
        settled = map_row.get("file")
        for target in ([settled] if settled
                       else sorted(str(candidate) for candidate in (map_row.get("candidates") or ()))):
            yield (target, str(map_row.get("object") or "")), map_row


def affected(map_doc: dict, files, depth: int = DEFAULT_DEPTH) -> dict:
    """What a change to `files` reaches, walked upward over the `calls` rows.

    `files` are repo-relative paths or directory prefixes, matched by the
    same rule `--files` uses: a prefix stops at a path separator, so `pages/`
    is that directory and `page` is nothing.

    The walk starts at every name the changed files declare (their `declares`
    rows) at hop 0, and each hop takes the `calls` rows whose object is one of
    those names and whose settled file is the file declaring it. A row that
    settled on no file counts when the declaring file is one of its
    candidates, which is the ambiguous edge naming every file that declares
    the callee. Nodes are `(file, name)` pairs and a visited set carries
    across hops, so a cycle is walked once; the frontier is sorted at every
    hop, so the hop a node is first found at, and the edge that found it, are
    the same on every run.

    Returns the blocks the answer prints, each already sorted:
    `scenarios` (feature file, name, line, the step that reaches the change
    and how many hops it is), `features`, `routes`, `pages`, `steps`,
    `unreachable` (a named file with no `xrefs` row at all, so this answer
    says nothing about it), `pytest` node ids, and the counts the first line
    of the answer states.
    """
    wanted = [file_path for file_path in files if file_path]
    depth = max(1, min(int(depth), MAX_DEPTH))
    root = map_doc.get("repo") or ""

    subjects, seeds = [], []
    for map_row in map_doc.get("xrefs") or ():
        subject_file = _subject_file(map_row)
        subjects.append(subject_file)
        if map_row.get("edge") == "declares" and _rank_graph.matches(
                subject_file, root, wanted):
            seeds.append((subject_file, map_row.get("object")))

    visited = _climb(map_doc, seeds, depth)
    return _blocks_from(map_doc, root, wanted, depth, visited, subjects=set(subjects))


def _declaration_sites(map_doc: dict) -> tuple:
    """`(step_at, func_at)`, both read off `spans` in one pass.

    Where each declaration of each kind sits. A behave step is two
    declarations on one line: the function, and the phrase its decorator
    binds. So a node is a step function when `spans` has it as a function and
    has a phrase starting on the same line of the same file, which is the
    join that identifies one without reading the source or guessing from a
    module's name.

    `step_at` is `{(file, line): phrase}` and `func_at` is
    `{(file, name): line}`. `affected` uses both to say which reached node is
    a step, and `dead` uses `step_at` to leave a step function out of a list
    of things nothing calls: nothing calls a step function, because behave
    does, off a phrase in a feature file.
    """
    step_at, func_at = {}, {}
    for symbol_name, sites in (map_doc.get("spans") or {}).items():
        for site in sites or ():
            where = (site.get("file"), site.get("start"))
            if site.get("kind") == "step":
                step_at.setdefault(where, symbol_name)
            elif site.get("kind") == "function":
                func_at.setdefault((site.get("file"), symbol_name), site.get("start"))
    return step_at, func_at


def _routes_reached(map_doc: dict, reached_files: set) -> list:
    """The `routes_served` rows served from a file the walk reached.

    That key ends in the basename of the file serving each route and holds no
    handler name, so a route is named when the file it is served from is
    reached and the block's head says so out loud. Two files of one basename
    would both match; nothing in the map distinguishes them at this key.
    """
    bases = {os.path.basename(file_path) for file_path in reached_files}
    collected = []
    for route in map_doc.get("routes_served") or ():
        matched = _ROUTE_FILE.search(str(route))
        if matched and matched.group(1) in bases:
            collected.append(str(route))
    return collected


def _steps_reached(map_doc: dict, root: str, visited: dict) -> tuple:
    """`(steps, by_phrase)`: the step functions among the walked nodes.

    `steps` is `(phrase, module, function, hops)` per step function reached,
    counted by the site rather than by the name. One `def` can be declared
    under two names here: a step module's own extractor writes `step_pay_1`
    and `def step_pay_1` for the same line, and counting both would report
    twice as many step functions as the suite has. The name kept is the one
    that reads as an identifier, which is the shorter of the two and the one
    without a space in it.

    `by_phrase` is those steps by the key a feature line is matched against,
    nearest first: where two step functions bind phrases that normalise to
    the same forty characters, the scenario is reported through the one
    closer to what was asked about. Ties by phrase, then by module and
    function, so the choice does not depend on the order the walk found them.
    """
    step_at, func_at = _declaration_sites(map_doc)
    by_site: dict = {}
    for (holder, symbol_name), matches in visited.items():
        hop = matches[0]
        start = func_at.get((holder, symbol_name))
        if step_at.get((holder, start)) is None:
            continue
        by_site.setdefault((holder, start), []).append(
            ((1 if " " in symbol_name else 0, len(symbol_name), symbol_name), hop))
    steps = []
    for (holder, start), matches in by_site.items():
        steps.append((step_at[(holder, start)],
                      _rank_graph.relative(holder, root),
                      min(matches)[0][2], min(hop for _rank, hop in matches)))
    steps.sort()

    by_phrase: dict = {}
    for phrase, holder, symbol_name, hop in sorted(steps, key=lambda string_item: (string_item[3], *string_item[:3])):
        lookup_key = _normalise(phrase)[:PHRASE_HEAD]
        if lookup_key:
            by_phrase.setdefault(lookup_key, (phrase, holder, symbol_name, hop))
    return steps, by_phrase


def _blocks_from(map_doc: dict, root: str, wanted: list, depth: int, visited: dict,
                 *, subjects: set) -> dict:
    """The reached nodes turned into the lists the answer prints.

    Split out of `affected()` because the walk is one idea and reading the
    other tables through its result is another: `spans` says which of the
    reached functions is a step, `steps` and `features` say which scenarios
    those steps are in, and `routes_served`, `page_objects` and
    `pytest_tests` each name a file the walk may have reached.
    """
    steps, by_phrase = _steps_reached(map_doc, root, visited)
    reached_files = {holder for holder, _name in visited}

    scenarios, unbound = _scenarios(map_doc, root, wanted, by_phrase)
    features = sorted({map_row[0] for map_row in scenarios})

    routes = _routes_reached(map_doc, reached_files)

    relative = {_rank_graph.relative(file_path, root) for file_path in reached_files}
    pages = sorted(path_item for path_item in (map_doc.get("page_objects") or ()) if path_item in relative)

    cases = []
    for rel, names in sorted((map_doc.get("pytest_tests") or {}).items()):
        for holder, symbol_name in visited:
            if _rank_graph.relative(holder, root) == rel and symbol_name in (names or ()):
                cases.append(f"{rel}::{symbol_name}")
    cases.sort()

    unreachable = sorted(
        file_entry for file_entry in wanted
        if not any(_rank_graph.matches(string_item, root, [file_entry]) for string_item in subjects))

    # A named file the map declares and no `calls` row lands on. It is not
    # `unreachable`, which is a file with no `xrefs` row at all, and the
    # difference matters: this one is in the map, so the answer looks
    # complete. It is one of two things and this walk cannot tell them apart.
    # Either nothing calls it, and a zero here is the truth; or a caller
    # reaches it by a route no rule places, which is what
    # `importlib.import_module` plus `getattr` looks like, and then the zero
    # is a fact about the resolver. Measured on a fixture built for exactly
    # that: a step function reaching `app/fees.py` that way gave `0 of 3
    # scenarios`, no `## Unreachable from the graph` block, and an empty
    # selection file, so the README pipeline printed "nothing to run" for a
    # change a scenario genuinely exercises.
    called = set()
    for map_row in map_doc.get("xrefs") or ():
        if map_row.get("edge") != "calls":
            continue
        for path in [map_row.get("file"), *list(map_row.get("candidates") or ())]:
            if path:
                called.add(str(path))
    uncalled = sorted(
        file_path for file_path in wanted
        if file_path not in unreachable
        and not any(_rank_graph.matches(candidate, root, [file_path]) for candidate in called))

    total = sum(len(path_entry.get("scenarios") or ())
                for path_entry in (map_doc.get("features") or {}).values())
    return {"files": list(wanted), "depth": depth, "scenarios": scenarios,
            "features": features, "routes": routes, "pages": pages,
            "steps": steps, "pytest": cases, "unreachable": unreachable,
            "uncalled": uncalled, "rate": _rate(map_doc),
            "total_scenarios": total, "unbound": unbound,
            "no_edges": edge_count(map_doc) == 0}


def _scenarios(map_doc: dict, root: str, wanted: list, by_phrase: dict) -> tuple:
    """`(rows, unbound)`: the scenarios this change reaches, and why each one.

    A row is `(feature file, name, line, why)`, and there are two kinds of
    why. A scenario's steps are its own lines, which the map already holds in
    `lines`, read from the scenario's line to the line before the next
    scenario in that file; a line is a step of this scenario when a reached
    phrase, normalised and cut to `PHRASE_HEAD`, appears in it, which is the
    rule `feature_links` is built with, so a scenario named here is a scenario
    the map already binds to that step module.

    The other kind is the feature file itself being one of the changed files.
    A feature file is a test rather than something a test calls, so every
    scenario in it is affected at no hops at all, and a commit that edits or
    adds a scenario is the commonest change a suite gets. Without this the
    answer to such a commit was no block at all, which reads as an all clear.

    `unbound` counts the scenarios no step phrase in this map binds to at all,
    reached or not. Without it a zero in the first line reads as "this change
    is safe", when what it can also mean is that the suite's phrases and its
    features do not meet.
    """
    known = []
    for phrases in (map_doc.get("steps") or {}).values():
        for phrase in phrases or ():
            lookup_key = _normalise(phrase)[:PHRASE_HEAD]
            if lookup_key:
                known.append(lookup_key)
    map_rows, unbound = [], 0
    for rel, map_entry in sorted((map_doc.get("features") or {}).items()):
        body_text = source.body_lines(map_doc, os.path.join(root, rel))
        itself = _rank_graph.matches(os.path.join(root, rel), root, wanted)
        marks = sorted((string_item.get("line") or 0, string_item.get("name") or "")
                       for string_item in (map_entry.get("scenarios") or ()))
        for index, (text_line, symbol_name) in enumerate(marks):
            end = marks[index + 1][0] - 1 if index + 1 < len(marks) else len(body_text)
            hits = []
            for offset, content in enumerate(body_text[text_line:end], text_line + 1):
                step = _STEP_LINE.match(content)
                if not step:
                    continue
                low = _QUOTED.sub("", step.group(1)).strip().lower()
                for lookup_key, (phrase, holder, func, hop) in by_phrase.items():
                    if lookup_key in low:
                        hits.append((hop, offset, phrase, holder, func))
                        break
            if not _binds(known, body_text, text_line, end):
                unbound += 1
            if itself:
                # The file the change is in. That beats any path through a
                # step, because the scenario is going to run whatever its
                # steps call.
                map_rows.append((rel, symbol_name, text_line, "the feature file itself changed"))
            elif hits:
                hop, _offset, phrase, holder, func = min(hits)
                map_rows.append((rel, symbol_name, text_line, _via(phrase, holder, func, hop)))
    # By where each scenario is written rather than by what it is called, so
    # a feature file reads here in the order it reads on disk.
    map_rows.sort(key=lambda map_row: (map_row[0], map_row[2], map_row[1]))
    return map_rows, unbound


def _via(phrase: str, holder: str, func: str, hop: int) -> str:
    """Why one scenario is named: the step it goes through, and how far.

    One function rather than one f-string in two files, because `reaches`
    hangs its hop chain off this exact string: the chain is printed under the
    first scenario of each feature file, and it finds that scenario by the
    reason written beside it.
    """
    return f"via `{phrase}` in `{holder}:{func}`, {_plural(hop, 'hop')}"


def _binds(known: list, body_text: list, text_line: int, end: int) -> bool:
    """Whether any step phrase in this map matches any line of one scenario.

    Every phrase, not only the reached ones: a scenario whose steps no module
    binds cannot be reached by any change, and saying so is the difference
    between "your change touches nothing this scenario does" and "this map
    cannot tell you either way".
    """
    for content in body_text[text_line:end]:
        step = _STEP_LINE.match(content)
        if not step:
            continue
        low = _QUOTED.sub("", step.group(1)).strip().lower()
        if any(lookup_key in low for lookup_key in known):
            return True
    return False


def edge_count(map_doc: dict) -> int:
    """How many cross-file `calls` edges the walk wrote, over every language.

    `resolution()` counts callee names some indexed file declares, and a name
    the caller's own file declares is resolved without ever becoming an edge,
    so a map can report 100 percent resolution and hold no edge at all. A
    JavaScript suite does exactly that: the call sits in the arrow passed to
    `it(...)`, which is not a declared function, so the extractor never scans
    it and `call_graph_stats` comes back `{'ts_js': {'sites': 3, 'resolved':
    3, 'edges': 0}}`. Every upward walk then stops where it starts, and a
    list of names under a head that does not say so reads as a coverage
    report when it is a fact about the walk.
    """
    stats = map_doc.get("call_graph_stats") or {}
    return sum(int((map_row or {}).get("edges") or 0) for map_row in stats.values())


# The one sentence `affected`, `reaches` and `unreached` add when the graph
# all three walk holds nothing. One string, because the three answers are
# wrong in the same way on such a map and a reader who learns the phrase in
# one place should meet the same words in the other two. In the first line
# and not only in a block, for the reason the `unreachable` sentence is:
# a block is what a small budget gives up first.
NO_EDGES = (" There are no call graph edges in this map, so every walk here "
            "stops where it starts: what is missing is the graph, not the "
            "tests.")


def summary(outcome: dict, limit: int) -> str:
    """The first line of every answer: what was counted, and under what rules.

    Every character of it is a character no block gets, so it says the counts,
    the depth the walk ran to and the ceiling it was cut against, and then the
    one caveat a count of zero needs: how many scenarios hold no step this map
    can bind to a step function at all.

    A `limit` of zero is the `--affected-format` answer, which has no ceiling
    at all: a runner's selection is a machine artefact rather than prose, and
    a selection cut in half is a test run that misses tests. The line says
    "printed whole" there rather than a number nothing was measured against.
    """
    files = outcome["files"]
    named = ", ".join(files) if len(files) <= FILES_NAMED else _plural(len(files), "file")
    heading = (f"Affected by a change to {named}: {len(outcome['scenarios'])} of "
            f"{outcome['total_scenarios']} scenarios, "
            f"{_plural(len(outcome['features']), 'feature file')}, "
            f"{_plural(len(outcome['routes']), 'route')}, "
            f"{_plural(len(outcome['pages']), 'page object')}, "
            f"{_plural(len(outcome['steps']), 'step function')}. Depth "
            f"{outcome['depth']}, "
            + (f"{limit} characters." if limit else "printed whole."))
    if outcome["unbound"]:
        heading += (f" {outcome['unbound']} of {outcome['total_scenarios']} "
                 "scenarios hold no step this map binds to a step function.")
    left = len(outcome["unreachable"])
    if left:
        # In the first line and not only in the block, because the block is
        # the one this answer gives up first at a small budget, and a
        # selection that drops the sentence saying it is partial is the one
        # way this tool can be actively wrong.
        heading += (f" No xrefs row names {left} of the files given, so this "
                 f"answer says nothing about {'it' if left == 1 else 'them'}.")
    kept = len(outcome["uncalled"])
    if kept:
        # Beside the `unreachable` sentence and for the same reason: this is
        # the other way an answer can be partial, and it is the quieter one,
        # because the file is in the map and the answer looks complete. The
        # rate is here rather than on every answer: it is what says whether a
        # zero is about the tests or about the resolver, and this is the one
        # branch where a reader cannot tell.
        heading += (f" No calls row lands on {kept} of the files given, so this "
                 "map does not know what calls "
                 f"{'it' if kept == 1 else 'them'}: either nothing does, or a "
                 "caller the resolver could not place. " + outcome["rate"])
    if outcome["no_edges"]:
        heading += NO_EDGES
    return heading


# The blocks one answer prints, in order: the name a `more:aff:` handle
# carries, the head, and the percentage of the budget the block is guaranteed
# as a floor. `ask.py` hands on what a block does not want, in this order, so
# a block is never cut while room the answer was allowed goes unspent.
#
# `unreachable` is last and holds a quarter of the floor because it is the
# block that says the answer is partial. A file the graph has no row for is
# not "not affected", and a selection that quietly drops it is the one way
# this tool can be actively wrong.
BLOCKS = (
    ("scenarios", "## Scenarios", 40),
    ("features", "## Feature files", 10),
    ("routes", "## Routes (named by the file each one is served from)", 10),
    ("pages", "## Page objects", 15),
    ("unreachable", "## Unreachable from the graph (no xrefs row names them)",
     25),
)
NAMES = tuple(symbol_name for symbol_name, _head, _pct in BLOCKS)
HEADS = {symbol_name: heading for symbol_name, heading, _pct in BLOCKS}

# The two forms `--affected-format` prints instead of the blocks. Each is one
# block of its own, so it is cut and handed back by the same rules.
FORMATS = ("behave", "pytest")


def selectors(outcome: dict, fmt: str) -> list:
    """The runner's own arguments and nothing else, for the file form.

    Empty where the change reaches nothing, which is where this differs from
    `block_lines`: the block a person reads says "nothing to run" in words,
    and a file a pipeline runs `xargs behave <` on says it by being empty. A
    sentence in that file is an argument to behave, and behave fails on it.
    """
    if fmt == "behave":
        return _behave_lines(outcome) if outcome["scenarios"] else []
    if fmt == "pytest":
        return list(outcome["pytest"])
    return []


def _scenario_lines(outcome: dict) -> list:
    return [f"- `{rel}:{text_line}` {symbol_name}, {why}"
            for rel, symbol_name, text_line, why in outcome["scenarios"]]


def _route_lines(outcome: dict) -> list:
    return [f"- {route}" for route in outcome["routes"]]


def _pytest_block_lines(outcome: dict) -> list:
    return outcome["pytest"] or [
        "no pytest case in this map is reached by a change to these files"]


_CODE_SPAN_BLOCKS = ("features", "pages", "unreachable")


def block_lines(outcome: dict, block: str) -> list:
    """One block's rows, whole, before anything is cut to a budget.

    Empty for a block with nothing in it: the first line already printed the
    count, and five heads with nothing under them are five rows of a budget
    spent saying nothing. The two `--affected-format` blocks are the
    exception, because there the block is the whole answer.
    """
    if block in _CODE_SPAN_BLOCKS:
        return [f"- `{rel}`" for rel in outcome[block]]
    return _BLOCK_LINES.get(block, lambda _outcome: [])(outcome)


def format_head(outcome: dict, block: str) -> str:
    """The head of a `--affected-format` block, which says which form it is.

    A caller pastes this into a pipeline without reading the block above it,
    so the head has to say what the lines under it select and how exactly.
    """
    if block == "pytest":
        return "## pytest node ids, one per line"
    if not outcome["scenarios"]:
        return "## behave selection"
    if _combined(outcome):
        return ("## behave selection, one argument pair per line for `xargs "
                f"behave`: more than {NAME_ARGS} scenarios, so one --name per "
                "feature file alternating its affected scenarios; two "
                "scenarios of one name are one selector and behave runs both")
    return ("## behave selection, one argument pair per line for `xargs "
            "behave`: one --name per affected scenario; two scenarios of one "
            "name are one selector and behave runs both")


def _behave_lines(outcome: dict) -> list:
    """The behave arguments that select exactly the scenarios named above.

    One `--name` per affected scenario, anchored on the whole name, and
    nothing else. `--name` is the only behave option that can express this
    selection: it is `action="append"`, so several of them are a union, and
    it is matched against a scenario's name wherever that scenario lives.

    `-i` cannot. It was tried, for a feature file every scenario of which is
    affected, and it is wrong twice over in behave 1.3.3: `--include` is a
    plain `store`, so the last `-i` on the line overwrites every earlier one,
    and it filters which files are collected at all, so it intersects with
    `--name` rather than adding to it. Measured: a change affecting all 24
    scenarios of 8 feature files selected 3 of them, and a change affecting
    one whole file and half of another selected none of the three it named.
    Under-selection, again, so brevity loses to correctness and every
    scenario gets its own argument.

    Above `NAME_ARGS` scenarios the names of one feature file are alternated
    into a single `--name` for that file, because a command line has a length
    and a selection of a thousand scenarios has to survive it. Same regular
    expression, same anchors, one argument per file rather than per scenario.

    Two scenarios of one name in one file are one `--name`, and behave runs
    both. That over-selects rather than under-selects, and the block above
    names each of them with its own line.

    No tag is ever emitted. behave applies `--tags` per scenario, and the map
    records the tags of a feature file as every `@word` anywhere in it,
    scenario tags and the `@` of an email address in a step line included,
    with nothing saying which line each came from. A tag built from that key
    selected the wrong scenarios, and once selected nothing at all: the
    reviewer's suite with `@slow` on the one scenario the change does not
    reach ran that one and skipped the two it does, and the same suite with
    `billing@example.com` in a step line emitted `@example.com` and ran none
    of the three. Under-selection in a test selection tool is the fault this
    whole answer is shaped to prevent, so the tag branch is gone rather than
    narrowed.

    `--name` is a regular expression behave searches the scenario's name
    with, and `_name_pattern` is how one is written.
    """
    if not outcome["scenarios"]:
        return [("nothing to run: no scenario in this map is reached by a "
                "change to these files")]
    by_file = _behave_names(outcome)
    combined = _combined(outcome)
    collected = []
    for names in by_file.values():
        if combined:
            collected.append("--name " + shlex.quote(_name_pattern(*names)))
            continue
        collected += ["--name " + shlex.quote(_name_pattern(symbol_name)) for symbol_name in names]
    return collected


_BLOCK_LINES: dict[str, Callable[[dict], list]] = {
    "scenarios": _scenario_lines,
    "routes": _route_lines,
    "behave": _behave_lines,
    "pytest": _pytest_block_lines,
}


def _behave_names(outcome: dict) -> dict:
    """`{feature file: [scenario names]}` for the scenarios this change
    reaches, both keys and names sorted, each name once."""
    by_file: dict = {}
    for rel, symbol_name, _line, _why in outcome["scenarios"]:
        names = by_file.setdefault(rel, [])
        if symbol_name not in names:
            names.append(symbol_name)
    return {rel: sorted(by_file[rel]) for rel in sorted(by_file)}


def _combined(outcome: dict) -> bool:
    """Whether this selection is more `--name` arguments than one command
    line should carry, and so is alternated one per feature file."""
    return sum(len(names) for names in _behave_names(outcome).values()) > NAME_ARGS


def _name_pattern(*names: str) -> str:
    """Scenario names as the regular expression `behave --name` takes.

    Anchored at both ends, with two allowances for a scenario outline, whose
    rows behave runs under a name of its own: it substitutes each example's
    values into the name and appends ` -- @1.1` to it, so `Scenario Outline:
    Pay in <currency>` runs as `Pay in GBP -- @1.1`. A `<placeholder>` is
    therefore matched by anything and the suffix is allowed after the name.
    Measured with behave 1.3.3: without those two an outline is skipped by its
    own selector, which is the silent under-selection this whole answer is
    shaped to prevent.

    Several names alternate inside one group, which is what the combined form
    of a large selection prints.
    """
    inner = "|".join(_OUTLINE_SLOT.sub(".*", re.escape(symbol_name)) for symbol_name in names)
    return "^" + (inner if len(names) == 1 else f"({inner})") + "( -- @|$)"


# The head every graph answer's rules go under. The first line of an answer
# carries the counts and the one clause that decides what they mean; every
# other rule is a row of this block, where the budget can cut it without
# taking the count or the caveat with it. `unreached` prints the same head
# for the same reason.
HOW_COUNTED = "## How this was counted"


# --------------------------------------------------------------------- path
#
# One chain from A to B over the same `calls` rows `affected` walks, in the
# other direction: caller to callee, forward, which is how a reader asks "how
# does this reach that". `affected` walks upward because it starts at a change
# and wants the tests above it; `path` walks downward because it starts at a
# caller and wants the callee under it. Same rows, same resolutions, same
# ambiguous-edge rule, so a hop printed here is a hop the map already holds.


def _edge_files(map_row: dict) -> list:
    """The files one `calls` row's callee may be declared in.

    The settled file where the edge named one, and every candidate where it
    named several. An ambiguous edge is walked into each candidate rather
    than dropped or guessed at: the map says it could not choose, and a walk
    that chose for it would print a chain the graph does not hold.
    """
    settled = map_row.get("file")
    if settled:
        return [settled]
    return sorted(str(candidate) for candidate in (map_row.get("candidates") or ()))


def _file_named(path: str, root: str, hint: str) -> bool:
    """Whether `hint` names `path`: the repo-relative path, a suffix of it,
    or its basename. The rule `definition_at()` resolves a stack trace's file with, so
    `cli.py:main` and `src/where_are_we/cli.py:main` are one question."""
    rel = _rank_graph.relative(path, root)
    want = hint.replace(os.sep, "/").lstrip("./")
    return bool(want) and (rel == want or rel.endswith("/" + want)
                           or os.path.basename(rel) == want)


def _graph_nodes(map_doc: dict) -> dict:
    """`{name: {files}}`: every node this walk can stand on.

    `spans` first, which is where a declaration and its file live. Then the
    `xrefs` table itself, both ends of every row, because the walk is over
    that table and a graph can hold a node the declaration index does not: a
    repository mapped with no product root writes its `calls` rows and no
    `spans` at all, and a path through those rows is still a path. An
    endpoint this can name is exactly an endpoint the walk can start or
    finish on.
    """
    collected: dict = {}
    for symbol_name, sites in (map_doc.get("spans") or {}).items():
        for site in sites or ():
            if site.get("file"):
                collected.setdefault(symbol_name, set()).add(site["file"])
    for map_row in map_doc.get("xrefs") or []:
        edge = map_row.get("edge")
        if edge == "declares":
            collected.setdefault(str(map_row.get("object") or ""),
                           set()).add(_subject_file(map_row))
        elif edge == "calls":
            caller = str(map_row.get("subject") or "")
            collected.setdefault(caller.rpartition(":")[2],
                           set()).add(caller.rpartition(":")[0])
            for file in _edge_files(map_row):
                collected.setdefault(str(map_row.get("object") or ""), set()).add(file)
    collected.pop("", None)
    return collected


def _endpoint(map_doc: dict, root: str, spec: str) -> tuple:
    """`(nodes, name, problem)`: the `(file, name)` pairs one endpoint names.

    `spec` is a name, or `FILE:NAME` where the file narrows a name several
    files declare. A node of this walk is one name in one file, which is what
    a `calls` row's settled file and object name are together.

    A dotted name falls back to its last segment: `spans` holds a method
    under both `CheckoutPage.click_1` and `click_1`, and a `calls` row's
    object is always the bare form, so the bare form is the node's name and a
    reader who typed the qualified one is answered about the same node.
    """
    content = (spec or "").strip()
    hint, sep, symbol_name = content.rpartition(":")
    if not sep:
        hint, symbol_name = "", content
    if not symbol_name:
        return [], content, f"{spec!r} is not a name; give me NAME or FILE:NAME"
    known = _graph_nodes(map_doc)
    files = known.get(symbol_name) or set()
    if not files and "." in symbol_name:
        bare = symbol_name.rpartition(".")[2]
        if known.get(bare):
            symbol_name, files = bare, known[bare]
    nodes = sorted((file, symbol_name) for file in files)
    if not nodes:
        return [], symbol_name, f"no declaration of {symbol_name!r} in this map"
    if hint:
        narrowed = [number for number in nodes if _file_named(number[0], root, hint)]
        if not narrowed:
            return [], symbol_name, (f"{symbol_name!r} is declared in this map, but not in "
                              f"a file called {hint!r}")
        nodes = narrowed
    return nodes, symbol_name, ""


def path(map_doc: dict, first_item: str, block: str, depth: int = DEFAULT_DEPTH) -> dict:
    """The shortest call chain from `a` to `b`, over the `calls` rows.

    Breadth first from every declaration `a` names, following each node's own
    `calls` rows forward. The rows out of one node are sorted by callee,
    call-site line and resolution, and each hop's frontier is sorted, so the
    hop a node is first reached at and the edge that reached it are the same
    on every run and the chain printed is the same chain.

    A visited set carries across hops, so a cycle is walked once and the walk
    terminates on a graph that holds one; a node reached at hop 3 is not
    reached again at hop 5, which is what makes the first chain found the
    shortest one.

    An ambiguous edge is followed into every candidate. The map says several
    files declare that name and nothing said which, and a walk that picked
    one would print a chain the graph does not hold; the hop's own line names
    the candidates and says which of them this chain took.

    Returns the blocks the answer prints: `hops`, each
    `(caller file, caller name, row, callee file, callee name)`; `nearest`,
    the deepest frontier the walk reached when there is no chain, as
    `(file, name, hop)`; and the counts and complaints the first line states.
    """
    depth = max(1, min(int(depth), MAX_DEPTH))
    root = map_doc.get("repo") or ""
    starts, a_name, a_bad = _endpoint(map_doc, root, first_item)
    targets, b_name, b_bad = _endpoint(map_doc, root, block)
    collected = {"a": first_item, "b": block, "a_name": a_name, "b_name": b_name, "depth": depth,
           "root": root, "hops": [], "nearest": [], "reached": 0,
           "problem": a_bad or b_bad, "same": False}
    if collected["problem"]:
        return collected
    goal = set(targets)
    if goal & set(starts):
        collected["same"] = True
        return collected

    # The same walk `affected`, `reaches` and `unreached` run, pointed the
    # other way. `_climb` sorts each node's rows and stops on the goal, which
    # is what this used its own breadth-first loop for; keeping two loops over
    # one table is how the two come to disagree about a chain.
    visited = _climb(map_doc, starts, depth, upward=False, goal=set(targets))

    # The start counted itself, so the reach is what the walk added to it.
    collected["reached"] = len(visited) - len(starts)
    # A goal node the walk actually arrived at, rather than one that was a
    # start: `_climb` seeds the starts at hop 0 with no parent, and a start
    # that is also a goal was handled above.
    landed = sorted(node_count for node_count in visited if node_count in goal and visited[node_count][2] is not None)
    matched = landed[0] if landed else None
    if matched is None:
        # Where the walk stopped: the last frontier it reached, which is the
        # honest answer to "how close did you get". Not the nodes nearest `b`
        # by any other measure: a node the forward walk reached that a walk
        # back from `b` also reached would be a path, so there is no such
        # node to name.
        deepest = max((hop for hop, _row, _parent in visited.values()), default=0)
        frontier = [number for number, (hop, _r, _p) in visited.items() if hop == deepest]
        collected["nearest"] = sorted((_rank_graph.relative(file_path, root), number,
                                 visited[(file_path, number)][0]) for file_path, number in frontier)
        return collected

    chain = []
    tree_node = matched
    while visited[tree_node][2] is not None:
        _hop, map_row, parent = visited[tree_node]
        chain.append((parent[0], parent[1], map_row, tree_node[0], tree_node[1]))
        tree_node = parent
    collected["hops"] = list(reversed(chain))
    return collected


# The blocks a `path` answer prints, as `(name, floor percentage)`. Only one
# of the two ever holds a row: a walk that arrived prints its chain and a
# walk that did not prints where it stopped, so the percentages decide
# nothing and are there because every block in this project has one.
PATH_BLOCKS = (("path", 55), ("nearest", 25), ("counted", 20))
PATH_NAMES = tuple(symbol_name for symbol_name, _pct in PATH_BLOCKS)


def path_head(outcome: dict, block: str) -> str:
    """The head of one `path` block."""
    if block == "path":
        return "## The chain, one hop per line, with how each edge was resolved"
    if block == "counted":
        return HOW_COUNTED
    hop = outcome["nearest"][0][2] if outcome["nearest"] else 0
    if not hop:
        # Hop 0 is the start itself, which the walk did not reach: it began
        # there. The block still prints, because naming the node the question
        # was asked about is the answer to "where did it get to".
        return "## Where the walk stopped: the start, which calls nothing here"
    return f"## Where the walk stopped: the names it reached at hop {hop}"


def path_summary(outcome: dict, limit: int) -> str:
    """The first line of a `path` answer: the counts, and the one clause that
    decides what a missing chain means.

    Short, because a first line is read on every turn after and the rules
    behind it are not: they are rows of `## How this was counted`, where they
    can be cut without taking the count with them. The clause that stays is
    cross-file, because it is the reason a chain a reader can see in the
    source is missing here, and a reader who does not know it will conclude
    the code does not call what it calls.
    """
    rule = "Only cross-file calls are in this graph."
    room = f"{limit} characters."
    if outcome["problem"]:
        return f"{outcome['problem']}. {room}"
    if outcome["same"]:
        return (f"{outcome['a']} and {outcome['b']} are the same declaration, "
                f"so the chain is empty. {room}")
    if outcome["hops"]:
        return (f"`{outcome['a']}` reaches `{outcome['b']}` in "
                f"{_plural(len(outcome['hops']), 'hop')}, the shortest chain "
                f"the graph holds. Depth {outcome['depth']}, {room}")
    if not outcome["reached"]:
        # It never left the start. Saying "0 names reached, the ones it
        # stopped at are below" over a block naming the start itself reads as
        # a walk that got somewhere, which it did not.
        return (f"No path from `{outcome['a']}` to `{outcome['b']}`: nothing "
                f"`{outcome['a_name']}` calls is in this graph, so the walk "
                f"had nowhere to go from it. {room}")
    return (f"No path from `{outcome['a']}` to `{outcome['b']}` within "
            f"{_plural(outcome['depth'], 'hop')}. "
            f"{_plural(outcome['reached'], 'name')} reached; where the walk "
            f"stopped is below. {rule} Depth {outcome['depth']}, {room}")


def path_lines(outcome: dict, block: str) -> list:
    """One `path` block's rows, whole, before anything is cut to a budget."""
    if block == "path":
        map_rows = []
        for index, (holder, symbol_name, map_row, target, callee) in enumerate(outcome["hops"],
                                                                1):
            rel = _rank_graph.relative(holder, outcome["root"])
            where = _rank_graph.relative(target, outcome["root"])
            line_section = (f"{index}. `{rel}:{symbol_name}` calls `{callee}` at line "
                    f"{map_row.get('line')}, {map_row.get('resolution')}, declared in "
                    f"`{where}`")
            if map_row.get("resolution") == "ambiguous":
                every = [_rank_graph.relative(candidate, outcome["root"])
                         for candidate in _edge_files(map_row)]
                line_section += (f"; {_plural(len(every), 'file')} declare "
                         f"`{callee}` and nothing said which: "
                         + ", ".join(f"`{char_item}`" for char_item in every))
            map_rows.append(line_section)
        return map_rows
    if block == "nearest":
        return [f"- `{rel}:{symbol_name}`, "
                + ("the start itself" if not hop
                   else f"{_plural(hop, 'hop')} out")
                for rel, symbol_name, hop in outcome["nearest"]]
    if block == "counted":
        map_rows = [("- only cross-file calls are in this graph: a call inside the "
                "file that declares the callee is not written to `xrefs` at "
                "all, so a hop through one is a hop this cannot walk"),
                (f"- breadth first to {_plural(outcome['depth'], 'hop')}, the "
                "rows out of a node sorted by callee, call-site line and "
                "resolution and every frontier sorted, so the same question "
                "gives the same chain on every run"),
                ("- a visited set carries across hops, so a cycle is walked "
                "once and the first chain found is the shortest"),
                ("- an ambiguous edge is followed into every file that "
                "declares the callee rather than guessed at, and the hop says "
                "which of them the chain took")]
        amb = sum(1 for hop in outcome["hops"]
                  if hop[2].get("resolution") == "ambiguous")
        if amb:
            map_rows.append(f"- {_plural(amb, 'hop')} of the chain above "
                        f"{'goes' if amb == 1 else 'go'} through such an edge")
        if not outcome["hops"] and outcome["reached"]:
            map_rows.append("- the names below are the last frontier the walk "
                        "reached; a name both this walk and a walk back from "
                        "the other end reached would be a path, so there is "
                        "no nearer set to name")
        return map_rows
    return []


# -------------------------------------------------------------------- range


def _end_reason(map_doc: dict, site: dict) -> str:
    """Why one declaration's end is `?`.

    `spans` records an end where a parser knew one and null where nothing
    did, which is either the language being read by the pattern table or the
    file having been read to a limit, so the last declaration in it ends at
    the cut. The two are told apart here by whether this is the last
    declaration the map holds for that file: below the last one, a cut cannot
    be the reason.
    """
    file = site.get("file")
    starts = [string_item.get("start") or 0 for sites in (map_doc.get("spans") or {}).values()
              for string_item in sites or () if string_item.get("file") == file]
    base = ("this map records an end only where a parser knew one, and "
            "nothing here measured where the declaration stops")
    if starts and (site.get("start") or 0) >= max(starts):
        return (base + "; it is the last declaration in the file, so a read "
                "cut short would end it here too")
    return (base + "; it is not the last declaration in the file, so the "
            "read limit is not the reason")


def symbol_range(map_doc: dict, symbol_name: str) -> dict:
    """Every home of one name with its range, and the shortest one's text.

    The move an agent makes before an `Edit`: it needs the file, the first
    line, the last line, and the line after the last so an insertion lands
    outside the definition rather than inside it. All three are in `spans`
    and the text is in `lines`, so this is a lookup rather than a read of the
    file at a guessed offset.

    The shortest site is the one whose text is printed, because a name
    declared in two places is usually a small real one and a large one that
    shadows it, and the small one fits an answer. Ties by file then start.
    Sites whose end nothing measured cannot be the shortest, because their
    length is unknown; they are still listed, with `?` and the reason.

    Returns `sites` (every home, in path order), `shortest`, `text` (its
    lines), `anchor` (start, end and the line after end, each with its own
    text) and the complaint when the map holds no such name.
    """
    root = map_doc.get("repo") or ""
    spans = map_doc.get("spans") or {}
    wanted = (symbol_name or "").strip()
    sites = spans.get(wanted) or []
    if not sites and "." in wanted:
        bare = wanted.rpartition(".")[2]
        if spans.get(bare):
            wanted, sites = bare, spans[bare]
    collected = {"name": wanted, "asked": symbol_name, "root": root, "sites": [],
           "shortest": None, "text": [], "anchor": [], "unknown": 0,
           "redacted": 0, "problem": ""}
    if not wanted:
        collected["problem"] = "give me a name"
        return collected
    if not sites:
        collected["problem"] = f"no declaration of {symbol_name!r} in this map"
        return collected
    ordered = sorted(sites, key=lambda string_item: (str(string_item.get("file")),
                                           string_item.get("start") or 0,
                                           str(string_item.get("kind"))))
    # Each site with the reason its end is `?`, empty where an end is known,
    # so the row that prints the `?` prints why beside it rather than sending
    # the reader to a sentence somewhere else in the answer.
    collected["sites"] = [(site, "" if site.get("end") is not None
                     else _end_reason(map_doc, site)) for site in ordered]
    collected["unknown"] = sum(1 for site in ordered if site.get("end") is None)
    measured = [text_s for text_s in ordered if text_s.get("end") is not None]
    if not measured:
        return collected
    shortest = min(measured, key=lambda section: (section["end"] - section["start"],
                                            str(section.get("file")), section["start"]))
    collected["shortest"] = shortest
    body_text = source.body_lines(map_doc, shortest["file"])
    start, end = shortest["start"], shortest["end"]
    collected["text"] = list(body_text[start - 1:end])
    # The three numbers an editor anchors on, each with the line it names, so
    # an `Edit` can match on text rather than trusting a number alone. The
    # line after the end is the one an insertion goes above; where the
    # definition ends the file there is no such line and the row says so.
    after = body_text[end] if end < len(body_text) else None
    collected["anchor"] = [("start", start, body_text[start - 1] if start <= len(body_text)
                      else None),
                     ("end", end, body_text[end - 1] if end <= len(body_text) else None),
                     ("after", end + 1, after)]
    # Whether any line this answer prints was redacted on the way into the
    # map. `_mapper/walk.py` replaces a value that looks like a secret, so
    # such a line is not the line on disk and an `Edit` anchored on it either
    # fails to match or writes the marker into the source. The rows say so
    # and the first line says so; reading the file to recover the real text
    # is the other way out and this does not take it, because nothing in this
    # module opens a source file and a map is often read far from the tree it
    # was built from, where the file would be a different file or no file.
    collected["redacted"] = sum(1 for source_line in collected["text"] if REDACTED in source_line) + sum(
        1 for _label, _n, text_line in collected["anchor"] if text_line and REDACTED in text_line)
    return collected


RANGE_BLOCKS = (("sites", 20), ("text", 45), ("anchor", 20), ("counted", 15))
RANGE_NAMES = tuple(symbol_name for symbol_name, _pct in RANGE_BLOCKS)


def range_head(outcome: dict, block: str) -> str:
    """The head of one `range` block."""
    if block == "sites":
        return "## Every home of this name, as file:start-end kind"
    if block == "text":
        site = outcome["shortest"] or {}
        where = _rank_graph.relative(str(site.get("file")), outcome["root"])
        return (f"## The shortest of them whole: `{where}:"
                f"{site.get('start')}-{site.get('end')}`")
    if block == "counted":
        return HOW_COUNTED
    return ("## The lines an editor anchors on: first, last, and the one "
            "after the last")


def range_summary(outcome: dict, limit: int) -> str:
    """The first line of a `range` answer: how many homes, and the one clause
    an agent about to anchor an edit has to read before it does.

    Redaction is that clause. Everything else about how the sites were chosen
    and why an end can be unknown is a row of `## How this was counted`,
    where the budget can cut it; a line that is not the line on disk cannot
    be cut, because the whole answer is sold on anchoring an edit on it.
    """
    if outcome["problem"]:
        return f"{outcome['problem']}. {limit} characters."
    heading = (f"`{outcome['name']}` is declared in "
            f"{_plural(len(outcome['sites']), 'place')}"
            + (f", {outcome['unknown']} of them ending at `?`"
               if outcome["unknown"] else "") + f". {limit} characters.")
    if outcome["redacted"]:
        heading += (f" {_plural(outcome['redacted'], 'line')} below "
                 f"{'holds' if outcome['redacted'] == 1 else 'hold'} "
                 f"`{REDACTED}` and {'is' if outcome['redacted'] == 1 else 'are'}"
                 " not the line on disk: do not anchor an edit there.")
    if not outcome["shortest"]:
        heading += " No site has a measured end, so there is no text to print."
    return heading


def range_lines(outcome: dict, block: str) -> list:
    """One `range` block's rows, whole, before anything is cut to a budget.

    The `text` block's rows are source lines and carry no bullet: they are
    the file's own text, and a marker in front of them would have to be
    stripped by whoever pastes them back.
    """
    if block == "sites":
        map_rows = []
        for site, reason in outcome["sites"]:
            where = _rank_graph.relative(str(site.get("file")),
                                         outcome["root"])
            end = site.get("end")
            start = (f"- `{where}:{site.get('start')}-"
                   f"{end if end is not None else '?'}` "
                   f"{site.get('kind') or 'name'}")
            if reason:
                start += f" (end unknown: {reason})"
            map_rows.append(start)
        return map_rows
    if block == "text":
        return list(outcome["text"])
    if block == "counted":
        map_rows = [("- every home comes from the map's `spans` key, in path "
                "order, and nothing here opens a source file"),
                ("- the text printed is the shortest site with a measured "
                "end, ties by file then start: a name declared twice is "
                "usually a small real one and a large one shadowing it"),
                ("- an end of `?` is a declaration nothing measured, and the "
                "site's own row says whether a read cut short is ruled out"),
                ("- the three anchors are the first line of the definition, "
                "the last, and the one after the last, so an insertion after "
                "the last lands outside the definition rather than inside it")]
        if outcome["redacted"]:
            map_rows.append("- a line holding `" + REDACTED + "` had a value "
                        "that looked like a secret written over on the way "
                        "into the map, so it is not the line on disk. This "
                        "answer marks it rather than reading the file back: "
                        "nothing in this module opens a source file, and a "
                        "map is often read far from the tree it was built "
                        "from, where that path is a different file or none")
        return map_rows
    if block == "anchor":
        map_rows = []
        for label, number, content in outcome["anchor"]:
            if content is None:
                map_rows.append(f"- {label} {number}: the file ends at "
                            f"{number - 1}, so there is no line here")
            elif not content.strip():
                map_rows.append(f"- {label} {number}: a blank line")
            else:
                map_rows.append(f"- {label} {number}: `{content}`"
                            + ("  (this map redacted a value on this line, "
                               "so it is not the line on disk; do not anchor "
                               "on it)" if REDACTED in content else ""))
        return map_rows
    return []


# --------------------------------------------------------------- dead, hot

# The declaration kinds a `calls` row can name. The graph this walks is a
# call graph, so a constant or a type is never reached by it and would sit in
# `unreached` for ever whatever the tests do; naming those would drown the
# definitions the answer is about.
#
# The cost is one language idiom. `const charge = (amount) => amount` is a
# function everywhere but in the map, which records it as kind `constant`,
# with nothing beside it saying the value is callable: the pattern table sees
# `export const NAME =` and stops there, and `spans` keeps no initialiser. So
# an untested arrow function is neither in this list nor in its denominator.
# `reaches` has no such limit and answers for a constant like any other name,
# which is where a reader who suspects one goes. Stated in the block that
# says how the count was made.
CALLABLE_KINDS = ("class", "function")

# `dead` asks the same of the same graph and wants the same answer: a
# constant or a module nothing calls is not dead code either, because
# `xrefs` records calls and imports rather than every read of every name,
# so every constant in the map would be listed and the list would say
# nothing. One tuple under one name, so the two answers cannot drift.



# The names left out whatever the graph says, because something other than a
# call reaches them. Printed in the answer's first line, so a reader knows
# what the list is not.
DEAD_EXCLUDED = (
    ("a dunder the language itself calls (`__init__` and every other "
    "`__name__`)"),
    "`main`",
    "a name starting with `test`, and every case `pytest_tests` records",
    "a step function, which behave calls off a phrase in a feature file",
    "a definition in a file a `routes_served` row is served from",
    "a definition in a file `entry_points` names as a launch script",
)

# How many files `dead` and how many definitions `hot` print when nobody
# says. The same order of magnitude as `--rank`'s own default cut down to
# what a reader scans: a hundred dead files is a project to work through
# rather than an answer to read.
DEAD_LIMIT = 40
HOT_LIMIT = 40

# How many commit lines `_mapper/build.py` keeps for one file in
# `git_history`. Only used to mark a count read off that key as a floor,
# which is what a map built before `git_commits` existed can offer.
_CAPPED_LINES = 5


def _called(map_doc: dict) -> set:
    """`{(file, name)}` every `calls` row lands on.

    An ambiguous row lands on each of its candidates, so a name several files
    declare is called in all of them. That over-counts, and it over-counts in
    the direction that keeps a definition out of `dead`: calling something
    dead that is called is worse than leaving something dead off the list.
    """
    collected = set()
    for map_row in map_doc.get("xrefs") or []:
        if map_row.get("edge") != "calls":
            continue
        for file in _edge_files(map_row):
            collected.add((file, str(map_row.get("object") or "")))
    return collected


def _call_suffixes(map_doc: dict) -> set:
    """The file extensions this map's `calls` rows actually reach.

    Read off the table rather than hard coded, because which languages the
    call graph covers is a property of the build: Python by `ast`, several
    more by pattern, and more again under the `[precise]` extra. A
    declaration in a file of any other kind can never have an incoming row,
    so calling it dead would report a bound of this graph as a fact about the
    code: a `def` quoted inside a Markdown fence is not dead code, it is
    documentation.

    Both ends of every row, so a language whose files only ever declare and
    never call is still covered.

    What it costs: real code in a language this particular build's call graph
    did not reach is dropped with the prose. On this repository's own map a
    `--no-semantic` build places no `.ts` or `.tsx` edge, so `App.tsx:App`
    and `api.ts:getUser` are not judged either way. That is the trade this
    rule makes, and the row of `## How this was counted` that names the
    suffixes counted says so, so a reader can see which languages were left
    out rather than read an absence as a clean bill.

    Empty when the graph holds no `calls` row at all, which is a repository
    this cannot answer the question for; `dead` says that rather than
    printing a clean nothing.
    """
    collected = set()
    for map_row in map_doc.get("xrefs") or []:
        if map_row.get("edge") != "calls":
            continue
        for file in [_subject_file(map_row), *_edge_files(map_row)]:
            collected.add(os.path.splitext(str(file))[1].lower())
    collected.discard("")
    return collected


def _excluded_files(map_doc: dict, root: str) -> tuple:
    """`(files, ambiguous)`: the files whose definitions are left out.

    A file a route is served from, and a file `entry_points` names as a
    launch script. `routes_served` records the basename of the serving file
    and no path (`GET /invoice  (api.py)`), so where two files of one
    basename exist the map cannot say which of them serves the route and
    both are excluded. `ambiguous` counts the basenames that matched more
    than one file, and a row of `## How this was counted` says how many
    were taken out on a guess, because silently dropping a file's rows is the
    one way this list can be wrong rather than long.
    """
    bases = set()
    for route in map_doc.get("routes_served") or ():
        matched = _ROUTE_FILE.search(str(route))
        if matched:
            bases.add(matched.group(1))
    scripts = {str(entry_key) for entry_key in (map_doc.get("entry_points") or {})}
    by_base: dict = {}
    collected = set()
    for sites in (map_doc.get("spans") or {}).values():
        for site in sites or ():
            file = site.get("file")
            if not file:
                continue
            rel = _rank_graph.relative(file, root)
            base = os.path.basename(rel)
            if base in bases:
                by_base.setdefault(base, set()).add(file)
            if base in bases or rel in scripts:
                collected.add(file)
    return collected, sum(1 for files in by_base.values() if len(files) > 1)


def _readable(symbol_name: str) -> tuple:
    """How to choose between the spellings one declaration is held under.

    A site is in `spans` more than once: a class is there as `LoginPage` and
    as `class LoginPage`, and a method as `LoginPage.sign_in` and `sign_in`.
    The name a reader greps for is the one that reads as an identifier, so a
    spelling with a space in it loses to one without, and among those the
    qualified one wins, because `LoginPage.sign_in` says which class and
    `sign_in` does not.
    """
    return (" " in symbol_name, -len(symbol_name), symbol_name)


def _entry_name(symbol_name: str) -> bool:
    """Whether a name is an entry point rather than something called.

    The last segment, so `Case.test_pay` and `test_pay` are both test entry
    points and `Thing.__init__` is a dunder.
    """
    bare = symbol_name.rpartition(".")[2]
    return (bare == "main" or bare.startswith("test")
            or (bare.startswith("__") and bare.endswith("__")))


def dead(map_doc: dict, limit: int = DEAD_LIMIT) -> dict:
    """The definitions no `calls` row lands on, grouped by file.

    A site rather than a name: `spans` holds a method under both
    `CheckoutPage.click_1` and `click_1`, one declaration on one line, and a
    list that named both would report twice the dead code a file has. The
    qualified spelling is the one printed, because it is the one a reader
    greps for; a site is called when any of its spellings is called.

    `DEAD_EXCLUDED` says what is left out and the answer's first line prints
    it, because a list of things nothing calls is only readable when the
    reader knows which callers it does not count.

    The caveat that matters most is not an exclusion: `xrefs` holds cross
    file calls and nothing else, so a function called only from the file that
    declares it has no incoming row and is here. The first line says so.
    """
    root = map_doc.get("repo") or ""
    limit = max(1, int(limit))
    called = _called(map_doc)
    step_at, _func_at = _declaration_sites(map_doc)
    skip_files, guessed = _excluded_files(map_doc, root)
    cases = {symbol_name for names in (map_doc.get("pytest_tests") or {}).values()
             for symbol_name in names or ()}

    # By site, with every name that site is declared under, so one `def` is
    # one row and a call on any of its spellings keeps it off the list.
    reachable = _call_suffixes(map_doc)
    at_site: dict = {}
    for symbol_name, sites in (map_doc.get("spans") or {}).items():
        for site in sites or ():
            if site.get("kind") not in CALLABLE_KINDS or not site.get("file"):
                continue
            if os.path.splitext(str(site["file"]))[1].lower() not in reachable:
                continue
            at_site.setdefault((site["file"], site.get("start") or 0),
                               []).append(symbol_name)

    map_rows = []
    for (file, start), names in at_site.items():
        if file in skip_files or step_at.get((file, start)) is not None:
            continue
        if any(_entry_name(node_count) or node_count in cases for node_count in names):
            continue
        if any((file, number) in called or (file, number.rpartition(".")[2]) in called
               for number in names):
            continue
        map_rows.append((_rank_graph.relative(file, root),
                     min(names, key=_readable), start))

    by_file: dict = {}
    for rel, symbol_name, start in sorted(map_rows, key=lambda outcome: (outcome[0], outcome[2], outcome[1])):
        by_file.setdefault(rel, []).append((symbol_name, start))
    files = sorted(by_file.items())
    return {"files": files[:limit], "held": len(files), "total": len(map_rows),
            "considered": len(at_site), "limit": limit, "guessed": guessed,
            "graph": bool(reachable), "declared": sum(
                1 for sites in (map_doc.get("spans") or {}).values()
                for site in sites or () if site.get("kind") in CALLABLE_KINDS),
            "suffixes": ", ".join(sorted(reachable)) or "none"}


DEAD_BLOCKS = (("dead", 70), ("counted", 30))
DEAD_NAMES = tuple(symbol_name for symbol_name, _pct in DEAD_BLOCKS)


def dead_head(_outcome: dict, block: str) -> str:
    """The head of one `dead` block."""
    if block == "counted":
        return HOW_COUNTED
    return "## Definitions with no incoming call row, by file, in path order"


def dead_summary(outcome: dict, limit: int) -> str:
    """The first line of a `dead` answer: the counts, and the one sentence
    that decides what they mean.

    Short. It used to carry both caveats, the file-kind rule, the whole
    exclusion list and the route guess, which came to about a thousand
    characters: a first line that long is re-read on every turn of a
    conversation, and it put the whole answer out of reach below its own
    length. Everything but the sentence a reader has to have is a row of
    `## How this was counted`, which the budget may cut.

    The sentence that stays is the one the flag's name argues against. Most
    of this list, on a library, is a call the map could not place rather than
    a definition nothing calls, and a reader who takes the rows for dead code
    and deletes them will break the build.

    A map whose graph holds no `calls` row cannot answer the question at all,
    and says so instead of printing a clean nothing, which is the reading a
    small repository would otherwise get.
    """
    if not outcome["graph"]:
        return (f"No call graph in this map: not one `xrefs` calls row, so "
                f"nothing here can be called dead. The map holds "
                f"{outcome['declared']} function"
                f"{'' if outcome['declared'] == 1 else 's'} and classes. "
                f"{limit} characters.")
    return (f"{outcome['total']} of {outcome['considered']} definitions in "
            f"{_plural(outcome['held'], 'file')} have no incoming calls row. "
            f"Most of a list like this is calls the map could not place, not "
            f"dead code. Top {outcome['limit']} files, {limit} characters.")


def dead_lines(outcome: dict, block: str) -> list:
    """The one `dead` block's rows: one file per row, its dead definitions
    with the line each starts on.

    One row per file rather than per definition, so a block cut to a budget
    loses whole files and never a file's header with its names below it. It
    is also the shape the map's own "Page-object methods nothing calls"
    section prints, which is the same question asked of a different table.
    """
    if block == "counted":
        if not outcome["graph"]:
            # No calls row at all, so there is no list above and no rule that
            # made one. What is worth saying is what the map does hold and
            # what would have to change for the question to have an answer.
            return [("- a definition is called dead here when no `xrefs` "
                    "calls row lands on it, and this map holds no such row, "
                    "so the question has no answer rather than the answer no"),
                    (f"- the map does hold {outcome['declared']} function"
                    f"{'' if outcome['declared'] == 1 else 's'} and classes, "
                    "in every language it indexed"),
                    ("- `calls` rows are written for the languages this build "
                    "resolves calls in; a tree of any other, or a map from "
                    "before 1.5.0, has none")]
        map_rows = [("- only cross-file calls are in this graph, so a definition "
                "called from the file that declares it has no incoming row "
                "and is above"),
                ("- so is one whose callers this map's resolver could not "
                "place, which is what a call through an imported module "
                "looks like: on a library that is most of the list, and on a "
                "test suite, where a page object is called from step modules, "
                "it is few"),
                (f"- counted over the {outcome['considered']} functions and "
                "classes this map holds in the file kinds its call graph "
                f"reaches ({outcome['suffixes']}); a declaration in any other "
                "language is not judged either way, because no row could ever "
                "land on it"),
                # Measured rather than guessed at: the resolver looks a callee
                # name up in the table of function declarations, and a class
                # name is in a table of its own beside it, so `Widget()`
                # writes no row from inside a function either. That is why
                # `dead` on this project's own `suite` fixture returns
                # `CheckoutPage`, which a step module constructs at module
                # level: it is the construction that is missing from the
                # graph, not the module level.
                ("- a class is reached here only through something declared "
                "inside it: the resolver places a callee by the function "
                "declarations it indexed and holds class names in a table of "
                "its own, so constructing a class writes no calls row and a "
                "class only ever constructed is above")]
        map_rows += [f"- left out: {rule}" for rule in DEAD_EXCLUDED]
        if outcome["guessed"]:
            map_rows.append(
                f"- {_plural(outcome['guessed'], 'route file basename')} "
                f"{'names' if outcome['guessed'] == 1 else 'name'} more than "
                "one file in this map and `routes_served` records no path, so "
                "every one of them was left out on a guess")
        map_rows.append(f"- grouped by file in path order, showing "
                    f"{len(outcome['files'])} of {outcome['held']}")
        return map_rows
    if block != "dead":
        return []
    return [f"- `{rel}`: "
            + ", ".join(f"{symbol_name} ({start})" for symbol_name, start in names)
            for rel, names in outcome["files"]]


def hot(map_doc: dict, limit: int = HOT_LIMIT) -> dict:
    """The ranked definitions weighted by how often their file changes.

    `rank` says what the repository is built around and `git_history` says
    what it keeps editing; either alone is half an answer. A file nothing
    reaches that changes every day is churn, and a file everything reaches
    that has not moved in a year is settled. What a reviewer wants is the
    product, and both numbers are printed so a reader can see which of the
    two put a row where it is.

    A file with no row in the most-changed-files section counts 1 rather than
    0: that section is the last ninety days, so a file missing from it has
    not changed lately, not never, and a zero would erase every definition in
    it from the ranking. That section is itself the forty busiest files, so a
    file outside it may have changed a great deal and still count 1; the
    first line says so, because a cap a reader cannot see is a number that
    lies.

    The count comes from `git_commits`, which is the real number of commits
    in the window. `git_history` is not it: that key keeps at most five
    commit lines a file, so counting its lines made every file in the section
    weigh exactly five and the multiplier two-valued, which reordered
    nothing. A map built before `git_commits` existed has only those lines,
    and then every count at the cap is written `5+` and two rows of
    `## How this was counted` say where the number came from and why it is a
    floor. Not the first line: that carries the counts and the one bound
    that decides what the ranking is, which is the forty-file one.

    `rank` is the map's top 200, so this ranks within those, and only the file
    kinds the call graph reaches, which is the rule `dead` already applies
    through `_call_suffixes`. Without it the two answers disagreed about the
    same declaration: `dead` refused to judge a `def` quoted inside a Markdown
    fence, because a file no `calls` row can reach can never have an incoming
    one, while `hot` ranked it. And `hot` was where it mattered, because the
    two most-committed files in a repository are usually its README and its
    changelog: on this repository before this, `CHANGELOG.md:169 at` was the
    second row and `README.md:509 charge`, a `def` inside a ```console fence
    in the README's own example output, the third, so a reader asking where to
    look first was told to read documentation third. 4 of 40 rows were `.md`.

    A map whose graph holds no `calls` row reaches no suffix at all, and then
    the filter is not applied: there is no evidence about kinds to apply, and
    an empty answer would be worse than a `rank`-ordered one. The
    `## How this was counted` block says which of the two happened.
    """
    root = map_doc.get("repo") or ""
    limit = max(1, int(limit))
    history = map_doc.get("git_history") or {}
    counts = map_doc.get("git_commits") or {}
    capped = bool(history) and not counts
    churn = ({rel: int(number or 0) for rel, number in counts.items()} if counts
             else {rel: len(entry_list or ()) for rel, entry_list in history.items()})
    reachable = _call_suffixes(map_doc)
    map_rows, skipped = [], 0
    for map_entry in map_doc.get("rank") or ():
        rel = _rank_graph.relative(str(map_entry.get("file") or ""), root)
        if reachable and os.path.splitext(rel)[1].lower() not in reachable:
            skipped += 1
            continue
        commits = churn.get(rel) or 1
        score = float(map_entry.get("score") or 0.0)
        map_rows.append((score * commits, rel, map_entry.get("line") or 0,
                     str(map_entry.get("name") or ""), score, commits))
    map_rows.sort(key=lambda outcome: (-outcome[0], outcome[1], outcome[2], outcome[3]))
    return {"rows": map_rows[:limit], "held": len(map_rows), "limit": limit,
            "churned": len(churn), "capped": capped, "skipped": skipped,
            "suffixes": ", ".join(sorted(reachable)) or "none",
            "section": len(history) or len(churn)}


HOT_BLOCKS = (("hot", 70), ("counted", 30))
HOT_NAMES = tuple(symbol_name for symbol_name, _pct in HOT_BLOCKS)


def hot_head(_outcome: dict, block: str) -> str:
    """The head of one `hot` block."""
    if block == "counted":
        return HOW_COUNTED
    return "## Rank score times commits, highest first"


def hot_summary(outcome: dict, limit: int) -> str:
    """The first line of a `hot` answer: the counts, and the bound that
    decides what the ranking is.

    One bound, not both. The most-changed section is the forty busiest files,
    so everything outside it weighs the same and the tail of this answer is
    `rank`'s own order: a reader who does not know that will read a ranking
    into rows that carry none. The rest, including the older-map cap, is a
    row of `## How this was counted`.
    """
    return (f"The top {len(outcome['rows'])} of {outcome['held']} ranked "
            f"definitions by rank score times commits, both numbers shown. "
            f"Churn covers the {_plural(outcome['churned'], 'busiest file')} "
            f"only, so anything outside them counts 1. {limit} characters.")


def hot_lines(outcome: dict, block: str) -> list:
    """One `hot` block's rows, with both numbers behind each product."""
    # A count the map capped is written `5+`, not `5`: that row is then a
    # floor rather than a measurement, and a reader multiplying it out can
    # see which it is without going back to the first line. Only the rows at
    # the cap are marked; a file with two commit lines really has two.
    def count(number: int) -> str:
        if outcome["capped"] and number >= _CAPPED_LINES:
            return f"{number}+ commits"
        return f"{number} commit{'' if number == 1 else 's'}"

    if block == "counted":
        map_rows = [("- the score is the map's own `rank`, which holds the top "
                f"{outcome['held'] + outcome['skipped']} definitions of this "
                "repository, so this ranks within those")]
        if outcome["capped"]:
            # Say where the number came from and what is wrong with it in
            # one breath. Naming `git_commits` as the source and then, five
            # rows later, saying the map has no such key is two rows that
            # cannot both be true.
            map_rows += [("- the commits are the commit lines `git_history` keeps, "
                     "because this map has no `git_commits` key"),
                     (f"- that key caps those lines at {_CAPPED_LINES} a file, "
                     f"so every count written `{_CAPPED_LINES}+` is a floor "
                     "and not a measurement; `--force` rebuilds the map with "
                     "the real numbers")]
        else:
            map_rows.append("- the commits are `git_commits`, what the "
                        "most-changed-files section counted over the last "
                        "ninety days")
        map_rows += [(f"- counted over the definitions `rank` holds in the file "
                 f"kinds this map's call graph reaches ({outcome['suffixes']}); "
                 f"{_plural(outcome['skipped'], 'definition')} left out that "
                 "way, because a `def` quoted inside a Markdown fence is "
                 "documentation and `dead` will not judge it either"),
                 (f"- that section is the "
                 f"{_plural(outcome['churned'], 'busiest file')} and no more, "
                 "so a file outside it counts 1 however often it changed and "
                 "this ranking is `rank`'s own order for those"),
                 ("- a merge commit names no file in the log that section is "
                 "built from and is not counted"),
                 ("- ties by path, then line, then name, so two builds of one "
                 "tree print the same order")]
        return map_rows
    if block != "hot":
        return []
    return [f"- `{rel}:{text_line}` {symbol_name}, rank {score:.9f} x {count(commits)} "
            f"= {product:.9f}"
            for product, rel, text_line, symbol_name, score, commits in outcome["rows"]]


# Definitions `unreached` does not count, whatever the graph says. A module's
# entry point is called by the runtime rather than by anything the map can
# see, and `__init__` is called by every construction of its class without a
# `calls` row naming it.
#
# `dead` has a rule of its own, `_entry_name` above, and the two are
# deliberately not one. `_entry_name` is wider: every dunder, not three
# names, and every name starting `test`. That is right for `dead`, which
# asks which definitions nothing calls and where a name the runtime or the
# runner calls is not an answer. It is wrong for `unreached`, which asks how
# much of the product the tests cover: every name the wider rule drops leaves
# the denominator as well as the list, so widening it here would report
# better coverage of a smaller product. Each answer's
# `## How this was counted` block prints its own list, and the README says
# why they differ.
ENTRY_POINTS = ("main", "__main__", "__init__")

# What a path looks like when the file on it is test scaffolding rather than
# product: the runner's own helpers, a conftest, a fixture builder. The map
# names the files each runner holds cases in, and those are handled as suite;
# this catches the modules beside them that declare no case and would
# otherwise be counted as product nothing tests, which is true and useless.
# `features/` and `e2e/` are not here on purpose: a product with a
# `features/` package is commoner than a suite this rule would catch that the
# map's own `features` key does not, and the cost of a false positive is a
# whole directory of product silently leaving the answer.
_TEST_DIRS = ("tests/", "test/", "spec/", "specs/")
_TEST_NAMES = ("conftest.py",)


def _is_test_path(rel: str) -> bool:
    """Whether one repository-relative path is test scaffolding."""
    here = rel.replace(os.sep, "/")
    base = here.rpartition("/")[2]
    if base in _TEST_NAMES or base.startswith("test_"):
        return True
    stem = base.rpartition(".")[0] or base
    if stem.endswith(("_test", "_spec", ".test", ".spec", "Test", "Spec")):
        return True
    return any(here.startswith(dir_name) or f"/{dir_name}" in here for dir_name in _TEST_DIRS)


# Where the map already says the suite is, key by key. Nothing here guesses
# from a directory name: `page_objects` and `drivers` are lists of paths,
# `features`, `steps`, `pytest_tests`, `js_tests`, `fixtures`, `perf_suites`
# and `helpers` are keyed by path, and `other_suites`/`more_suites` hold one
# such mapping per runner. Everything the walk indexed and none of these
# names is the product side: the code the tests are about, whether it sits
# under a product root of its own (`indexed` counts that side separately) or
# beside the suite in one repository.
#
# The precision of that split is the precision of the heuristics that filled
# those keys. A product module the mapper miscalls a page object is not
# product here, is not in the count, and is not in the list. So the files set
# aside are printed, in a block of their own, rather than only counted.
_SUITE_LISTS = ("page_objects", "drivers", "behave_environment_files",
                "api_tests")
_SUITE_KEYED = ("features", "steps", "pytest_tests", "js_tests", "fixtures",
                "perf_suites", "helpers")
_SUITE_RUNNERS = ("other_suites", "more_suites")

# The subset of those that hold tests rather than what a test drives. A page
# object method nothing calls is a question for `dead`; a test case nothing
# calls is the entry point every other answer here is walked from.
_TEST_LISTS = ("api_tests",)
_TEST_KEYED = ("js_tests", "perf_suites")
_TEST_RUNNERS = _SUITE_RUNNERS


def _paths(map_doc: dict, lists: tuple, keyed: tuple, runners: tuple) -> set:
    """The repository-relative paths those keys name, whatever their shape."""
    collected = set()
    for lookup_key in lists:
        collected.update(str(rel) for rel in (map_doc.get(lookup_key) or ()) if rel)
    for lookup_key in keyed:
        collected.update(str(rel) for rel in (map_doc.get(lookup_key) or {}) if rel)
    for lookup_key in runners:
        for group in (map_doc.get(lookup_key) or {}).values():
            collected.update(str(rel) for rel in (group or {}) if rel)
    return collected


def suite_files(map_doc: dict) -> set:
    """Every file the map names as part of the test suite, repo-relative.

    A path this returns is written the way the map's own keys write it, so
    the caller compares `_rank_graph.relative(...)` against it. A file the
    walk read under a product root keeps its absolute path there and is
    therefore never in this set, which is what makes the split work whether
    the product is a second root or a directory beside the suite.
    """
    return _paths(map_doc, _SUITE_LISTS, _SUITE_KEYED, _SUITE_RUNNERS)


def resolution(map_doc: dict) -> tuple:
    """`(resolved, sites)` over every language group in `call_graph_stats`.

    `sites` is every callee name the walk looked at and `resolved` how many
    of them some indexed file declares. Their ratio is how much of the call
    graph this map could place at all, which is the number that says whether
    "nothing reaches this" is a fact about the tests or about the walk.
    """
    stats = map_doc.get("call_graph_stats") or {}
    sites = sum(int((row_cells or {}).get("sites") or 0) for row_cells in stats.values())
    resolved = sum(int((map_row or {}).get("resolved") or 0)
                   for map_row in stats.values())
    return resolved, sites


def _rate(map_doc: dict) -> str:
    """The one sentence every `unreached` answer carries about its own reach."""
    resolved, sites = resolution(map_doc)
    if not sites:
        return "This map records no call graph statistics."
    return (f"The graph resolved {resolved} of {sites} callee names "
            f"({round(100 * resolved / sites)} percent).")


def crosses_roots(map_doc: dict) -> bool:
    """Whether any `calls` row names a file outside the repository root.

    The call graph is extracted from the files under `--repo` and from
    nothing else (`_mapper/build.py` builds `code_files` from a walk of that
    one tree and the per-language extractors loop over it); a product root
    named by `PRODUCT_SRC` is walked for declarations and lines only. So on a
    suite checked out beside its product, no edge crosses into the product
    and every name in it is reached by nothing. That is a property of the
    map rather than of the tests, and an answer about coverage that does not
    say so is wrong in the one direction that matters.
    """
    root = (map_doc.get("repo") or "").replace(os.sep, "/").rstrip("/")
    if not root:
        return True
    for map_row in map_doc.get("xrefs") or ():
        if map_row.get("edge") != "calls":
            continue
        for path in [map_row.get("file"), *list(map_row.get("candidates") or ())]:
            if path and not str(path).replace(os.sep, "/").startswith(root + "/"):
                return True
    return False


def _definitions(map_doc: dict, kinds=CALLABLE_KINDS) -> dict:
    """`{(file, start): (name, kind, end)}`: one identifier per declaration.

    `spans` can hold two names for one declaration: a Python class is
    recorded as `CheckoutPage` and `class CheckoutPage`, a method as `pay`
    and `CheckoutPage.pay`, a step function as `step_pay` and `def step_pay`.
    Counting both would double every count this module prints. The name kept
    is the one that reads as an identifier, which is the one without a space
    in it and then the shorter, the same rule the step functions are counted
    by.
    """
    best: dict = {}
    for symbol_name, sites in (map_doc.get("spans") or {}).items():
        for site in sites or ():
            kind = site.get("kind")
            if kind not in kinds:
                continue
            where = (site.get("file"), site.get("start"))
            order = (1 if " " in symbol_name else 0, len(symbol_name), symbol_name)
            if where not in best or order < best[where][0]:
                best[where] = (order, symbol_name, kind, site.get("end"))
    return {where: (map_row[1], map_row[2], map_row[3]) for where, map_row in best.items()}


def _by_file(defs: dict) -> dict:
    """Those declarations as `{file: [(start, name, kind, end)]}`, sorted.

    A class is reached when anything declared inside it is, and a class is
    asked about by asking about its methods, so both answers need the
    declarations of one file in line order.
    """
    collected: dict = {}
    for (holder, start), (symbol_name, kind, end) in defs.items():
        collected.setdefault(holder, []).append((start, symbol_name, kind, end))
    for map_rows in collected.values():
        map_rows.sort()
    return collected


def _members(map_doc: dict, defs: dict, by_file: dict, holder: str, symbol_name: str,
             *, start, end) -> tuple:
    """`(members, extent)`: the names one class owns, and whether it is whole.

    Two joins, because `spans` records no owner and either of them can be
    missing. The first is the dotted spelling: an `ast` walk writes
    `CheckoutPage.pay` beside `pay` for the same line, so every name in
    `spans` beginning `<class>.` and declared in this file is a member, and
    that holds whether or not the parser found where the class stops. The
    second is containment: a declaration whose line is inside the class's
    range is a member, which is what the languages read by the pattern table
    have instead of a dotted name.

    `extent` is False where the parser knew no `end` and no dotted name was
    found either. Then the class owns nothing here, the answer covers its own
    name and nothing under it, and `reaches_summary` says so: a page object
    every step drives answers "nothing" in that state, and a count that is a
    floor has to say it is one.
    """
    members, dotted = set(), f"{symbol_name}."
    for spelled, sites in (map_doc.get("spans") or {}).items():
        if not spelled.startswith(dotted):
            continue
        for site in sites or ():
            if site.get("file") != holder:
                continue
            start_section = defs.get((holder, site.get("start")))
            members.add(start_section[0] if start_section else spelled)
    if end:
        for text_line, member, _kind, _end in by_file.get(holder, ()):
            if start < text_line <= end:
                members.add(member)
    return sorted(members), bool(end or members)


def _chain(visited: dict, root: str, tree_node) -> str:
    """One hop chain, from a caller down to the name that was asked about.

    `_climb` records the node each node was found from, so the chain is read
    back off the walk rather than kept during it. The guard is the size of
    the walk: a parent chain cannot be longer than the nodes it visited, and
    a map hand-edited into a loop should not hang a reader's answer.
    """
    collected = []
    while tree_node is not None and len(collected) <= len(visited):
        holder, symbol_name = tree_node
        collected.append(f"`{_rank_graph.relative(holder, root)}:{symbol_name}`")
        tree_node = visited[tree_node][2]
    return " -> ".join(collected)


def _pytest_at(map_doc: dict, root: str) -> dict:
    """`{(file, name): rel}` for every pytest case the map names.

    `pytest_tests` is `{file: [case names]}` and those names are the
    functions themselves, so a case is a node of the call graph like any
    other and needs no join to reach it.
    """
    collected = {}
    for rel, names in (map_doc.get("pytest_tests") or {}).items():
        for symbol_name in names or ():
            collected[(os.path.join(root, rel) if root else rel, symbol_name)] = rel
    return collected


def entry_points(map_doc: dict, defs: dict | None = None) -> tuple:
    """`(nodes, counts)`: every place this map says a test starts.

    Three kinds, because a repository has more than one runner and a
    coverage-shaped answer that knows about one of them under-reports the
    rest. A behave step function is the join of two `spans` sites on one
    line. A pytest case is a name `pytest_tests` records, which is the
    function itself. For every other runner the map records case titles
    rather than function names (`js_tests` holds `describe`/`it` strings and
    `api_tests` holds paths), so there every function and class declared in
    the file counts, which reaches more than the cases do and is said out
    loud in the block that says how the count was made.
    """
    root = map_doc.get("repo") or ""
    defs = _definitions(map_doc) if defs is None else defs
    step_at, _func_at = _declaration_sites(map_doc)
    steps = sorted((holder, symbol_name)
                   for (holder, start), (symbol_name, kind, _end) in defs.items()
                   if kind == "function" and (holder, start) in step_at)
    cases = sorted(_pytest_at(map_doc, root))
    others = _paths(map_doc, _TEST_LISTS, _TEST_KEYED, _TEST_RUNNERS)
    runner = sorted((holder, entry_name) for (holder, _start), (entry_name, _k, _e)
                    in defs.items()
                    if _rank_graph.relative(holder, root) in others)
    nodes = sorted(set(steps) | set(cases) | set(runner))
    return nodes, {"steps": len(steps), "pytest": len(cases),
                   "runners": len(runner)}


REACHES_BLOCKS = (
    ("sites", "## Declared in", 15),
    ("scenarios", ("## Scenarios that reach it, by feature file (the chain "
                  "under the first scenario of each is a line of its own)"),
     45),
    ("pytest", "## pytest cases that reach it", 20),
    ("routes", "## Routes (named by the file each one is served from)", 20),
)
REACHES_NAMES = tuple(symbol_name for symbol_name, _head, _pct in REACHES_BLOCKS)
REACHES_HEADS = {symbol_name: heading for symbol_name, heading, _pct in REACHES_BLOCKS}


def reaches(map_doc: dict, symbol_name: str) -> dict:
    """Which scenarios, pytest cases and routes reach one function or class.

    The other direction of the same question `affected` asks, over the same
    walk: `affected` starts at what a change declares, this starts at one
    name, and both climb the `calls` rows callee to caller until they arrive
    at something that starts a test. No depth cap, because the question is
    whether anything reaches this at all and a cap would answer "nothing"
    for a function seven hops under a step.

    A class is asked about by name and answered by its members, found by the
    dotted spelling `spans` writes beside a method and by containment in the
    class's range. Without that join `reaches CheckoutPage` answers nothing
    at all for a page object every step drives, because constructing a class
    writes no `calls` row: the resolver places a callee by the function
    declarations it indexed and keeps class names in a table of its own.
    """
    root = map_doc.get("repo") or ""
    defs = _definitions(map_doc)
    by_file = _by_file(defs)

    sites, seeds, seen_at, partial = [], set(), set(), []
    for site in ((map_doc.get("spans") or {}).get(symbol_name) or ()):
        holder, start = site.get("file"), site.get("start")
        if (holder, start) in seen_at:
            continue
        seen_at.add((holder, start))
        rel = _rank_graph.relative(holder, root)
        kind = site.get("kind") or "name"
        # Both spellings: the identifier this site is counted under, and the
        # name the reader typed, because a `calls` row names whichever one
        # the caller wrote.
        seeds.add((holder, symbol_name))
        chosen = defs.get((holder, start))
        if chosen:
            seeds.add((holder, chosen[0]))
        members: list = []
        if kind == "class":
            members, extent = _members(map_doc, defs, by_file, holder, symbol_name, start=start,
                                       end=site.get("end"))
            for member in members:
                seeds.add((holder, member))
            if not extent:
                partial.append(rel)
        sites.append((rel, start, site.get("end"), kind, members))
    sites.sort()

    walked = _climb(map_doc, sorted(seeds), None) if seeds else {}
    steps, by_phrase = _steps_reached(map_doc, root, walked)
    map_rows, unbound = _scenarios(map_doc, root, [], by_phrase)

    # The chain under the first scenario of each feature file, found by the
    # reason written beside that scenario, which `_via` writes in both places.
    nodes = {(_rank_graph.relative(holder, root), func): (holder, func)
             for holder, func in walked}
    chains = {}
    for phrase, holder, func, hop in by_phrase.values():
        tree_node = nodes.get((holder, func))
        if tree_node is not None:
            chains[_via(phrase, holder, func, hop)] = _chain(walked, root, tree_node)
    scenarios, told = [], set()
    for rel, scenario, text_line, why in map_rows:
        chain = "" if rel in told else chains.get(why, "")
        told.add(rel)
        scenarios.append((rel, scenario, text_line, why, chain))

    cases = sorted((rel, tree_node[1], walked[tree_node][0])
                   for tree_node, rel in _pytest_at(map_doc, root).items()
                   if tree_node in walked)

    total = sum(len(file_path.get("scenarios") or ())
                for file_path in (map_doc.get("features") or {}).values())
    step_at, _func_at = _declaration_sites(map_doc)
    return {"name": symbol_name, "sites": sites, "scenarios": scenarios,
            "features": sorted({map_row[0] for map_row in scenarios}),
            "routes": _routes_reached(map_doc, {file_entry for file_entry, _n in walked}),
            "pytest": cases, "steps": steps, "unbound": unbound,
            "total_scenarios": total, "map_steps": len(step_at),
            "partial": sorted(set(partial)),
            # Declared under a root of its own, on a map whose call graph
            # never leaves the repository root. Then this answer is a fact
            # about the map and not about the tests, and it has to say so.
            "offside": bool(sites) and not crosses_roots(map_doc) and all(
                os.path.isabs(rel) for rel, _s, _e, _k, _m in sites),
            "no_edges": edge_count(map_doc) == 0}


def reaches_summary(outcome: dict, limit: int) -> str:
    """The first line of a `reaches` answer: what was found and under what."""
    symbol_name = outcome["name"]
    if not outcome["sites"]:
        return (f"no declaration of {symbol_name!r} in the map, so nothing here "
                "reaches it")
    heading = (f"`{symbol_name}` is declared in "
            f"{_plural(len(outcome['sites']), 'file')} and reached by "
            f"{len(outcome['scenarios'])} of {outcome['total_scenarios']} "
            f"scenarios, {_plural(len(outcome['features']), 'feature file')}, "
            f"{_plural(len(outcome['pytest']), 'pytest case')}, "
            f"{_plural(len(outcome['routes']), 'route')}, through "
            f"{_plural(len(outcome['steps']), 'step function')}. Walked "
            f"upward over the calls rows to any depth, {limit} characters.")
    if outcome["offside"]:
        heading += (" This name is declared under a root of its own, and no "
                 "calls row in this map names a file outside the repository "
                 "root: the call graph is extracted from the files under "
                 "--repo and from no other root, so nothing here can reach "
                 "it whatever the tests do.")
    if outcome["partial"]:
        # The count below is a floor, and saying so is the difference between
        # "no test drives this class" and "this map cannot tell you".
        heading += (" The parser did not find where this class stops and `spans`"
                 " records no method of it by name, so the walk covered the "
                 "class's own name and nothing declared inside it: the counts"
                 " above are a floor.")
    if not outcome["map_steps"]:
        heading += (" This map holds no step function at all, so no scenario "
                 "can be named here whatever the code does.")
    elif outcome["unbound"]:
        heading += (f" {outcome['unbound']} of {outcome['total_scenarios']} "
                 "scenarios hold no step this map binds to a step function.")
    if outcome["no_edges"]:
        heading += NO_EDGES
    return heading


def reaches_lines(outcome: dict, block: str) -> list:
    """One `reaches` block's rows, whole, before anything is cut."""
    if block == "sites":
        collected = []
        for rel, start, end, kind, members in outcome["sites"]:
            text_line = f"- `{rel}:{start}-{end or '?'}` {kind}"
            if kind == "class":
                # What the class owns, because that is what was walked from
                # and there is no other way for a reader to see the join.
                text_line += (", " + _plural(len(members), "member") + " walked"
                         + (": " + ", ".join(members) if members else
                            " (its extent is unknown and `spans` names none "
                            "of them)"))
            collected.append(text_line)
        return collected
    if block == "scenarios":
        collected = []
        for rel, symbol_name, text_line, why, chain in outcome["scenarios"]:
            collected.append(f"- `{rel}:{text_line}` {symbol_name}, {why}")
            if chain:
                collected.append(f"  chain: {chain}")
        return collected
    if block == "pytest":
        return [f"- `{rel}::{symbol_name}`, {_plural(hop, 'hop')}"
                for rel, symbol_name, hop in outcome["pytest"]]
    if block == "routes":
        return [f"- {route}" for route in outcome["routes"]]
    return []


UNREACHED_BLOCKS = (
    ("definitions", "## Product definitions no test reaches", 50),
    ("counted", "## How this was counted", 25),
    ("set_aside", ("## Files the map names as suite, so nothing declared in "
                  "them is counted above"), 25),
)
UNREACHED_NAMES = tuple(symbol_name for symbol_name, _head, _pct in UNREACHED_BLOCKS)
UNREACHED_HEADS = {symbol_name: heading for symbol_name, heading, _pct in UNREACHED_BLOCKS}

# How many definitions one `unreached` answer ranks and prints by default.
# The map's `rank` key holds the top 200, so past this a definition has no
# score to be ranked by and the answer would be ordering a tail by nothing.
UNREACHED_LIMIT = 200


def unreached(map_doc: dict, limit: int = UNREACHED_LIMIT) -> dict:
    """Product definitions with no call path up to anything that starts a test.

    The same walk as `affected` and `reaches`, run once and the other way
    round: from every entry point `entry_points` names down its callees, to
    exhaustion, and what that never arrives at is what no test runs. One walk
    for the whole map rather than one upward walk per definition, which is
    the same reachability read from the other end.

    Product is every indexed file the map does not name as suite (see
    `suite_files`), so a repository whose product sits under a root of its
    own and one whose product sits beside its suite are both answered from
    the keys the map already writes. A class counts as reached when anything
    declared inside its span is, because a page object is driven through its
    methods and constructing it writes no `calls` row: the resolver places a
    callee by the function declarations it indexed and keeps class names in a
    table of its own. A definition named in `ENTRY_POINTS`, and any file on a
    test path, are out: the runtime calls one and the other is scaffolding,
    and neither is what a reader means by untested product.
    """
    root = map_doc.get("repo") or ""
    limit = max(1, int(limit))
    defs = _definitions(map_doc)
    by_file = _by_file(defs)
    suite = suite_files(map_doc)

    seeds, counts = entry_points(map_doc, defs)
    walked = _climb(map_doc, seeds, None, upward=False) if seeds else {}
    matched = set(walked)

    product = {rel for rel in (_rank_graph.relative(holder, root)
                               for holder, _start in defs)
               if rel not in suite}
    # A product path that is still absolute after `relative()` is a file
    # under a root of its own: `relative` only strips the repository root, so
    # what it hands back whole came from somewhere else.
    base = {"limit": limit, "entry": counts, "entries": len(seeds),
            "product_files": len(product), "suite": sorted(suite),
            "suite_files": len(suite), "rate": _rate(map_doc), "skipped": 0,
            "crosses": crosses_roots(map_doc),
            "no_edges": edge_count(map_doc) == 0,
            "outside": sorted(rel for rel in product if os.path.isabs(rel))}
    # With no entry point there is nothing to be unreached from, and a list
    # of every definition under a head that says so would be read as the
    # coverage report it is not. The head says it and the block is empty.
    if not seeds:
        return dict(base, definitions=[], unreached=0, total=0)

    scores: dict = {}
    for map_row in map_doc.get("rank") or ():
        scores.setdefault((map_row.get("file"), map_row.get("name")),
                          map_row.get("score"))

    map_rows, total, skipped = [], 0, 0
    for (holder, start), (symbol_name, kind, end) in defs.items():
        rel = _rank_graph.relative(holder, root)
        if rel in suite:
            continue
        if symbol_name in ENTRY_POINTS or _is_test_path(rel):
            skipped += 1
            continue
        total += 1
        if (holder, symbol_name) in matched:
            continue
        if kind == "class" and any(
                (holder, member) in matched
                for member in _members(map_doc, defs, by_file, holder, symbol_name, start=start,
                                       end=end)[0]):
            continue
        map_rows.append((rel, start, symbol_name, kind, scores.get((holder, symbol_name))))

    # Grouped by file, and the files ordered by the best rank in each, so a
    # reader works down from the file the repository is most built around.
    # An unranked definition sorts below every ranked one: the map's `rank`
    # holds 200 names and past that there is no score to order by.
    def order(map_row):
        score = map_row[4]
        return (-(score if score is not None else -1.0), map_row[1], map_row[2])

    best: dict = {}
    for map_row in map_rows:
        keep = order(map_row)[0]
        best[map_row[0]] = min(best.get(map_row[0], keep), keep)
    map_rows.sort(key=lambda map_row: (best[map_row[0]], map_row[0], *order(map_row)))
    return dict(base, definitions=map_rows[:limit], unreached=len(map_rows),
                total=total, skipped=skipped)


def unreached_summary(outcome: dict) -> str:
    """The first line of an `unreached` answer, with what it cannot know.

    The resolution rate is in it because the whole answer turns on it: a
    graph that placed half its callee names calls half the product unreached
    whatever the suite covers, and a list of names under a head that does not
    say so reads as a coverage report. Everything else about how the count
    was made is a row of the block below, where it can be cut without taking
    the caveat with it.
    """
    gap = ("" if outcome["crosses"] or not outcome["outside"] else
           " No calls row names a file outside the repository root, so this "
           "walk never crosses into the product checked out beside the suite"
           f" ({_plural(len(outcome['outside']), 'file')}) and every name in "
           "it is below.")
    # Beside the rate rather than after the gap: the rate is the caveat this
    # line exists to carry, and an empty graph is the extreme case of it. A
    # map can read 100 percent resolved and hold no edge, which is the one
    # combination where the rate alone reassures a reader wrongly.
    rate = outcome["rate"] + (NO_EDGES if outcome["no_edges"] else "")
    if not outcome["entries"]:
        return ("This map names no step function and no test case, so there "
                "is nothing to reach from and nothing here can be called "
                "unreached. " + rate + gap)
    if not outcome["total"]:
        return ("Every file with a declaration is one this map names as "
                "suite, so there is no product side here to be unreached. "
                + rate + gap)
    one = outcome["unreached"] == 1
    return (f"Unreached: {outcome['unreached']} of {outcome['total']} product "
            f"definitions {'has' if one else 'have'} no path up to a test. "
            + rate
            + " A name below can be one the walk could not place rather "
              "than one nothing tests." + gap)


def unreached_lines(outcome: dict, block: str) -> list:
    """One `unreached` block's rows, whole, before anything is cut."""
    if block == "definitions":
        skipped = []
        for rel, text_line, symbol_name, kind, score in outcome["definitions"]:
            rank = "unranked" if score is None else f"rank {score:.9f}"
            skipped.append(f"- `{rel}:{text_line}` {symbol_name} ({kind}), {rank}")
        return skipped
    if block == "set_aside":
        return [f"- `{rel}`" for rel in outcome["suite"]]
    if block != "counted":
        return []
    map_entry = outcome["entry"]
    skipped = [(f"- entry points: {_plural(map_entry['steps'], 'step function')}, "
           f"{_plural(map_entry['pytest'], 'pytest case')}, "
           f"{_plural(map_entry['runners'], 'declaration')} in the files another "
           "runner holds its cases in (the map records those cases by title "
           "rather than by function, so every declaration in them counts)"),
           ("- product: every file with a declaration the map does not name "
           f"as suite, {outcome['product_files']} of "
           f"{outcome['product_files'] + outcome['suite_files']}, and the "
           "precision of that split is the precision of the map's own suite "
           "heuristics"),
           ("- kinds counted: function and class; a const bound to an arrow "
           "function is recorded as a constant and is not one of them, "
           "because nothing in the map says which constants are callable"),
           ("- a class counts as reached when anything declared inside its "
           "span is, found by the dotted name `spans` writes beside a method "
           "and by containment in the class's range"),
           "- not counted: a definition named "
           + " or ".join((", ".join(ENTRY_POINTS[:-1]), ENTRY_POINTS[-1]))
           + f", and any file on a test path ({outcome.get('skipped', 0)} "
             "left out this way)",
           (f"- ranked by the map's own rank, showing "
           f"{len(outcome['definitions'])} of {outcome['unreached']}")]
    if not outcome["crosses"] and outcome["outside"]:
        skipped.append("- the call graph is extracted from the files under the "
                   "repository root and from no other root, so no edge "
                   "crosses into a product checked out beside the suite")
    return skipped
