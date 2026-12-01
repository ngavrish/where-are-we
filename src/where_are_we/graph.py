
import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable

from where_are_we import source
from where_are_we._mapper import rank as _rank_graph

MAP_NAME = "framework_map.json"

DEFAULT_DEPTH = 6
MAX_DEPTH = 12

_STEP_LINE = re.compile(r"\s*(?:Given|When|Then|And|But)\s+(.+)$")
_QUOTED = re.compile(r'"[^"]*"')
_PLACEHOLDER = re.compile(r"\{[^}]*\}")
PHRASE_HEAD = 40

_ROUTE_FILE = re.compile(r"\(([^()]+)\)\s*$")

_OUTLINE_SLOT = re.compile(r"<[^>]*>")

REDACTED = "[redacted]"

NAME_ARGS = 200


FILES_NAMED = 3


def load(map_dir: str) -> dict:
    try:
        with open(os.path.join(map_dir, MAP_NAME), encoding="utf-8") as handle:
            return json.load(handle) or {}
    except (OSError, ValueError):
        return {}


def changed_files(repo: str, ref: str = "HEAD") -> tuple:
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
    subject = str(map_row.get("subject") or "")
    if map_row.get("edge") == "calls":
        return subject.rpartition(":")[0]
    return subject


def _normalise(phrase: str) -> str:
    return _PLACEHOLDER.sub("", phrase or "").strip().lower()


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _climb(map_doc: dict, seeds, depth=None, *, upward: bool = True,
           goal=None) -> dict:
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
    bases = {os.path.basename(file_path) for file_path in reached_files}
    collected = []
    for route in map_doc.get("routes_served") or ():
        matched = _ROUTE_FILE.search(str(route))
        if matched and matched.group(1) in bases:
            collected.append(str(route))
    return collected


def _steps_reached(map_doc: dict, root: str, visited: dict) -> tuple:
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
                map_rows.append((rel, symbol_name, text_line, "the feature file itself changed"))
            elif hits:
                hop, _offset, phrase, holder, func = min(hits)
                map_rows.append((rel, symbol_name, text_line, _via(phrase, holder, func, hop)))
    map_rows.sort(key=lambda map_row: (map_row[0], map_row[2], map_row[1]))
    return map_rows, unbound


def _via(phrase: str, holder: str, func: str, hop: int) -> str:
    return f"via `{phrase}` in `{holder}:{func}`, {_plural(hop, 'hop')}"


def _binds(known: list, body_text: list, text_line: int, end: int) -> bool:
    for content in body_text[text_line:end]:
        step = _STEP_LINE.match(content)
        if not step:
            continue
        low = _QUOTED.sub("", step.group(1)).strip().lower()
        if any(lookup_key in low for lookup_key in known):
            return True
    return False


def edge_count(map_doc: dict) -> int:
    stats = map_doc.get("call_graph_stats") or {}
    return sum(int((map_row or {}).get("edges") or 0) for map_row in stats.values())


NO_EDGES = (" There are no call graph edges in this map, so every walk here "
            "stops where it starts: what is missing is the graph, not the "
            "tests.")


def summary(outcome: dict, limit: int) -> str:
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
        heading += (f" No xrefs row names {left} of the files given, so this "
                 f"answer says nothing about {'it' if left == 1 else 'them'}.")
    kept = len(outcome["uncalled"])
    if kept:
        heading += (f" No calls row lands on {kept} of the files given, so this "
                 "map does not know what calls "
                 f"{'it' if kept == 1 else 'them'}: either nothing does, or a "
                 "caller the resolver could not place. " + outcome["rate"])
    if outcome["no_edges"]:
        heading += NO_EDGES
    return heading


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

FORMATS = ("behave", "pytest")


def selectors(outcome: dict, fmt: str) -> list:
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
    if block in _CODE_SPAN_BLOCKS:
        return [f"- `{rel}`" for rel in outcome[block]]
    return _BLOCK_LINES.get(block, lambda _outcome: [])(outcome)


def format_head(outcome: dict, block: str) -> str:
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
    by_file: dict = {}
    for rel, symbol_name, _line, _why in outcome["scenarios"]:
        names = by_file.setdefault(rel, [])
        if symbol_name not in names:
            names.append(symbol_name)
    return {rel: sorted(by_file[rel]) for rel in sorted(by_file)}


def _combined(outcome: dict) -> bool:
    return sum(len(names) for names in _behave_names(outcome).values()) > NAME_ARGS


def _name_pattern(*names: str) -> str:
    inner = "|".join(_OUTLINE_SLOT.sub(".*", re.escape(symbol_name)) for symbol_name in names)
    return "^" + (inner if len(names) == 1 else f"({inner})") + "( -- @|$)"


HOW_COUNTED = "## How this was counted"


def _edge_files(map_row: dict) -> list:
    settled = map_row.get("file")
    if settled:
        return [settled]
    return sorted(str(candidate) for candidate in (map_row.get("candidates") or ()))


