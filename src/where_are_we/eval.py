"""Does the budget lose answers? Measured, not asserted.

`ask()` cuts every answer to a byte budget, and a cut is a claim: that what
was dropped was worth less than what was kept. This module tests the weaker
and more important half of that claim, which is that nothing is lost for
good. It generates questions from the map itself, takes `ask(words, 10**9)`
as the reference (every row the map holds for those words), then for each
budget compares two numbers: how many of those rows the first answer holds
on its own, and how many the first answer plus its `more` handles holds
between them. The second number should be 1.0 at every budget; anything less
is a defect in `more`, and the exit code says so.

There is no model in the deterministic half. It reads the same map files the
tools read and calls the same functions, so it runs in CI in a second and
its numbers can go into the README without a caveat about sampling.

`--agent` is the other half, and it does call a model: the same questions
asked two ways, once with the map tools and once with grep and read over the
repository, scored against answers taken out of `framework_map.json`. That
one needs `ANTHROPIC_API_KEY` and the optional `eval-agent` extra, is not run
in CI, and costs real money, so it refuses rather than guesses when either
is missing.
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import re
import sys
from typing import TYPE_CHECKING

from where_are_we import ask as _ask
from where_are_we import mapper as _mapper
from where_are_we import mcp as _mcp

if TYPE_CHECKING:
    from collections.abc import Callable

try:
    import anthropic
except ImportError:
    ANTHROPIC_AVAILABLE = False
else:
    ANTHROPIC_AVAILABLE = True

# Three names the facade holds but does not publish, taken from the modules
# that define them: the optional tree-sitter parser factory, and the bounded
# reader every other pass over a tree reads through, with its cap.
from where_are_we._mapper.declare import _tree_sitter
from where_are_we._mapper.walk import AST_LIMIT, _slurp

# Read once, at import, like every other knob this project reads: the check
# happens under --agent, but where the value comes from is one named place.
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

_ANSWER_BUDGET = 12000
_HIT_BUDGET = 40


# A handle as it appears in a tail line: `… 37 more matching rows
# (more:rows:steps-that-overlap:invoice:12)`. The brackets are optional
# because the "more sections match" note ends in a bare handle, and the
# payload stops at the first bracket or space so a tail that carries two
# notes on one line yields two handles rather than one long one.
_HANDLE = re.compile(r"\(?(more:[a-z]+:[^)\s]+)\)?")

# `unmatched` handles are the rows of a section that do *not* mention the
# words. The reference answer never holds those rows, so following them
# could only add rows outside the set being measured, at the cost of a
# `more` call per section. Every other kind is chased.
#
# A tail that reports both counts ("… 37 more matching rows; 210 rows in
# this section do not mention these words (more:rows:...)") carries the
# `rows` handle only: the `unmatched` one is the same payload with the kind
# swapped, so it is derived rather than printed, and there is nothing extra
# for the parser to find. An `unmatched` handle appears on its own only when
# a section has no unshown matching rows left to offer, and that one is
# skipped here.
_SKIP_KINDS = ("unmatched",)

# A directory head written by `_group_dirs` (`- ``app/```) and the rows
# printed under it. Rendering only: the row set is compared with full paths
# put back, or the same row would look different at two budgets purely
# because a neighbour did or did not fit beside it.
_DIR_HEAD = re.compile(r"^- `([^`]*/)`$")

_STOPWORDS = frozenset((
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has",
    "here", "in", "is", "it", "its", "of", "on", "or", "that", "the", "then",
    "they", "this", "to", "was", "were", "when", "which", "with", "you",
))


HANDLE_COLONS = 2
HITS_LIMIT = 80


def handles_available() -> bool:
    """Whether this build has the `more` tool.

    `eval.py` was written beside `more` and merged after it, so it has to
    work on a tree that does not have it yet: without `more` there is no
    recall-with-handles to report, and the run says so rather than printing
    a column of zeros that reads like a failure.
    """
    return hasattr(_ask, "more")


def ordered_rows(answer: str) -> list:
    """Every map row in an answer, in the order the answer printed them,
    with the directory grouping undone and repeats dropped.

    A row is a `- ` line. Heads (`## ...`), tails (`… ...`), bold subheads
    and the "(also matched: ...)" note are not rows and are dropped: they
    are the answer talking about itself, not content the map holds.

    The order matters for one column: `ask` ranks what it shows, so the
    first rows of the unbudgeted answer are the ones a reader was most
    likely after, and `top5_recall` asks whether those in particular
    survived the cut.
    """
    collected, visited, directory = [], set(), None

    def add(map_row):
        if map_row not in visited:
            visited.add(map_row)
            collected.append(map_row)

    for text_line in answer.splitlines():
        if not text_line.strip():
            continue
        if text_line.startswith("  - `") and directory is not None:
            add("- `" + directory + text_line[len("  - `"):])
            continue
        heading = _DIR_HEAD.match(text_line)
        if heading:
            directory = heading.group(1)
            continue
        directory = None
        if text_line.startswith("- "):
            add(text_line)
    return collected


def row_set(answer: str) -> set:
    """`ordered_rows` as a set, for the callers that only ask what is in it."""
    return set(ordered_rows(answer))


def handles(answer: str) -> list:
    """Every `more:` handle in an answer, in order, deduplicated."""
    return list(dict.fromkeys(_HANDLE.findall(answer)))


def _chaseable(handle: str) -> bool:
    kind = handle.split(":", 2)[1] if handle.count(":") >= HANDLE_COLONS else ""
    return kind not in _SKIP_KINDS


# ---------------------------------------------------------------- questions


def _distinctive(phrase: str, frequency: collections.Counter) -> str:
    """The word of a step phrase that separates it from the others.

    Rarest across every phrase in the map wins, then longest, then
    alphabetical, so the answer is the same on every run. "pay step 17"
    gives "17" (one phrase has it) rather than "pay" (forty do), and a
    phrase whose every word is common falls back to its longest word.
    Words shorter than two characters are skipped because `ask()` drops
    them from a question anyway.
    """
    words = [word for word in re.split(r"[^A-Za-z0-9_]+", phrase.lower())
             if len(word) > 1 and word not in _STOPWORDS]
    if not words:
        return ""
    return min(words, key=lambda word_text: (frequency[word_text], -len(word_text), word_text))


def _longest_word(heading: str) -> str:
    """The longest word of a section heading, skipping the small words that
    carry no subject.

    "## Step definitions" gives "definitions", "## Routes served" gives
    "served". Later words win ties, because an English heading puts the
    thing it is about last. It is the longest word and nothing cleverer:
    no part of speech is known here, so calling it the heading's noun would
    claim more than the code does.
    """
    words = [word for word in re.split(r"[^A-Za-z0-9_]+", heading[2:].lower())
             if len(word) > 1 and word not in _STOPWORDS]
    if not words:
        return ""
    best = ""
    for word in words:
        if len(word) >= len(best):
            best = word
    return best


KINDS = ("name", "step", "heading")


def question_pool(out_dir: str) -> dict:
    """Every question the map can ask itself, sorted, by where it came from.

    Three sources, as the brief names them: every declared name, every step
    phrase's distinctive word, and the longest word of every section
    heading. Sorted rather than left in map order so a seed picks the same
    sample whatever order the map happened to write its indexes in.

    A word that two sources produce is kept once, under the first source in
    `KINDS` that produced it, so the per-kind counts add up to the pool and
    the same question is never asked twice under two names.
    """
    map_path = os.path.join(out_dir, "framework_map.md")
    try:
        with open(os.path.join(out_dir, "framework_map.json"), encoding="utf-8") as handle:
            map_doc = json.load(handle) or {}
    except (OSError, ValueError):
        map_doc = {}

    pool = {kind: set() for kind in KINDS}
    visited = set()

    def add(kind, word):
        if word not in visited:
            visited.add(word)
            pool[kind].add(word)

    for raw_name in (map_doc.get("definitions") or {}):
        symbol_name = str(raw_name).strip()
        if len(symbol_name) > 1:
            add("name", symbol_name)

    phrases = []
    for entry_value in (map_doc.get("steps") or {}).values():
        if isinstance(entry_value, list):
            phrases += [str(path_item) for path_item in entry_value]
    frequency = collections.Counter()
    for phrase in phrases:
        for word_text in set(re.split(r"[^A-Za-z0-9_]+", phrase.lower())):
            if len(word_text) > 1:
                frequency[word_text] += 1
    for phrase in phrases:
        word = _distinctive(phrase, frequency)
        if word:
            add("step", word)

    try:
        for heading in _ask.map_heads(map_path):
            word = _longest_word(heading)
            if word:
                add("heading", word)
    except OSError:
        pass

    return {kind: sorted(words) for kind, words in pool.items()}


def _shuffled(item_list: list, seed: int) -> list:
    """`items` in one seed's order. Callers walk this until they have as
    many usable questions as they wanted, so the order is the sample: a
    question dropped for matching nothing does not shift the rest."""
    return sorted(item_list, key=lambda shuffled_item: hashlib.sha256(f"{seed}:{shuffled_item!r}".encode()).digest())


# ------------------------------------------------------------ deterministic


def _chase(map_path: str, answer: str, budget: int, max_calls: int) -> tuple:
    """Every row reachable from an answer's handles, and how many calls it
    took. Follows handles the replies carry too, until none is left."""
    pending = [heading for heading in handles(answer) if _chaseable(heading)]
    visited = set(pending)
    matches, calls = set(), 0
    while pending and calls < max_calls:
        handle = pending.pop(0)
        calls += 1
        reply = _ask.more(map_path, handle, budget)
        matches |= row_set(reply)
        for following in handles(reply):
            if following not in visited and _chaseable(following):
                visited.add(following)
                pending.append(following)
    return matches, calls, bool(pending)


# One question is asked at the reference limit and once per budget, and a
# run that repeats a budget, or asks at a budget the reference limit already
# covered, would otherwise read and rank the whole map again for an answer it
# already has. Keyed on what the answer depends on and nothing else.
_ANSWERS: dict = {}


def answer_for(map_path: str, words: str, budget: int,
               tool: str = "ask") -> str:
    """The tool under test, through a memo keyed on (map, words, budget, tool).

    `ask` and `context` are budgeted the same way and cut by the same rules,
    so the same recall measurement answers for both: the reference is the
    tool's own answer at a budget nothing could exceed, and the arms are the
    tool at each budget plus everything its handles return.
    """
    lookup_key = (map_path, words, budget, tool)
    if lookup_key not in _ANSWERS:
        _ANSWERS[lookup_key] = (_ask.context(map_path, words, budget)
                         if tool == "context"
                         else _ask.ask(map_path, words, budget))
    return _ANSWERS[lookup_key]


def _pick(map_path: str, pools: dict, number: int, seed: int,
          tool: str = "ask") -> tuple:
    """`n` questions that actually match something, balanced across the
    sources that have anything.

    Up to a third of the run from each kind first, then the rest filled from
    whatever is left over, so a map with two thousand declared names and
    thirty headings does not answer for the headings with two questions. A
    question the map cannot answer at any budget measures nothing about the
    budget: it is counted, not scored, and the walk carries on.
    """
    quota = max(1, -(-number // 3))
    asked, references, per_kind, leftovers, skipped = [], {}, collections.Counter(), [], 0

    def take(word):
        reference = ordered_rows(answer_for(map_path, word, 10 ** 9, tool))
        if not reference:
            return False
        asked.append(word)
        references[word] = reference
        return True

    for kind in KINDS:
        for word in _shuffled(pools.get(kind) or [], seed):
            if len(asked) >= number or per_kind[kind] >= quota:
                leftovers.append((kind, word))
                continue
            if take(word):
                per_kind[kind] += 1
            else:
                skipped += 1
    for kind, word in _shuffled(leftovers, seed):
        if len(asked) >= number:
            break
        if take(word):
            per_kind[kind] += 1
        else:
            skipped += 1
    return asked, references, per_kind, skipped


def evaluate(out_dir: str, number: int, budgets: list, seed: int,
             max_calls: int = 400, *, tool: str = "ask") -> dict:
    """The deterministic report: per budget, what the first answer holds and
    what the first answer plus its handles holds, against the whole answer.

    `tool` is which budgeted answer is measured: `ask`, or `context`, which
    composes five of them and cuts each block by the same rules. The
    questions differ with it. `ask` takes words and is asked the map's own
    three sources; `context` takes a name, so it is asked the declared names
    and nothing else - a section heading's longest word is not a name, and
    measuring `context` on one would measure the four empty blocks it would
    have.
    """
    map_path = os.path.join(out_dir, "framework_map.md")
    have = handles_available()
    pools = question_pool(out_dir)
    if tool == "context":
        pools = {kind: (words if kind == "name" else [])
                 for kind, words in pools.items()}
    asked, references, per_kind, skipped = _pick(map_path, pools, number, seed, tool)

    report = {
        "map": out_dir,
        "tool": tool,
        "seed": seed,
        "pool": sum(len(entry_value) for entry_value in pools.values()),
        "pool_by_kind": {kind: len(pools.get(kind) or []) for kind in KINDS},
        "questions": len(asked),
        "questions_by_kind": {kind: per_kind[kind] for kind in KINDS},
        "skipped_no_rows": skipped,
        "handles": have,
        "budgets": [],
        "losses": [],
    }

    for budget in budgets:
        first_recalls, full_recalls, sizes, top5 = [], [], [], []
        pooled_hit, pooled_total = 0, 0
        worst_calls, truncated = 0, 0
        oversize_total, oversize_by_question = 0, {}
        for word in asked:
            reference = references[word]
            wanted = set(reference)
            answer = answer_for(map_path, word, budget, tool)
            sizes.append(len(answer))
            shown = row_set(answer)
            first = shown & wanted
            # Over-budget rows count here. A row longer than the whole
            # budget is a real thing the reader asked for and did not get,
            # and hiding it would flatter the budget.
            first_recalls.append(len(first) / len(wanted))
            # Macro above, micro here: the mean of per question recalls
            # weights a question with two rows the same as one with three
            # hundred, and the ratio of all rows shown to all rows there is
            # weights by size. They answer different questions and both are
            # reported rather than one being called the recall.
            pooled_hit += len(first)
            pooled_total += len(wanted)
            heading = reference[:5]
            top5.append(sum(1 for row_cells in heading if row_cells in shown) / len(heading))
            # A row longer than the budget cannot be printed at that budget
            # by anything: not the first answer, and not `more`, which
            # reports it rather than skipping it. Measured on the suite
            # fixture, one 446 character row does this at budget 350. It is
            # counted and named here, and left out of the recall the exit
            # code asserts, which is about rows a handle could have returned.
            oversize = {map_row for map_row in wanted if len(map_row) > budget}
            if oversize:
                oversize_total += len(oversize)
                oversize_by_question[word] = len(oversize)
            if not have:
                continue
            matches, calls, unfinished = _chase(map_path, answer, budget, max_calls)
            worst_calls = max(worst_calls, calls)
            truncated += 1 if unfinished else 0
            full = first | (matches & wanted)
            fits = wanted - oversize
            if not fits:
                continue  # nothing at this budget could have come back
            recall = len(full & fits) / len(fits)
            full_recalls.append(recall)
            if recall < 1.0:
                report["losses"].append({
                    "budget": budget, "words": word,
                    "recall": round(recall, 4),
                    "missing": len(fits) - len(full & fits),
                    "reference_rows": len(wanted),
                    "rows_that_fit": len(fits),
                    "rows_over_budget": len(oversize),
                })
        report["budgets"].append({
            "budget": budget,
            "questions": len(asked),
            "first_answer_recall": round(_mean(first_recalls), 4),
            "pooled_recall": round(pooled_hit / pooled_total, 4) if pooled_total else 0.0,
            "top5_recall": round(_mean(top5), 4),
            "recall_with_handles": (round(_mean(full_recalls), 4) if have else None),
            "rows_over_budget": oversize_total,
            "rows_over_budget_by_question": dict(sorted(oversize_by_question.items())),
            "mean_bytes": round(_mean(sizes), 1),
            "max_more_calls": worst_calls if have else None,
            "chains_cut_short": truncated if have else None,
        })
    return report


def _mean(value_list: list) -> float:
    return (sum(value_list) / len(value_list)) if value_list else 0.0


_COLUMNS = ("budget", "questions", "first_answer_recall", "pooled_recall",
            "top5_recall", "recall_with_handles", "rows_over_budget",
            "mean_bytes")


def print_table(report: dict) -> None:
    rows_out = [{candidate: ("-" if map_row.get(candidate) is None else map_row.get(candidate)) for candidate in _COLUMNS}
                for map_row in report["budgets"]]
    widths = {candidate: len(candidate) for candidate in _COLUMNS}
    for map_row in rows_out:
        for candidate in _COLUMNS:
            widths[candidate] = max(widths[candidate], len(str(map_row[candidate])))
    print("  ".join(candidate.rjust(widths[candidate]) for candidate in _COLUMNS))
    for map_row in rows_out:
        print("  ".join(str(map_row[candidate]).rjust(widths[candidate]) for candidate in _COLUMNS))
    by_kind = ", ".join(f"{kind} {report['questions_by_kind'][kind]}"
                        f"/{report['pool_by_kind'][kind]}" for kind in KINDS)
    print(f"map: {report['map']}  tool: {report.get('tool', 'ask')}  "
          f"questions: {report['questions']} "
          f"of {report['pool']} in the pool ({by_kind})  seed: {report['seed']}")
    if not report["handles"]:
        print("handles: not available in this build")


# -------------------------------------------------------------- call graphs


# The three language groups `build()` counts call sites for, in the order a
# reader wants to read them, and the grammar `--graph` parses each extension
# with when tree-sitter is installed. `python` has no second opinion here: the
# map already resolves Python by AST, so a parse would be the same parse.
GRAPH_LANGS = ("python", "ts_js", "go")
_GRAMMAR_BY_EXT = {".ts": "typescript", ".tsx": "tsx", ".js": "javascript",
                   ".jsx": "javascript", ".go": "go"}
_GROUP_BY_EXT = {".ts": "ts_js", ".tsx": "ts_js", ".js": "ts_js",
                 ".jsx": "ts_js", ".go": "go"}
# A function, as each grammar spells one. `variable_declarator` is handled
# separately: `const pay = () => {}` declares the name on the declarator and
# the body on its value.
_FUNC_NODES = {"function_declaration", "method_definition", "method_declaration",
               "function_definition"}
_LAMBDA_NODES = {"arrow_function", "function", "function_expression",
                 "func_literal"}


def _rate(piece: int, whole: int) -> float:
    """A share of `whole`, and 0.0 when there is no whole to take it of."""
    return round(piece / whole, 4) if whole else 0.0


def _graph_row(lang: str, counts: dict) -> dict:
    """One language's line: what the walk looked at, and what it wrote.

    `sites`, `resolved` and `ambiguous` describe the tree that was read;
    `edges` and `marked` describe the graph that came out of it, and are 0 in
    a row computed from a parse rather than read out of a map, because a
    second opinion on the counts writes no edges.
    """
    sites = int(counts.get("sites") or 0)
    resolved = int(counts.get("resolved") or 0)
    ambiguous = int(counts.get("ambiguous") or 0)
    return {"language": lang, "sites": sites, "resolved": resolved,
            "ambiguous": ambiguous,
            "edges": int(counts.get("edges") or 0),
            "marked": int(counts.get("marked") or 0),
            "resolution_rate": _rate(resolved, sites),
            "ambiguous_share": _rate(ambiguous, sites)}


def _walk_source(repo: str) -> list:
    """Every TypeScript, JavaScript and Go file under `repo`, sorted.

    The map's own walk, minus the manifest: it is a second opinion on the same
    tree, so it reads the tree. It keeps the map's two bounds, `MAX_FILES`
    entries and a bounded read per file, because a pass over a tree that
    stops for nothing is a pass that never ends on a large one, and this pass
    runs from a command line the same person runs the build from.

    Entries are counted, not matches: a tree of a million files with three
    `.ts` in it is the case the cap is for. Directories and names are sorted
    before the cap applies, so which files a capped walk keeps is the same on
    every filesystem.
    """
    collected, visited = [], 0
    for root, dirs, files in os.walk(repo):
        dirs[:] = sorted(dir_name for dir_name in dirs if dir_name not in _mapper.SKIP_DIRS
                         and not dir_name.startswith("."))
        for symbol_name in sorted(files):
            visited += 1
            if visited > _mapper.MAX_FILES:
                return sorted(collected)
            if os.path.splitext(symbol_name)[1] in _GROUP_BY_EXT:
                collected.append(os.path.join(root, symbol_name))
    return sorted(collected)


def _ts_functions(tree_node) -> list:
    """(name, body node) for every named function in one parse tree."""
    matches = []

    def named(node_count):
        field = node_count.child_by_field_name("name")
        return field.text.decode("utf-8", "replace") if field is not None else ""

    def walk(number):
        if number.type in _FUNC_NODES:
            symbol_name = named(number)
            if symbol_name:
                matches.append((symbol_name, number))
        elif number.type == "variable_declarator":
            entry_value = number.child_by_field_name("value")
            symbol_name = named(number)
            if symbol_name and entry_value is not None and entry_value.type in _LAMBDA_NODES:
                matches.append((symbol_name, number))
        for child in number.children:
            walk(child)

    walk(tree_node)
    return matches


def _ts_callees(tree_node) -> set:
    """The callee names called anywhere inside `node`, as the map spells them.

    A plain call gives its identifier; a call through a receiver
    (`page.click()`, `srv.Serve()`) gives the member or field name, which is
    what the map's pattern pass records too, so the two counts compare.
    """
    names = set()

    def walk(number):
        if number.type == "call_expression":
            function_node = number.child_by_field_name("function")
            if function_node is not None:
                if function_node.type == "identifier":
                    names.add(function_node.text.decode("utf-8", "replace"))
                else:
                    piece = (function_node.child_by_field_name("property")
                            or function_node.child_by_field_name("field"))
                    if piece is not None:
                        names.add(piece.text.decode("utf-8", "replace"))
        for child in number.children:
            walk(child)

    walk(tree_node)
    return names


def tree_sitter_stats(repo: str) -> dict:
    """`call_graph_stats` for TypeScript, JavaScript and Go, from a real parse.

    The same three numbers the map records from its pattern pass, counted the
    same way (one per function per distinct callee name) over a parse tree
    instead. Returns `{"skipped": reason}` when the optional `precise` extra
    is not installed or the repository is not there to read, because a
    comparison nobody can run is a note, not a zero.
    """
    if not repo or not os.path.isdir(repo):
        return {"skipped": f"the map's repository is not readable here: {repo!r}"}
    grammars = {}
    for ext, lang in sorted(_GRAMMAR_BY_EXT.items()):
        parser = _tree_sitter(lang)
        if parser is not None:
            grammars[ext] = parser
    if not grammars:
        return {"skipped": "tree-sitter is not installed: "
                           "pip install 'where-are-we[precise]'"}

    homes: dict = {}
    bodies: dict = {}
    for path in _walk_source(repo):
        ext = os.path.splitext(path)[1]
        parser = grammars.get(ext)
        if parser is None:
            continue
        try:
            # The same bounded read the map parses through, to the same cap:
            # a parser is handed at most `AST_LIMIT` bytes of any one file.
            tree = parser.parse(_slurp(path, AST_LIMIT).encode("utf-8"))
        except (OSError, ValueError, TypeError, RuntimeError):
            tree = None
        if tree is None:
            continue
        group = _GROUP_BY_EXT[ext]
        for symbol_name, tree_node in _ts_functions(tree.root_node):
            homes.setdefault(group, {}).setdefault(symbol_name, set()).add(path)
            bodies.setdefault(group, []).append((path, symbol_name, tree_node))

    stats: dict = {}
    for group in sorted(bodies):
        map_row = {"sites": 0, "resolved": 0, "ambiguous": 0}
        table = homes.get(group) or {}
        for _path, _name, tree_node in bodies[group]:
            for callee in _ts_callees(tree_node):
                map_row["sites"] += 1
                where = table.get(callee) or set()
                if where:
                    map_row["resolved"] += 1
                if len(where) > 1:
                    map_row["ambiguous"] += 1
        stats[group] = map_row
    return stats


def graph_report(out_dir: str) -> dict:
    """How much of its call tree the map resolved, per language.

    Reads `call_graph_stats`, which `build()` writes from the same walk that
    writes `call_graph_files`, and turns its counters into the two fractions a
    reader asks for: the share of callee names some indexed file declares, and
    the share several files declare, which are the edges the map marks `?`.

    `resolution_rate` is a property of the tree rather than of the graph. Its
    denominator holds every name a function calls, builtins, methods and the
    standard library included, and its numerator holds a call to a name the
    caller's own file declares, which is never an edge. `edges` and `marked`
    are the graph: how many cross-file edges came out of the walk, and how
    many of them name more than one file.

    Where the `precise` extra is installed the same numbers are computed from
    a tree-sitter parse of the TypeScript, JavaScript and Go the map read by
    pattern, and both are printed. The pattern pass counts a function's own
    name off its signature line and reads `if (` as a call; the parse does
    neither, so a regex site count above the parse's is the pattern pass
    admitting how much of what it counted was never a call.
    """
    path = os.path.join(out_dir, "framework_map.json")
    try:
        with open(path, encoding="utf-8") as handle:
            map_doc = json.load(handle) or {}
    except (OSError, ValueError):
        map_doc = {}
    stats = map_doc.get("call_graph_stats")
    repo = str(map_doc.get("repo") or "")
    report = {"map": out_dir, "repo": repo,
              "has_call_graph_stats": isinstance(stats, dict),
              "languages": [], "tree_sitter": {}}
    stats = stats if isinstance(stats, dict) else {}
    for lang in list(GRAPH_LANGS) + [entry_key for entry_key in sorted(stats) if entry_key not in GRAPH_LANGS]:
        counts = stats.get(lang)
        if isinstance(counts, dict):
            report["languages"].append(_graph_row(lang, counts))

    tree_sitter_report = tree_sitter_stats(repo)
    if "skipped" in tree_sitter_report:
        report["tree_sitter"] = {"skipped": tree_sitter_report["skipped"]}
        return report
    map_rows = []
    for lang in sorted(set(tree_sitter_report) | {outcome["language"] for outcome in report["languages"]
                                  if outcome["language"] != "python"}):
        parsed = _graph_row(lang, tree_sitter_report.get(lang) or {})
        regex = next((reply for reply in report["languages"] if reply["language"] == lang),
                     _graph_row(lang, {}))
        map_rows.append({"language": lang,
                     "regex": regex, "tree_sitter": parsed,
                     "delta_sites": parsed["sites"] - regex["sites"],
                     "delta_resolved": parsed["resolved"] - regex["resolved"],
                     "delta_resolution_rate":
                         round(parsed["resolution_rate"] - regex["resolution_rate"], 4)})
    if not map_rows:
        # tree-sitter is here and there is nothing for it to read. Said out
        # loud, because a silent absence reads as agreement.
        report["tree_sitter"] = {
            "skipped": "there is no TypeScript, JavaScript or Go under "
                       f"{repo} to compare"}
        return report
    report["tree_sitter"] = {"languages": map_rows}
    return report


_GRAPH_COLUMNS = ("language", "sites", "resolved", "ambiguous", "edges",
                  "marked", "resolution_rate", "ambiguous_share")


def print_graph(report: dict) -> None:
    """`graph_report` as a table, the same shape `print_table` prints."""
    map_rows = report["languages"]
    if not map_rows:
        print(f"no call graph statistics in {report['map']}: the map has no "
              "Python, TypeScript, JavaScript or Go in it, or predates "
              "call_graph_stats")
        return
    widths = {candidate: len(candidate) for candidate in _GRAPH_COLUMNS}
    for map_row in map_rows:
        for candidate in _GRAPH_COLUMNS:
            widths[candidate] = max(widths[candidate], len(str(map_row[candidate])))
    print("  ".join(candidate.rjust(widths[candidate]) for candidate in _GRAPH_COLUMNS))
    for map_row in map_rows:
        print("  ".join(str(map_row[candidate]).rjust(widths[candidate]) for candidate in _GRAPH_COLUMNS))
    print(f"map: {report['map']}  sites are callee names the walk looked at, "
          "one per function per name; resolved are the ones some indexed file "
          "declares; ambiguous are the ones several files declare; edges and "
          "marked are the cross-file edges written, plain and with a ?")
    print("resolution_rate is the share of a function's distinct callee names "
          "that are declared somewhere in the tree, so builtins, methods and "
          "the standard library are in the denominator and a call inside the "
          "caller's own file is in the numerator: it says how first-party the "
          "calls are, and the graph itself is edges and marked")
    tree_sitter = report.get("tree_sitter") or {}
    if tree_sitter.get("skipped"):
        print(f"regex vs tree-sitter: not compared, {tree_sitter['skipped']}")
        return
    for map_row in tree_sitter.get("languages") or []:
        outcome, token_text = map_row["regex"], map_row["tree_sitter"]
        print(f"regex vs tree-sitter, {map_row['language']}: sites {outcome['sites']} vs "
              f"{token_text['sites']} ({map_row['delta_sites']:+d}), resolved "
              f"{outcome['resolved']} vs {token_text['resolved']} ({map_row['delta_resolved']:+d}), "
              f"rate {outcome['resolution_rate']} vs {token_text['resolution_rate']} "
              f"({map_row['delta_resolution_rate']:+})")


# -------------------------------------------------------------------- agent


def _relative(path: str, repo: str) -> str:
    """A definition's path as the repository sees it. The map records some
    declarations absolutely and some already relative; both come back the
    same shape here so an answer can be compared to one string."""
    content = str(path)
    # Three spellings of the same directory, because a map built through a
    # symlinked temp directory records the resolved path and the caller
    # passes the one they typed. Longest first, so `/a/b` never strips a
    # prefix `/a` would have matched too.
    roots = {repo, os.path.abspath(repo), os.path.realpath(repo)}
    for prefix in sorted((outcome.rstrip(os.sep) + os.sep for outcome in roots), key=len,
                         reverse=True):
        if content.startswith(prefix):
            return content[len(prefix):]
    return content


def agent_questions(out_dir: str, repo: str, number: int, seed: int) -> list:
    """Questions whose answer is already written in `framework_map.json`.

    Four kinds, the ones the map is asked in practice: where a name is
    defined, who calls a function, which scenarios carry a tag, and which
    file serves a route. Each carries the strings an answer has to contain
    to count as right. Kinds are interleaved before sampling so a five
    question run is not five of one kind.
    """
    try:
        with open(os.path.join(out_dir, "framework_map.json"), encoding="utf-8") as handle:
            map_doc = json.load(handle) or {}
    except (OSError, ValueError):
        return []

    by_kind = collections.OrderedDict(
        (entry_key, []) for entry_key in ("definition", "caller", "tag", "route"))

    for symbol_name, where in sorted((map_doc.get("definitions") or {}).items()):
        by_kind["definition"].append({
            "kind": "definition", "key": symbol_name,
            "question": f"Where is `{symbol_name}` defined in this repository? "
                        "Answer with the file path and line number.",
            "expected": [_relative(where, repo)],
        })

    callees = set()
    for calls in (map_doc.get("call_graph_files") or {}).values():
        for candidate in calls:
            callees.add(str(candidate).split(" (", 1)[0])
    for calls in (map_doc.get("call_graph") or {}).values():
        for candidate in calls:
            callees.add(str(candidate))
    json_path = os.path.join(out_dir, "framework_map.json")
    for symbol_name in sorted(callees):
        hits = _ask.callers(json_path, symbol_name)
        if not hits:
            continue
        by_kind["caller"].append({
            "kind": "caller", "key": symbol_name,
            "question": f"Which functions call `{symbol_name}`? Answer with every "
                        "`<file>:<function>` that does.",
            "expected": list(hits),
        })

    features = map_doc.get("features") or {}
    tagged = collections.defaultdict(list)
    for feature in sorted(features):
        details = features.get(feature) or {}
        for scenario in details.get("scenarios") or []:
            symbol_name = scenario.get("name") if isinstance(scenario, dict) else None
            for tag in (scenario.get("tags") if isinstance(scenario, dict) else None) or details.get("tags") or []:
                if symbol_name:
                    tagged[str(tag)].append(symbol_name)
    for tag in sorted(tagged):
        by_kind["tag"].append({
            "kind": "tag", "key": tag,
            "question": f"Which scenarios are tagged {tag}? Answer with every "
                        "scenario name.",
            "expected": sorted(set(tagged[tag])),
        })

    for route in sorted(map_doc.get("routes_served") or []):
        content = str(route)
        if "(" not in content:
            continue
        where, served = content.rsplit("(", 1)
        by_kind["route"].append({
            "kind": "route", "key": where.strip(),
            "question": f"Which file serves the route {where.strip()}? "
                        "Answer with the file name.",
            "expected": [served.rstrip(")").strip()],
        })

    # Round robin over the kinds that have anything, each kind shuffled by
    # the seed first: five questions on a map with eight definitions and
    # three routes come back as three and two, not five definitions.
    queues = [_shuffled(item_list, seed) for item_list in by_kind.values() if item_list]
    interleaved = []
    while queues:
        for queue in list(queues):
            interleaved.append(queue.pop(0))
            if not queue:
                queues.remove(queue)
    return interleaved[:number]


def _map_tools() -> list:
    """The map tools exactly as the MCP server declares them, renamed to the
    Messages API's `input_schema`. Read from `mcp.TOOLS` rather than copied,
    so a tool added there is evaluated here without an edit."""
    return [{"name": tool["name"],
             "description": tool["description"],
             "input_schema": tool.get("inputSchema") or {"type": "object",
                                                         "properties": {}}}
            for tool in _mcp.TOOLS]


ToolArguments = dict[str, str | int | list[str] | None]


def _wanted_names(arguments: ToolArguments) -> list[str]:
    wanted = arguments.get("name")
    return wanted if isinstance(wanted, list) else [str(wanted or "")]


def _asked_number(arguments: ToolArguments, argument_name: str, fallback: int) -> int:
    asked = arguments.get(argument_name)
    return int(asked) if isinstance(asked, int) else fallback


def _map_ask(arguments: ToolArguments, out_dir: str) -> str:
    map_path = os.path.join(out_dir, "framework_map.md")
    asked = _mcp.each_of(arguments.get("words")) or [""]
    room = _mcp.batch_share(_ANSWER_BUDGET, len(asked), 1500)
    spec = os.path.join(out_dir, "spec_map.md")
    each = room // 2 if os.path.exists(spec) else room
    pairs = []
    for words in asked:
        body_text = _ask.ask(map_path, words, each)
        if os.path.exists(spec):
            body_text += "\n\n" + _ask.ask(spec, words, each)
        pairs.append((words, body_text))
    return _mcp.batch_joined(pairs)


def _map_defines(arguments: ToolArguments, out_dir: str) -> str:
    wanted = _wanted_names(arguments)
    hits = _mapper.spans_for(os.path.join(out_dir, "framework_map.md"),
                             [str(word).lower() for word in wanted])
    return "\n".join(hits) if hits else "no declaration of " + ", ".join(wanted)


def _map_callers(arguments: ToolArguments, out_dir: str) -> str:
    json_path = os.path.join(out_dir, "framework_map.json")
    lines = []
    for word in _wanted_names(arguments):
        hits = _ask.callers(json_path, str(word))
        lines.append(f"{word}: " + ", ".join(hits) if hits
                     else f"nothing in the map calls {word}")
    return "\n".join(lines)


def _map_callees(arguments: ToolArguments, out_dir: str) -> str:
    json_path = os.path.join(out_dir, "framework_map.json")
    return "\n".join(_ask.callees_line(json_path, str(word))
                     for word in _wanted_names(arguments))


def _map_impact(arguments: ToolArguments, out_dir: str) -> str:
    json_path = os.path.join(out_dir, "framework_map.json")
    depth = _asked_number(arguments, "depth", 3)
    return _mcp.batch_joined([(str(word), _ask.impact(json_path, str(word), depth))
                              for word in _wanted_names(arguments)])


def _map_find(arguments: ToolArguments, out_dir: str) -> str:
    phrases = _mcp.each_of(arguments.get("phrase")) or [""]
    limit = _asked_number(arguments, "limit", _HIT_BUDGET)
    room = _mcp.batch_share(limit, len(phrases), 5)
    return _mcp.batch_joined([(phrase, _mapper.find_text(out_dir, phrase, room))
                              for phrase in phrases])


def _map_at(arguments: ToolArguments, out_dir: str) -> str:
    map_path = os.path.join(out_dir, "framework_map.md")
    places = _mcp.each_of(arguments.get("place")) or [""]
    room = _mcp.batch_share(_ANSWER_BUDGET, len(places), 1500)
    return _mcp.batch_joined([(piece, _ask.definition_at(map_path, piece, room)) for piece in places])


def _map_context(arguments: ToolArguments, out_dir: str) -> str:
    map_path = os.path.join(out_dir, "framework_map.md")
    wanted = _mcp.each_of(arguments.get("name")) or [""]
    limit = _asked_number(arguments, "limit", _ANSWER_BUDGET)
    room = _mcp.batch_share(limit, len(wanted), 1500)
    return _mcp.batch_joined([(word, _ask.context(map_path, word, room)) for word in wanted])


def _map_sections(_arguments: ToolArguments, out_dir: str) -> str:
    return "\n".join(_ask.map_heads(os.path.join(out_dir, "framework_map.md")))


def _map_more(arguments: ToolArguments, out_dir: str) -> str:
    return _ask.more(os.path.join(out_dir, "framework_map.md"),
                     str(arguments.get("handle") or ""), _ANSWER_BUDGET)


_MAP_HANDLERS: dict[str, Callable[[ToolArguments, str], str]] = {
    "ask": _map_ask,
    "defines": _map_defines,
    "callers": _map_callers,
    "find": _map_find,
    "sections": _map_sections,
}
_ASK_ATTRIBUTE_FOR_TOOL = {"callees": "callees_line", "impact": "impact", "at": "definition_at",
                           "context": "context", "more": "more"}
_MAP_HANDLERS_NEEDING_ASK_ATTRIBUTE: dict[str, Callable[[ToolArguments, str], str]] = {
    "callees": _map_callees,
    "impact": _map_impact,
    "at": _map_at,
    "context": _map_context,
    "more": _map_more,
}


def _run_map_tool(symbol_name: str, arguments: ToolArguments, out_dir: str) -> str:
    """One map tool answered in this process, the way the MCP server answers
    it: same functions, same map, no server and no subprocess."""
    handler = _MAP_HANDLERS.get(symbol_name)
    if handler is None and hasattr(_ask, _ASK_ATTRIBUTE_FOR_TOOL.get(symbol_name, "")):
        handler = _MAP_HANDLERS_NEEDING_ASK_ATTRIBUTE[symbol_name]
    if handler is None:
        return f"no tool named {symbol_name!r}"
    return handler(arguments, out_dir)


_GREP_TOOLS = [
    {
        "name": "grep",
        "description": ("Search the repository for a regular expression. "
                        "Returns `<file>:<line number>: <line>` for every hit, "
                        "up to 80."),
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "a Python regular expression"},
                "path": {"type": "string",
                         "description": "a directory or file to search, relative "
                                        "to the repository root (default: the whole repository)"},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "read",
        "description": "Read a file from the repository, with line numbers.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "a path relative to the repository root"},
                "start": {"type": "integer", "description": "first line, 1 based (default 1)"},
                "end": {"type": "integer", "description": "last line (default: start plus 200)"},
            },
            "required": ["path"],
        },
    },
]


def _inside(repo: str, path: str) -> str | None:
    """`path` resolved under `repo`, or None when it points outside it.

    The grep arm reads real files, so it gets a real boundary: no absolute
    path, no `..` out of the tree, and symlinks resolved before the check
    rather than after.
    """
    root = os.path.realpath(repo)
    full = os.path.realpath(os.path.join(root, path or "."))
    return full if full == root or full.startswith(root + os.sep) else None


def _walk(root: str):
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(dir_name for dir_name in dirs if dir_name not in (".git", "node_modules",
                                                      "__pycache__", ".venv"))
        for symbol_name in sorted(files):
            yield os.path.join(base, symbol_name)


def _grep_hits(arguments: ToolArguments, root: str) -> str:
    try:
        pattern = re.compile(str(arguments.get("pattern") or ""), re.IGNORECASE)
    except re.error as exc:
        return f"bad pattern: {exc}"
    where = _inside(root, str(arguments.get("path") or "."))
    if where is None:
        return "path is outside the repository"
    paths = [where] if os.path.isfile(where) else list(_walk(where))
    hits = []
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                for index, text_line in enumerate(handle, 1):
                    if pattern.search(text_line):
                        hits.append(f"{os.path.relpath(path, root)}:{index}: "
                                    f"{text_line.rstrip()[:200]}")
                        if len(hits) >= HITS_LIMIT:
                            return "\n".join(hits) + "\n… more hits not shown"
        except OSError:
            continue
    return "\n".join(hits) if hits else "no hits"


def _read_lines(arguments: ToolArguments, root: str) -> str:
    where = _inside(root, str(arguments.get("path") or ""))
    if where is None or not os.path.isfile(where):
        return "no such file in the repository"
    start = max(1, int(arguments.get("start") or 1))
    end = int(arguments.get("end") or (start + 200))
    try:
        with open(where, encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except OSError as exc:
        return f"cannot read: {exc}"
    chunk = lines[start - 1:end]
    return "".join(f"{start + index}: {text_line}" for index, text_line in enumerate(chunk)) or "empty"


_GREP_HANDLERS: dict[str, Callable[[ToolArguments, str], str]] = {
    "grep": _grep_hits,
    "read": _read_lines,
}


def _run_grep_tool(symbol_name: str, arguments: ToolArguments, repo: str) -> str:
    """grep and read, over this repository only, reading nothing else and
    running nothing. There is no shell here on purpose: the point of the
    comparison is what the map saves an agent that searches files, not what
    a sandbox does with a command line."""
    handler = _GREP_HANDLERS.get(symbol_name)
    if handler is None:
        return f"no tool named {symbol_name!r}"
    return handler(arguments, os.path.realpath(repo))


_SYSTEM = ("You answer questions about one repository. Use the tools to find "
           "the answer, then state it. Be exact and be brief: give the file, "
           "line, name or scenario asked for, with no commentary around it. "
           "If several answers apply, list them all.")


def _scored(answer: str, expected: list) -> bool:
    """Every expected string present in the answer, verbatim. Exact match,
    not similarity: these are paths, line numbers and identifiers, and an
    answer that has the right shape and the wrong name is wrong."""
    return all(str(error) in answer for error in expected)


def _one_arm(client, model: str, tools: list, run_tool, question: dict,
             *, max_turns: int) -> dict:
    """One question, one tool set, until the model stops calling tools."""
    messages = [{"role": "user", "content": question["question"]}]
    tokens_in = tokens_out = calls = 0
    content = ""
    for _ in range(max_turns):
        response = client.messages.create(
            model=model, max_tokens=4096, system=_SYSTEM,
            tools=tools, messages=messages,
        )
        usage = getattr(response, "usage", None)
        tokens_in += getattr(usage, "input_tokens", 0) or 0
        tokens_out += getattr(usage, "output_tokens", 0) or 0
        content = "\n".join(block.text for block in response.content
                         if getattr(block, "type", "") == "text")
        uses = [block_text for block_text in response.content if getattr(block_text, "type", "") == "tool_use"]
        if not uses:
            break
        messages.append({"role": "assistant", "content": response.content})
        result_list = []
        for use in uses:
            calls += 1
            body_text = run_tool(use.name, dict(use.input or {}))
            result_list.append({"type": "tool_result", "tool_use_id": use.id,
                            "content": body_text[:20000] or "(empty)"})
        messages.append({"role": "user", "content": result_list})
    return {"answer": content, "correct": _scored(content, question["expected"]),
            "tokens_in": tokens_in, "tokens_out": tokens_out, "tool_calls": calls}


def run_agent(out_dir: str, repo: str, number: int, seed: int, model: str,
              *, json_path: str, max_turns: int) -> int:
    """The A/B: the same questions asked with the map tools and with grep."""
    if not ANTHROPIC_API_KEY:
        print("wawe-eval --agent calls the Claude API and found no key: set "
              "ANTHROPIC_API_KEY in the environment and run it again. Nothing "
              "was sent.", file=sys.stderr)
        return 2
    if not ANTHROPIC_AVAILABLE:
        print("wawe-eval --agent needs the anthropic package, which the core "
              "does not depend on: pip install 'where-are-we[eval-agent]'.",
              file=sys.stderr)
        return 2

    questions = agent_questions(out_dir, repo, number, seed)
    if not questions:
        print(f"no questions with known answers in {out_dir}: the map has no "
              "definitions, callers, tags or routes.", file=sys.stderr)
        return 2

    client = anthropic.Anthropic()
    arms = (
        ("map", _map_tools(), lambda symbol_name, arguments: _run_map_tool(symbol_name, arguments, out_dir)),
        ("grep", _GREP_TOOLS, lambda entry_name, argument_list: _run_grep_tool(entry_name, argument_list, repo)),
    )
    result_list = []
    for question in questions:
        for arm, tools, run_tool in arms:
            map_row = _one_arm(client, model, tools, run_tool, question, max_turns=max_turns)
            map_row.update({"arm": arm, "kind": question["kind"],
                        "key": question["key"], "question": question["question"],
                        "expected": question["expected"]})
            result_list.append(map_row)
        # After every question, not at the end. Each question is two model
        # calls that cost money, and a rate limit or a dropped connection on
        # question nine used to throw the eight already paid for away.
        # `asked` says how far the file got, so a partial file reads as a
        # partial run rather than a complete one with a suspicious total.
        _write_agent_json(json_path, model, out_dir, repo, seed,
                          planned=len(questions), result_list=result_list, arms=arms)

    summaries = _write_agent_json(json_path, model, out_dir, repo, seed,
                                  planned=len(questions), result_list=result_list, arms=arms)
    headers = ("arm", "questions", "correct", "accuracy", "tokens_in",
               "tokens_out", "tool_calls")
    widths = {heading: max(len(heading), *(len(str(outcome[heading])) for outcome in summaries)) for heading in headers}
    print("  ".join(heading_text.rjust(widths[heading_text]) for heading_text in headers))
    for map_row in summaries:
        print("  ".join(str(map_row[head_entry]).rjust(widths[head_entry]) for head_entry in headers))
    print(f"wrote {json_path}")
    return 0


def _write_agent_json(json_path: str, model: str, out_dir: str, repo: str,
                      seed: int, *, planned: int, result_list: list, arms) -> list:
    """The report as it stands, written to a temporary and renamed into
    place, the way every other artefact this project writes is: a reader
    that opens the file mid-run sees the previous whole one, never half of
    this one. Returns the per arm summaries so the caller can print them."""
    summaries = []
    for arm, _, _ in arms:
        mine = [outcome for outcome in result_list if outcome["arm"] == arm]
        correct = sum(1 for reply in mine if reply["correct"])
        summaries.append({"arm": arm, "questions": len(mine), "correct": correct,
                          "accuracy": round(correct / len(mine), 4) if mine else 0.0,
                          "tokens_in": sum(completed["tokens_in"] for completed in mine),
                          "tokens_out": sum(outcome["tokens_out"] for outcome in mine),
                          "tool_calls": sum(outcome["tool_calls"] for outcome in mine)})
    report = {"model": model, "map": out_dir, "repo": repo, "seed": seed,
              "questions": planned, "asked": len(result_list) // max(1, len(arms)),
              "complete": len(result_list) == planned * len(arms),
              "results": result_list, "arms": summaries}
    scratch = json_path + ".tmp"
    with open(scratch, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, sort_keys=True)
    os.replace(scratch, json_path)
    return summaries


# --------------------------------------------------------------------- main


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="wawe-eval",
        description="Does the budget lose answers? Recall of a budgeted map "
                    "answer against the whole answer, and an optional agent A/B.",
    )
    parser.add_argument("--map", default=None, metavar="OUT_DIR",
                        help="the directory holding framework_map.md/.json")
    parser.add_argument("--out", default=None, metavar="OUT_DIR",
                        help="same as --map, spelled the way --agent's brief spells it")
    parser.add_argument("--questions", type=int, default=100,
                        help="how many questions to ask (default 100)")
    parser.add_argument("--budgets", default="350,1500,12000",
                        help="comma separated byte budgets (default 350,1500,12000)")
    parser.add_argument("--seed", type=int, default=0,
                        help="seed for the question sample (default 0)")
    parser.add_argument("--tool", default="ask", choices=["ask", "context"],
                        help="which budgeted answer to measure: ask, or "
                             "context, which composes five of them and cuts "
                             "each block by the same rules (default ask). "
                             "context is asked declared names only, since "
                             "that is what it takes")
    parser.add_argument("--assert-from", type=int, default=1500, metavar="BYTES",
                        help="fail (exit 1) on rows no handle returned only at "
                             "budgets of at least BYTES (default 1500, the MCP "
                             "server's floor); smaller budgets are reported, not "
                             "asserted, since an answer that small may not hold "
                             "both a row and the handle that points at the rest")
    parser.add_argument("--max-more", type=int, default=400, metavar="N",
                        help="stop chasing a question's handles after N calls "
                             "(default 400)")
    parser.add_argument("--json", action="store_true",
                        help="print the report as JSON, no table")
    parser.add_argument("--graph", action="store_true",
                        help="print how much of its call tree the map "
                             "resolved, per language, from call_graph_stats; "
                             "with the precise extra installed, the same "
                             "numbers from a tree-sitter parse beside them")
    parser.add_argument("--agent", action="store_true",
                        help="ask the same map two ways through the Claude API "
                             "and score both; needs ANTHROPIC_API_KEY")
    parser.add_argument("--repo", default=None,
                        help="the repository the map was built from (--agent only)")
    parser.add_argument("--model", default="claude-sonnet-5",
                        help="model id for --agent (default claude-sonnet-5)")
    parser.add_argument("--agent-json", default="eval-agent.json", metavar="PATH",
                        help="where --agent writes its rows (default eval-agent.json)")
    parser.add_argument("--max-turns", type=int, default=12,
                        help="tool call rounds per question in --agent (default 12)")
    arguments = parser.parse_args(argv)

    out_dir = arguments.map or arguments.out
    if not out_dir:
        parser.error("--map (or --out) is required: the directory holding the map")
    if not os.path.exists(os.path.join(out_dir, "framework_map.md")):
        print(f"no framework_map.md in {out_dir}", file=sys.stderr)
        return 2

    if arguments.graph:
        # Its own mode, not a section under the recall table: it reads three
        # counters out of the map and, with tree-sitter installed, parses the
        # repository again. Neither has anything to do with what a budget
        # loses, and a run that wants the graph numbers should not pay for a
        # hundred budgeted questions to get them.
        report = graph_report(out_dir)
        if arguments.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print_graph(report)
        return 0

    if arguments.agent:
        repo = arguments.repo
        if not repo:
            parser.error("--agent needs --repo: the repository the map was built from")
        return run_agent(out_dir, repo, arguments.questions, arguments.seed, arguments.model,
                         json_path=arguments.agent_json, max_turns=arguments.max_turns)

    try:
        budgets = [int(block) for block in str(arguments.budgets).split(",") if block.strip()]
    except ValueError:
        parser.error(f"--budgets takes comma separated whole numbers, not "
                     f"{arguments.budgets!r}")
    if not budgets:
        parser.error("--budgets needs at least one number")
    if any(block_text < 0 for block_text in budgets):
        parser.error("--budgets takes byte counts, which are not negative")
    if arguments.tool == "context" and not hasattr(_ask, "context"):
        print("this build has no context tool", file=sys.stderr)
        return 2
    report = evaluate(out_dir, arguments.questions, budgets, arguments.seed,
                      arguments.max_more, tool=arguments.tool)

    if arguments.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print_table(report)

    fatal = [loss for loss in report["losses"]
             if loss["budget"] >= arguments.assert_from]
    if report["handles"] and report["losses"]:
        # A row the map holds, that fits the budget, that the budgeted answer
        # cut, and that no handle gave back. At a budget the MCP server ever
        # uses (1500 and up) that is a bug in `more`, not a property of the
        # budget, so it fails the run rather than printing a number nobody
        # reads. Below --assert-from the answer may be too small to carry a
        # row and the handle that points at the rest, so those losses are
        # printed and not asserted. A row longer than the budget is neither:
        # it is counted in rows_over_budget and named.
        print(f"{len(report['losses'])} question(s) lost rows no handle "
              f"returned ({len(fatal)} at budgets of {arguments.assert_from} or "
              "more, which fail the run):", file=sys.stderr)
        for loss in report["losses"][:10]:
            print(f"- budget {loss['budget']}, {loss['words']!r}: "
                  f"{loss['missing']} of {loss['rows_that_fit']} rows that fit "
                  f"the budget missing ({loss['rows_over_budget']} more were "
                  "longer than the budget and are not counted)", file=sys.stderr)
        return 1 if fatal else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