def _file_named(path: str, root: str, hint: str) -> bool:
    rel = _rank_graph.relative(path, root)
    want = hint.replace(os.sep, "/").lstrip("./")
    return bool(want) and (rel == want or rel.endswith("/" + want)
                           or os.path.basename(rel) == want)


def _graph_nodes(map_doc: dict) -> dict:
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

    visited = _climb(map_doc, starts, depth, upward=False, goal=set(targets))

    collected["reached"] = len(visited) - len(starts)
    landed = sorted(node_count for node_count in visited if node_count in goal and visited[node_count][2] is not None)
    matched = landed[0] if landed else None
    if matched is None:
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


PATH_BLOCKS = (("path", 55), ("nearest", 25), ("counted", 20))
PATH_NAMES = tuple(symbol_name for symbol_name, _pct in PATH_BLOCKS)


def path_head(outcome: dict, block: str) -> str:
    if block == "path":
        return "## The chain, one hop per line, with how each edge was resolved"
    if block == "counted":
        return HOW_COUNTED
    hop = outcome["nearest"][0][2] if outcome["nearest"] else 0
    if not hop:
        return "## Where the walk stopped: the start, which calls nothing here"
    return f"## Where the walk stopped: the names it reached at hop {hop}"


def path_summary(outcome: dict, limit: int) -> str:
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
        return (f"No path from `{outcome['a']}` to `{outcome['b']}`: nothing "
                f"`{outcome['a_name']}` calls is in this graph, so the walk "
                f"had nowhere to go from it. {room}")
    return (f"No path from `{outcome['a']}` to `{outcome['b']}` within "
            f"{_plural(outcome['depth'], 'hop')}. "
            f"{_plural(outcome['reached'], 'name')} reached; where the walk "
            f"stopped is below. {rule} Depth {outcome['depth']}, {room}")


def path_lines(outcome: dict, block: str) -> list:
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


def _end_reason(map_doc: dict, site: dict) -> str:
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
    after = body_text[end] if end < len(body_text) else None
    collected["anchor"] = [("start", start, body_text[start - 1] if start <= len(body_text)
                      else None),
                     ("end", end, body_text[end - 1] if end <= len(body_text) else None),
                     ("after", end + 1, after)]
    collected["redacted"] = sum(1 for source_line in collected["text"] if REDACTED in source_line) + sum(
        1 for _label, _n, text_line in collected["anchor"] if text_line and REDACTED in text_line)
    return collected


RANGE_BLOCKS = (("sites", 20), ("text", 45), ("anchor", 20), ("counted", 15))
RANGE_NAMES = tuple(symbol_name for symbol_name, _pct in RANGE_BLOCKS)


def range_head(outcome: dict, block: str) -> str:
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


CALLABLE_KINDS = ("class", "function")


DEAD_EXCLUDED = (
    ("a dunder the language itself calls (`__init__` and every other "
    "`__name__`)"),
    "`main`",
    "a name starting with `test`, and every case `pytest_tests` records",
    "a step function, which behave calls off a phrase in a feature file",
    "a definition in a file a `routes_served` row is served from",
    "a definition in a file `entry_points` names as a launch script",
)

DEAD_LIMIT = 40
HOT_LIMIT = 40

_CAPPED_LINES = 5


def _called(map_doc: dict) -> set:
    collected = set()
    for map_row in map_doc.get("xrefs") or []:
        if map_row.get("edge") != "calls":
            continue
        for file in _edge_files(map_row):
            collected.add((file, str(map_row.get("object") or "")))
    return collected


def _call_suffixes(map_doc: dict) -> set:
    collected = set()
    for map_row in map_doc.get("xrefs") or []:
        if map_row.get("edge") != "calls":
            continue
        for file in [_subject_file(map_row), *_edge_files(map_row)]:
            collected.add(os.path.splitext(str(file))[1].lower())
    collected.discard("")
    return collected


def _excluded_files(map_doc: dict, root: str) -> tuple:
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
    return (" " in symbol_name, -len(symbol_name), symbol_name)


def _entry_name(symbol_name: str) -> bool:
    bare = symbol_name.rpartition(".")[2]
    return (bare == "main" or bare.startswith("test")
            or (bare.startswith("__") and bare.endswith("__")))


def dead(map_doc: dict, limit: int = DEAD_LIMIT) -> dict:
    root = map_doc.get("repo") or ""
    limit = max(1, int(limit))
    called = _called(map_doc)
    step_at, _func_at = _declaration_sites(map_doc)
    skip_files, guessed = _excluded_files(map_doc, root)
    cases = {symbol_name for names in (map_doc.get("pytest_tests") or {}).values()
             for symbol_name in names or ()}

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
    if block == "counted":
        return HOW_COUNTED
    return "## Definitions with no incoming call row, by file, in path order"


def dead_summary(outcome: dict, limit: int) -> str:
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
    if block == "counted":
        if not outcome["graph"]:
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
    if block == "counted":
        return HOW_COUNTED
    return "## Rank score times commits, highest first"


def hot_summary(outcome: dict, limit: int) -> str:
    return (f"The top {len(outcome['rows'])} of {outcome['held']} ranked "
            f"definitions by rank score times commits, both numbers shown. "
            f"Churn covers the {_plural(outcome['churned'], 'busiest file')} "
            f"only, so anything outside them counts 1. {limit} characters.")


def hot_lines(outcome: dict, block: str) -> list:
    def count(number: int) -> str:
        if outcome["capped"] and number >= _CAPPED_LINES:
            return f"{number}+ commits"
        return f"{number} commit{'' if number == 1 else 's'}"

    if block == "counted":
        map_rows = [("- the score is the map's own `rank`, which holds the top "
                f"{outcome['held'] + outcome['skipped']} definitions of this "
                "repository, so this ranks within those")]
        if outcome["capped"]:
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


ENTRY_POINTS = ("main", "__main__", "__init__")

_TEST_DIRS = ("tests/", "test/", "spec/", "specs/")
_TEST_NAMES = ("conftest.py",)


def _is_test_path(rel: str) -> bool:
    here = rel.replace(os.sep, "/")
    base = here.rpartition("/")[2]
    if base in _TEST_NAMES or base.startswith("test_"):
        return True
    stem = base.rpartition(".")[0] or base
    if stem.endswith(("_test", "_spec", ".test", ".spec", "Test", "Spec")):
        return True
    return any(here.startswith(dir_name) or f"/{dir_name}" in here for dir_name in _TEST_DIRS)


_SUITE_LISTS = ("page_objects", "drivers", "behave_environment_files",
                "api_tests")
_SUITE_KEYED = ("features", "steps", "pytest_tests", "js_tests", "fixtures",
                "perf_suites", "helpers")
_SUITE_RUNNERS = ("other_suites", "more_suites")

_TEST_LISTS = ("api_tests",)
_TEST_KEYED = ("js_tests", "perf_suites")
_TEST_RUNNERS = _SUITE_RUNNERS


def _paths(map_doc: dict, lists: tuple, keyed: tuple, runners: tuple) -> set:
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
    return _paths(map_doc, _SUITE_LISTS, _SUITE_KEYED, _SUITE_RUNNERS)


def resolution(map_doc: dict) -> tuple:
    stats = map_doc.get("call_graph_stats") or {}
    sites = sum(int((row_cells or {}).get("sites") or 0) for row_cells in stats.values())
    resolved = sum(int((map_row or {}).get("resolved") or 0)
                   for map_row in stats.values())
    return resolved, sites


def _rate(map_doc: dict) -> str:
    resolved, sites = resolution(map_doc)
    if not sites:
        return "This map records no call graph statistics."
    return (f"The graph resolved {resolved} of {sites} callee names "
            f"({round(100 * resolved / sites)} percent).")


def crosses_roots(map_doc: dict) -> bool:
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
    collected: dict = {}
    for (holder, start), (symbol_name, kind, end) in defs.items():
        collected.setdefault(holder, []).append((start, symbol_name, kind, end))
    for map_rows in collected.values():
        map_rows.sort()
    return collected


def _members(map_doc: dict, defs: dict, by_file: dict, holder: str, symbol_name: str,
             *, start, end) -> tuple:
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
    collected = []
    while tree_node is not None and len(collected) <= len(visited):
        holder, symbol_name = tree_node
        collected.append(f"`{_rank_graph.relative(holder, root)}:{symbol_name}`")
        tree_node = visited[tree_node][2]
    return " -> ".join(collected)


def _pytest_at(map_doc: dict, root: str) -> dict:
    collected = {}
    for rel, names in (map_doc.get("pytest_tests") or {}).items():
        for symbol_name in names or ():
            collected[(os.path.join(root, rel) if root else rel, symbol_name)] = rel
    return collected


def entry_points(map_doc: dict, defs: dict | None = None) -> tuple:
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
            "offside": bool(sites) and not crosses_roots(map_doc) and all(
                os.path.isabs(rel) for rel, _s, _e, _k, _m in sites),
            "no_edges": edge_count(map_doc) == 0}


def reaches_summary(outcome: dict, limit: int) -> str:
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
    if block == "sites":
        collected = []
        for rel, start, end, kind, members in outcome["sites"]:
            text_line = f"- `{rel}:{start}-{end or '?'}` {kind}"
            if kind == "class":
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

UNREACHED_LIMIT = 200


def unreached(map_doc: dict, limit: int = UNREACHED_LIMIT) -> dict:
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
    base = {"limit": limit, "entry": counts, "entries": len(seeds),
            "product_files": len(product), "suite": sorted(suite),
            "suite_files": len(suite), "rate": _rate(map_doc), "skipped": 0,
            "crosses": crosses_roots(map_doc),
            "no_edges": edge_count(map_doc) == 0,
            "outside": sorted(rel for rel in product if os.path.isabs(rel))}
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
    gap = ("" if outcome["crosses"] or not outcome["outside"] else
           " No calls row names a file outside the repository root, so this "
           "walk never crosses into the product checked out beside the suite"
           f" ({_plural(len(outcome['outside']), 'file')}) and every name in "
           "it is below.")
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
