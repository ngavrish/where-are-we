
from __future__ import annotations

import argparse
import collections
import hashlib
import importlib
import json
import os
import re
import sys
from collections.abc import Callable, Iterator, Sequence
from functools import partial
from typing import NamedTuple, Protocol, TypedDict

from where_are_we import ask as _ask
from where_are_we import mapper as _mapper
from where_are_we import mcp as _mcp
from where_are_we._mapper.declare import TsNode, _tree_sitter
from where_are_we._mapper.walk import AST_LIMIT, _slurp
from where_are_we.model import (
    AgentOutcome,
    AgentQuestion,
    AgentRow,
    ArmSummary,
    CountByName,
    EvalBudget,
    EvalLoss,
    EvalReport,
    GraphComparison,
    GraphReport,
    GraphRow,
    GraphTreeSitter,
    JsonObject,
    JsonValue,
    ToolArguments,
    findall_texts,
)


class ContentBlock(Protocol):
    def model_dump(self) -> JsonObject: ...


class ToolResultBlock(TypedDict):
    type: str
    tool_use_id: str
    content: str


class AgentMessage(TypedDict):
    role: str
    content: str | list[ContentBlock] | list[ToolResultBlock]


class TokenUsage(Protocol):
    input_tokens: int | None
    output_tokens: int | None


class AgentResponse(Protocol):
    usage: TokenUsage | None
    content: list[ContentBlock]


class MessagesApi(Protocol):
    def create(self, *, model: str, max_tokens: int, system: str, tools: list[JsonObject],
               messages: list[AgentMessage]) -> AgentResponse: ...


class AnthropicClient(Protocol):
    messages: MessagesApi


class AnthropicModule(Protocol):
    Anthropic: Callable[[], AnthropicClient]


anthropic_module: AnthropicModule | None
try:
    anthropic_module = importlib.import_module("anthropic")
except ImportError:
    anthropic_module = None

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

_ANSWER_BUDGET = 12000
_HIT_BUDGET = 40


_HANDLE = re.compile(r"\(?(more:[a-z]+:[^)\s]+)\)?")

_SKIP_KINDS = ("unmatched",)

_DIR_HEAD = re.compile(r"^- `([^`]*/)`$")

_STOPWORDS = frozenset((
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has",
    "here", "in", "is", "it", "its", "of", "on", "or", "that", "the", "then",
    "they", "this", "to", "was", "were", "when", "which", "with", "you",
))


HANDLE_COLONS = 2
HITS_LIMIT = 80


def handles_available() -> bool:
    return hasattr(_ask, "more")


def ordered_rows(answer: str) -> list[str]:
    collected: list[str] = []
    visited: set[str] = set()
    directory: str | None = None

    def add(map_row: str) -> None:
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


def row_set(answer: str) -> set[str]:
    return set(ordered_rows(answer))


def handles(answer: str) -> list[str]:
    return list(dict.fromkeys(findall_texts(_HANDLE, answer), True))


def _chaseable(handle: str) -> bool:
    kind = handle.split(":", 2)[1] if handle.count(":") >= HANDLE_COLONS else ""
    return kind not in _SKIP_KINDS


def _distinctive(phrase: str, frequency: collections.Counter[str]) -> str:
    words = [word for word in findall_texts(r"[A-Za-z0-9_]+", phrase.lower())
             if len(word) > 1 and word not in _STOPWORDS]
    if not words:
        return ""

    def rarest_first(word_text: str) -> tuple[int, int, str]:
        return (frequency[word_text], -len(word_text), word_text)

    return min(words, key=rarest_first)


def _longest_word(heading: str) -> str:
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


def _object_or_empty(json_value: JsonValue) -> JsonObject:
    if isinstance(json_value, dict):
        return json_value
    return {}


def _read_map_object(out_dir: str) -> JsonObject:
    try:
        with open(os.path.join(out_dir, "framework_map.json"), encoding="utf-8") as handle:
            map_doc: JsonValue = json.load(handle)
    except (OSError, ValueError):
        return {}
    return _object_or_empty(map_doc)


def question_pool(out_dir: str) -> dict[str, list[str]]:
    map_path = os.path.join(out_dir, "framework_map.md")
    map_doc = _read_map_object(out_dir)

    pool: dict[str, set[str]] = {kind: set() for kind in KINDS}
    visited: set[str] = set()

    def add(kind: str, word: str) -> None:
        if word not in visited:
            visited.add(word)
            pool[kind].add(word)

    for raw_name in _object_or_empty(map_doc.get("definitions")):
        symbol_name = str(raw_name).strip()
        if len(symbol_name) > 1:
            add("name", symbol_name)

    phrases: list[str] = []
    for entry_value in _object_or_empty(map_doc.get("steps")).values():
        if isinstance(entry_value, list):
            phrases += [str(path_item) for path_item in entry_value]
    frequency: collections.Counter[str] = collections.Counter()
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


def _shuffle_digest[Shuffled](seed: int, shuffled_item: Shuffled) -> bytes:
    return hashlib.sha256(f"{seed}:{shuffled_item!r}".encode()).digest()


def _shuffled[Shuffled](item_list: list[Shuffled], seed: int) -> list[Shuffled]:
    return sorted(item_list, key=partial(_shuffle_digest, seed))


def _chase(map_path: str, answer: str, budget: int, max_calls: int) -> tuple[set[str], int, bool]:
    pending = [heading for heading in handles(answer) if _chaseable(heading)]
    visited = set(pending)
    matches: set[str] = set()
    calls = 0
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


_ANSWERS: dict[tuple[str, str, int, str], str] = {}


def answer_for(map_path: str, words: str, budget: int,
               tool: str = "ask") -> str:
    lookup_key = (map_path, words, budget, tool)
    if lookup_key not in _ANSWERS:
        _ANSWERS[lookup_key] = (_ask.context(map_path, words, budget)
                         if tool == "context"
                         else _ask.ask(map_path, words, budget))
    return _ANSWERS[lookup_key]


def _pick(map_path: str, pools: dict[str, list[str]], number: int, seed: int,
          tool: str = "ask") -> tuple[list[str], dict[str, list[str]], collections.Counter[str], int]:
    quota = max(1, -(-number // 3))
    asked: list[str] = []
    references: dict[str, list[str]] = {}
    per_kind: collections.Counter[str] = collections.Counter()
    leftovers: list[tuple[str, str]] = []
    skipped = 0

    def take(word: str) -> bool:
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


def evaluate(out_dir: str, number: int, budgets: list[int], seed: int,
             max_calls: int = 400, *, tool: str = "ask") -> EvalReport:
    map_path = os.path.join(out_dir, "framework_map.md")
    have = handles_available()
    pools = question_pool(out_dir)
    if tool == "context":
        pools = {kind: (words if kind == "name" else [])
                 for kind, words in pools.items()}
    asked, references, per_kind, skipped = _pick(map_path, pools, number, seed, tool)

    report = EvalReport(
        map=out_dir,
        tool=tool,
        seed=seed,
        pool=sum(len(entry_value) for entry_value in pools.values()),
        pool_by_kind={kind: len(pools.get(kind) or []) for kind in KINDS},
        questions=len(asked),
        questions_by_kind={kind: per_kind[kind] for kind in KINDS},
        skipped_no_rows=skipped,
        handles=have,
        budgets=[],
        losses=[],
    )

    for budget in budgets:
        first_recalls: list[float] = []
        full_recalls: list[float] = []
        sizes: list[int] = []
        top5: list[float] = []
        pooled_hit, pooled_total = 0, 0
        worst_calls, truncated = 0, 0
        oversize_total = 0
        oversize_by_question: CountByName = {}
        for word in asked:
            reference = references[word]
            wanted = set(reference)
            answer = answer_for(map_path, word, budget, tool)
            sizes.append(len(answer))
            shown = row_set(answer)
            first = shown & wanted
            first_recalls.append(len(first) / len(wanted))
            pooled_hit += len(first)
            pooled_total += len(wanted)
            heading = reference[:5]
            top5.append(sum(1 for row_cells in heading if row_cells in shown) / len(heading))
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
                continue
            recall = len(full & fits) / len(fits)
            full_recalls.append(recall)
            if recall < 1.0:
                report["losses"].append(EvalLoss(
                    budget=budget, words=word,
                    recall=round(recall, 4),
                    missing=len(fits) - len(full & fits),
                    reference_rows=len(wanted),
                    rows_that_fit=len(fits),
                    rows_over_budget=len(oversize),
                ))
        report["budgets"].append(EvalBudget(
            budget=budget,
            questions=len(asked),
            first_answer_recall=round(_mean(first_recalls), 4),
            pooled_recall=round(pooled_hit / pooled_total, 4) if pooled_total else 0.0,
            top5_recall=round(_mean(top5), 4),
            recall_with_handles=(round(_mean(full_recalls), 4) if have else None),
            rows_over_budget=oversize_total,
            rows_over_budget_by_question=dict(sorted(oversize_by_question.items())),
            mean_bytes=round(_mean(sizes), 1),
            max_more_calls=worst_calls if have else None,
            chains_cut_short=truncated if have else None,
        ))
    return report


def _mean(value_list: Sequence[float]) -> float:
    return (sum(value_list) / len(value_list)) if value_list else 0.0


_COLUMNS = ("budget", "questions", "first_answer_recall", "pooled_recall",
            "top5_recall", "recall_with_handles", "rows_over_budget",
            "mean_bytes")


def _budget_cells(budget_row: EvalBudget) -> list[str]:
    recall_with_handles = budget_row["recall_with_handles"]
    return [str(budget_row["budget"]), str(budget_row["questions"]),
            str(budget_row["first_answer_recall"]), str(budget_row["pooled_recall"]),
            str(budget_row["top5_recall"]),
            "-" if recall_with_handles is None else str(recall_with_handles),
            str(budget_row["rows_over_budget"]), str(budget_row["mean_bytes"])]


def print_table(report: EvalReport) -> None:
    rows_out = [_budget_cells(budget_row) for budget_row in report["budgets"]]
    widths = [len(column) for column in _COLUMNS]
    for cells in rows_out:
        widths = [max(width, len(cell)) for width, cell in zip(widths, cells, strict=True)]
    print("  ".join(column.rjust(width) for column, width in zip(_COLUMNS, widths, strict=True)))
    for cells in rows_out:
        print("  ".join(cell.rjust(width) for cell, width in zip(cells, widths, strict=True)))
    by_kind = ", ".join(f"{kind} {report['questions_by_kind'][kind]}"
                        f"/{report['pool_by_kind'][kind]}" for kind in KINDS)
    print(f"map: {report['map']}  tool: {report['tool']}  "
          f"questions: {report['questions']} "
          f"of {report['pool']} in the pool ({by_kind})  seed: {report['seed']}")
    if not report["handles"]:
        print("handles: not available in this build")


GRAPH_LANGS = ("python", "ts_js", "go")
_GRAMMAR_BY_EXT = {".ts": "typescript", ".tsx": "tsx", ".js": "javascript",
                   ".jsx": "javascript", ".go": "go"}
_GROUP_BY_EXT = {".ts": "ts_js", ".tsx": "ts_js", ".js": "ts_js",
                 ".jsx": "ts_js", ".go": "go"}
_FUNC_NODES = {"function_declaration", "method_definition", "method_declaration",
               "function_definition"}
_LAMBDA_NODES = {"arrow_function", "function", "function_expression",
                 "func_literal"}


def _rate(piece: int, whole: int) -> float:
    return round(piece / whole, 4) if whole else 0.0


def _count_of(counts: JsonObject, count_name: str) -> int:
    count_value = counts.get(count_name)
    if isinstance(count_value, (int, float, str)) and count_value:
        return int(count_value)
    return 0


def _graph_row(lang: str, counts: JsonObject) -> GraphRow:
    sites = _count_of(counts, "sites")
    resolved = _count_of(counts, "resolved")
    ambiguous = _count_of(counts, "ambiguous")
    return GraphRow(language=lang, sites=sites, resolved=resolved,
                    ambiguous=ambiguous,
                    edges=_count_of(counts, "edges"),
                    marked=_count_of(counts, "marked"),
                    resolution_rate=_rate(resolved, sites),
                    ambiguous_share=_rate(ambiguous, sites))


def _walk_source(repo: str) -> list[str]:
    collected: list[str] = []
    visited = 0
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


class TreeSitterStats(NamedTuple):
    skipped: str | None
    languages: dict[str, CountByName]


def _node_text(tree_node: TsNode, source_bytes: bytes) -> str:
    return source_bytes[tree_node.start_byte:tree_node.end_byte].decode("utf-8", "replace")


def _ts_functions(tree_node: TsNode, source_bytes: bytes) -> list[tuple[str, TsNode]]:
    matches: list[tuple[str, TsNode]] = []

    def named(node_count: TsNode) -> str:
        field = node_count.child_by_field_name("name")
        return _node_text(field, source_bytes) if field is not None else ""

    def walk(number: TsNode) -> None:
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


def _ts_callees(tree_node: TsNode, source_bytes: bytes) -> set[str]:
    names: set[str] = set()

    def walk(number: TsNode) -> None:
        if number.type == "call_expression":
            function_node = number.child_by_field_name("function")
            if function_node is not None:
                if function_node.type == "identifier":
                    names.add(_node_text(function_node, source_bytes))
                else:
                    piece = (function_node.child_by_field_name("property")
                            or function_node.child_by_field_name("field"))
                    if piece is not None:
                        names.add(_node_text(piece, source_bytes))
        for child in number.children:
            walk(child)

    walk(tree_node)
    return names


def tree_sitter_stats(repo: str) -> TreeSitterStats:
    if not repo or not os.path.isdir(repo):
        return TreeSitterStats(f"the map's repository is not readable here: {repo!r}", {})
    grammars = {}
    for ext, lang in sorted(_GRAMMAR_BY_EXT.items()):
        parser = _tree_sitter(lang)
        if parser is not None:
            grammars[ext] = parser
    if not grammars:
        return TreeSitterStats("tree-sitter is not installed: "
                               "pip install 'where-are-we[precise]'", {})

    homes: dict[str, dict[str, set[str]]] = {}
    bodies: dict[str, list[tuple[bytes, str, TsNode]]] = {}
    for path in _walk_source(repo):
        ext = os.path.splitext(path)[1]
        parser = grammars.get(ext)
        if parser is None:
            continue
        try:
            source_bytes = _slurp(path, AST_LIMIT).encode("utf-8")
            tree = parser.parse(source_bytes)
        except (OSError, ValueError, TypeError, RuntimeError):
            tree = None
        if tree is None:
            continue
        group = _GROUP_BY_EXT[ext]
        for symbol_name, tree_node in _ts_functions(tree.root_node, source_bytes):
            homes.setdefault(group, {}).setdefault(symbol_name, set()).add(path)
            bodies.setdefault(group, []).append((source_bytes, symbol_name, tree_node))

    stats: dict[str, CountByName] = {}
    for group in sorted(bodies):
        map_row = {"sites": 0, "resolved": 0, "ambiguous": 0}
        table = homes.get(group) or {}
        for source_bytes, _name, tree_node in bodies[group]:
            for callee in _ts_callees(tree_node, source_bytes):
                map_row["sites"] += 1
                where = table.get(callee) or set()
                if where:
                    map_row["resolved"] += 1
                if len(where) > 1:
                    map_row["ambiguous"] += 1
        stats[group] = map_row
    return TreeSitterStats(None, stats)


def graph_report(out_dir: str) -> GraphReport:
    map_doc = _read_map_object(out_dir)
    stats = map_doc.get("call_graph_stats")
    repo = str(map_doc.get("repo") or "")
    report = GraphReport(map=out_dir, repo=repo,
                         has_call_graph_stats=isinstance(stats, dict),
                         languages=[], tree_sitter={})
    stats_by_language = _object_or_empty(stats)
    for lang in list(GRAPH_LANGS) + [entry_key for entry_key in sorted(stats_by_language) if entry_key not in GRAPH_LANGS]:
        counts = stats_by_language.get(lang)
        if isinstance(counts, dict):
            report["languages"].append(_graph_row(lang, counts))

    tree_sitter_report = tree_sitter_stats(repo)
    if tree_sitter_report.skipped is not None:
        report["tree_sitter"] = GraphTreeSitter(skipped=tree_sitter_report.skipped)
        return report
    map_rows: list[GraphComparison] = []
    for lang in sorted(set(tree_sitter_report.languages) | {outcome["language"] for outcome in report["languages"]
                                  if outcome["language"] != "python"}):
        parsed = _graph_row(lang, dict(tree_sitter_report.languages.get(lang) or {}))
        regex = next((reply for reply in report["languages"] if reply["language"] == lang),
                     _graph_row(lang, {}))
        map_rows.append(GraphComparison(
            language=lang, regex=regex, tree_sitter=parsed,
            delta_sites=parsed["sites"] - regex["sites"],
            delta_resolved=parsed["resolved"] - regex["resolved"],
            delta_resolution_rate=round(parsed["resolution_rate"] - regex["resolution_rate"], 4)))
    if not map_rows:
        report["tree_sitter"] = GraphTreeSitter(
            skipped="there is no TypeScript, JavaScript or Go under "
                    f"{repo} to compare")
        return report
    report["tree_sitter"] = GraphTreeSitter(languages=map_rows)
    return report


_GRAPH_COLUMNS = ("language", "sites", "resolved", "ambiguous", "edges",
                  "marked", "resolution_rate", "ambiguous_share")


def _graph_cells(graph_row: GraphRow) -> list[str]:
    return [graph_row["language"], str(graph_row["sites"]), str(graph_row["resolved"]),
            str(graph_row["ambiguous"]), str(graph_row["edges"]), str(graph_row["marked"]),
            str(graph_row["resolution_rate"]), str(graph_row["ambiguous_share"])]


def print_graph(report: GraphReport) -> None:
    map_rows = report["languages"]
    if not map_rows:
        print(f"no call graph statistics in {report['map']}: the map has no "
              "Python, TypeScript, JavaScript or Go in it, or predates "
              "call_graph_stats")
        return
    cell_rows = [_graph_cells(map_row) for map_row in map_rows]
    widths = [len(column) for column in _GRAPH_COLUMNS]
    for cells in cell_rows:
        widths = [max(width, len(cell)) for width, cell in zip(widths, cells, strict=True)]
    print("  ".join(column.rjust(width) for column, width in zip(_GRAPH_COLUMNS, widths, strict=True)))
    for cells in cell_rows:
        print("  ".join(cell.rjust(width) for cell, width in zip(cells, widths, strict=True)))
    print(f"map: {report['map']}  sites are callee names the walk looked at, "
          "one per function per name; resolved are the ones some indexed file "
          "declares; ambiguous are the ones several files declare; edges and "
          "marked are the cross-file edges written, plain and with a ?")
    print("resolution_rate is the share of a function's distinct callee names "
          "that are declared somewhere in the tree, so builtins, methods and "
          "the standard library are in the denominator and a call inside the "
          "caller's own file is in the numerator: it says how first-party the "
          "calls are, and the graph itself is edges and marked")
    tree_sitter = report["tree_sitter"]
    skipped = tree_sitter.get("skipped")
    if skipped:
        print(f"regex vs tree-sitter: not compared, {skipped}")
        return
    for map_row in tree_sitter.get("languages") or []:
        outcome, token_text = map_row["regex"], map_row["tree_sitter"]
        print(f"regex vs tree-sitter, {map_row['language']}: sites {outcome['sites']} vs "
              f"{token_text['sites']} ({map_row['delta_sites']:+d}), resolved "
              f"{outcome['resolved']} vs {token_text['resolved']} ({map_row['delta_resolved']:+d}), "
              f"rate {outcome['resolution_rate']} vs {token_text['resolution_rate']} "
              f"({map_row['delta_resolution_rate']:+})")


def _relative(path: str, repo: str) -> str:
    content = str(path)
    roots = {repo, os.path.abspath(repo), os.path.realpath(repo)}
    for prefix in sorted((outcome.rstrip(os.sep) + os.sep for outcome in roots), key=len,
                         reverse=True):
        if content.startswith(prefix):
            return content[len(prefix):]
    return content


def _list_or_empty(json_value: JsonValue) -> list[JsonValue]:
    if isinstance(json_value, list):
        return json_value
    return []


def agent_questions(out_dir: str, repo: str, number: int, seed: int) -> list[AgentQuestion]:
    map_doc = _read_map_object(out_dir)

    by_kind: collections.OrderedDict[str, list[AgentQuestion]] = collections.OrderedDict(
        (entry_key, []) for entry_key in ("definition", "caller", "tag", "route"))

    for symbol_name, where in sorted(_object_or_empty(map_doc.get("definitions")).items()):
        by_kind["definition"].append(AgentQuestion(
            kind="definition", key=symbol_name,
            question=f"Where is `{symbol_name}` defined in this repository? "
                     "Answer with the file path and line number.",
            expected=[_relative(str(where), repo)],
        ))

    callees: set[str] = set()
    for calls in _object_or_empty(map_doc.get("call_graph_files")).values():
        for candidate in _list_or_empty(calls):
            callees.add(str(candidate).split(" (", 1)[0])
    for calls in _object_or_empty(map_doc.get("call_graph")).values():
        for candidate in _list_or_empty(calls):
            callees.add(str(candidate))
    json_path = os.path.join(out_dir, "framework_map.json")
    for symbol_name in sorted(callees):
        hits = _ask.callers(json_path, symbol_name)
        if not hits:
            continue
        by_kind["caller"].append(AgentQuestion(
            kind="caller", key=symbol_name,
            question=f"Which functions call `{symbol_name}`? Answer with every "
                     "`<file>:<function>` that does.",
            expected=list(hits),
        ))

    features = _object_or_empty(map_doc.get("features"))
    tagged: collections.defaultdict[str, list[str]] = collections.defaultdict(list)
    for feature in sorted(features):
        details = _object_or_empty(features.get(feature))
        for scenario in _list_or_empty(details.get("scenarios")):
            if not isinstance(scenario, dict):
                continue
            scenario_name = scenario.get("name")
            scenario_tags = _list_or_empty(scenario.get("tags") or details.get("tags"))
            for tag in scenario_tags:
                if scenario_name and isinstance(scenario_name, str):
                    tagged[str(tag)].append(scenario_name)
    for tag in sorted(tagged):
        by_kind["tag"].append(AgentQuestion(
            kind="tag", key=tag,
            question=f"Which scenarios are tagged {tag}? Answer with every "
                     "scenario name.",
            expected=sorted(set(tagged[tag])),
        ))

    for route in sorted(str(served_route) for served_route in _list_or_empty(map_doc.get("routes_served"))):
        if "(" not in route:
            continue
        where, served = route.rsplit("(", 1)
        by_kind["route"].append(AgentQuestion(
            kind="route", key=where.strip(),
            question=f"Which file serves the route {where.strip()}? "
                     "Answer with the file name.",
            expected=[served.rstrip(")").strip()],
        ))

    queues = [_shuffled(item_list, seed) for item_list in by_kind.values() if item_list]
    interleaved: list[AgentQuestion] = []
    while queues:
        for queue in list(queues):
            interleaved.append(queue.pop(0))
            if not queue:
                queues.remove(queue)
    return interleaved[:number]


def _map_tools() -> list[JsonObject]:
    return [{"name": tool["name"],
             "description": tool["description"],
             "input_schema": tool.get("inputSchema") or {"type": "object",
                                                         "properties": {}}}
            for tool in _mcp.TOOLS if isinstance(tool, dict)]


def _wanted_names(arguments: ToolArguments) -> list[str]:
    wanted = arguments.get("name")
    return wanted if isinstance(wanted, list) else [str(wanted or "")]


def _asked_number(arguments: ToolArguments, argument_name: str, fallback: int) -> int:
    asked = arguments.get(argument_name)
    return int(asked) if isinstance(asked, int) else fallback


def _whole_argument(arguments: ToolArguments, argument_name: str, fallback: int) -> int:
    asked = arguments.get(argument_name)
    if isinstance(asked, (int, str)) and asked:
        return int(asked)
    return fallback


def _texts_of(arguments: ToolArguments, argument_name: str) -> list[str]:
    asked = arguments.get(argument_name)
    return _mcp.each_of(str(asked) if isinstance(asked, int) else asked)


def _map_ask(arguments: ToolArguments, out_dir: str) -> str:
    map_path = os.path.join(out_dir, "framework_map.md")
    asked = _texts_of(arguments, "words") or [""]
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
    phrases = _texts_of(arguments, "phrase") or [""]
    limit = _asked_number(arguments, "limit", _HIT_BUDGET)
    room = _mcp.batch_share(limit, len(phrases), 5)
    return _mcp.batch_joined([(phrase, _mapper.find_text(out_dir, phrase, room))
                              for phrase in phrases])


def _map_at(arguments: ToolArguments, out_dir: str) -> str:
    map_path = os.path.join(out_dir, "framework_map.md")
    places = _texts_of(arguments, "place") or [""]
    room = _mcp.batch_share(_ANSWER_BUDGET, len(places), 1500)
    return _mcp.batch_joined([(piece, _ask.definition_at(map_path, piece, room)) for piece in places])


def _map_context(arguments: ToolArguments, out_dir: str) -> str:
    map_path = os.path.join(out_dir, "framework_map.md")
    wanted = _texts_of(arguments, "name") or [""]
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
    handler = _MAP_HANDLERS.get(symbol_name)
    if handler is None and hasattr(_ask, _ASK_ATTRIBUTE_FOR_TOOL.get(symbol_name, "")):
        handler = _MAP_HANDLERS_NEEDING_ASK_ATTRIBUTE[symbol_name]
    if handler is None:
        return f"no tool named {symbol_name!r}"
    return handler(arguments, out_dir)


_GREP_TOOLS: list[JsonObject] = [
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
    root = os.path.realpath(repo)
    full = os.path.realpath(os.path.join(root, path or "."))
    return full if full == root or full.startswith(root + os.sep) else None


def _walk(root: str) -> Iterator[str]:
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
    start = max(1, _whole_argument(arguments, "start", 1))
    end = _whole_argument(arguments, "end", start + 200)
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
    handler = _GREP_HANDLERS.get(symbol_name)
    if handler is None:
        return f"no tool named {symbol_name!r}"
    return handler(arguments, os.path.realpath(repo))


_SYSTEM = ("You answer questions about one repository. Use the tools to find "
           "the answer, then state it. Be exact and be brief: give the file, "
           "line, name or scenario asked for, with no commentary around it. "
           "If several answers apply, list them all.")


def _scored(answer: str, expected: list[str]) -> bool:
    return all(str(error) in answer for error in expected)


def _tool_arguments(raw_input: JsonValue | None) -> ToolArguments:
    arguments: ToolArguments = {}
    if not isinstance(raw_input, dict):
        return arguments
    for argument_name, argument_value in raw_input.items():
        if argument_value is None or isinstance(argument_value, (str, int)):
            arguments[argument_name] = argument_value
        elif isinstance(argument_value, list) and all(isinstance(list_element, str) for list_element in argument_value):
            arguments[argument_name] = [str(list_element) for list_element in argument_value]
    return arguments


type Arm = tuple[str, list[JsonObject], Callable[[str, ToolArguments], str]]


def _one_arm(client: AnthropicClient, model: str, tools: list[JsonObject],
             run_tool: Callable[[str, ToolArguments], str], question: AgentQuestion,
             *, max_turns: int) -> AgentOutcome:
    messages: list[AgentMessage] = [{"role": "user", "content": question["question"]}]
    tokens_in = tokens_out = calls = 0
    content = ""
    for _ in range(max_turns):
        response = client.messages.create(
            model=model, max_tokens=4096, system=_SYSTEM,
            tools=tools, messages=messages,
        )
        usage = response.usage
        if usage is not None:
            tokens_in += usage.input_tokens or 0
            tokens_out += usage.output_tokens or 0
        dumped_blocks = [block.model_dump() for block in response.content]
        content = "\n".join(str(block.get("text")) for block in dumped_blocks if block.get("type") == "text")
        uses = [block for block in dumped_blocks if block.get("type") == "tool_use"]
        if not uses:
            break
        messages.append({"role": "assistant", "content": response.content})
        result_list: list[ToolResultBlock] = []
        for use in uses:
            calls += 1
            body_text = run_tool(str(use.get("name")), _tool_arguments(use.get("input")))
            result_list.append({"type": "tool_result", "tool_use_id": str(use.get("id")),
                            "content": body_text[:20000] or "(empty)"})
        messages.append({"role": "user", "content": result_list})
    return AgentOutcome(answer=content, correct=_scored(content, question["expected"]),
                        tokens_in=tokens_in, tokens_out=tokens_out, tool_calls=calls)


def run_agent(out_dir: str, repo: str, number: int, seed: int, model: str,
              *, json_path: str, max_turns: int) -> int:
    if not ANTHROPIC_API_KEY:
        print("wawe-eval --agent calls the Claude API and found no key: set "
              "ANTHROPIC_API_KEY in the environment and run it again. Nothing "
              "was sent.", file=sys.stderr)
        return 2
    if anthropic_module is None:
        print("wawe-eval --agent needs the anthropic package, which the core "
              "does not depend on: pip install 'where-are-we[eval-agent]'.",
              file=sys.stderr)
        return 2

    questions = agent_questions(out_dir, repo, number, seed)
    if not questions:
        print(f"no questions with known answers in {out_dir}: the map has no "
              "definitions, callers, tags or routes.", file=sys.stderr)
        return 2

    client = anthropic_module.Anthropic()
    arms: tuple[Arm, ...] = (
        ("map", _map_tools(), lambda symbol_name, arguments: _run_map_tool(symbol_name, arguments, out_dir)),
        ("grep", _GREP_TOOLS, lambda entry_name, argument_list: _run_grep_tool(entry_name, argument_list, repo)),
    )
    result_list: list[AgentRow] = []
    for question in questions:
        for arm, tools, run_tool in arms:
            outcome = _one_arm(client, model, tools, run_tool, question, max_turns=max_turns)
            result_list.append(AgentRow(
                answer=outcome["answer"], correct=outcome["correct"],
                tokens_in=outcome["tokens_in"], tokens_out=outcome["tokens_out"],
                tool_calls=outcome["tool_calls"], arm=arm, kind=question["kind"],
                key=question["key"], question=question["question"],
                expected=question["expected"]))
        _write_agent_json(json_path, model, out_dir, repo, seed,
                          planned=len(questions), result_list=result_list, arms=arms)

    summaries = _write_agent_json(json_path, model, out_dir, repo, seed,
                                  planned=len(questions), result_list=result_list, arms=arms)
    headers = ("arm", "questions", "correct", "accuracy", "tokens_in",
               "tokens_out", "tool_calls")
    summary_cells = [_summary_cells(summary) for summary in summaries]
    widths = [max(len(heading), *(len(cells[column]) for cells in summary_cells))
              for column, heading in enumerate(headers)]
    print("  ".join(heading_text.rjust(width) for heading_text, width in zip(headers, widths, strict=True)))
    for cells in summary_cells:
        print("  ".join(cell.rjust(width) for cell, width in zip(cells, widths, strict=True)))
    print(f"wrote {json_path}")
    return 0


def _summary_cells(summary: ArmSummary) -> list[str]:
    return [summary["arm"], str(summary["questions"]), str(summary["correct"]),
            str(summary["accuracy"]), str(summary["tokens_in"]),
            str(summary["tokens_out"]), str(summary["tool_calls"])]


def _write_agent_json(json_path: str, model: str, out_dir: str, repo: str,
                      seed: int, *, planned: int, result_list: list[AgentRow],
                      arms: tuple[Arm, ...]) -> list[ArmSummary]:
    summaries: list[ArmSummary] = []
    for arm, _, _ in arms:
        mine = [outcome for outcome in result_list if outcome["arm"] == arm]
        correct = sum(1 for reply in mine if reply["correct"])
        summaries.append(ArmSummary(
            arm=arm, questions=len(mine), correct=correct,
            accuracy=round(correct / len(mine), 4) if mine else 0.0,
            tokens_in=sum(completed["tokens_in"] for completed in mine),
            tokens_out=sum(outcome["tokens_out"] for outcome in mine),
            tool_calls=sum(outcome["tool_calls"] for outcome in mine)))
    report = {"model": model, "map": out_dir, "repo": repo, "seed": seed,
              "questions": planned, "asked": len(result_list) // max(1, len(arms)),
              "complete": len(result_list) == planned * len(arms),
              "results": result_list, "arms": summaries}
    scratch = json_path + ".tmp"
    with open(scratch, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, sort_keys=True)
    os.replace(scratch, json_path)
    return summaries


class EvalArguments(argparse.Namespace):
    map: str | None
    output_dir: str | None
    questions: int
    budgets: str
    seed: int
    tool: str
    assert_from: int
    max_more: int
    json: bool
    graph: bool
    agent: bool
    repo: str | None
    model: str
    agent_json: str
    max_turns: int


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="wawe-eval",
        description="Does the budget lose answers? Recall of a budgeted map "
                    "answer against the whole answer, and an optional agent A/B.",
    )
    parser.add_argument("--map", default=None, metavar="OUT_DIR",
                        help="the directory holding framework_map.md/.json")
    parser.add_argument("--out", dest="output_dir", default=None, metavar="OUT_DIR",
                        help="same as --map, spelled the way --agent's brief spells it")
    parser.add_argument("--questions", type=int, default=100,
                        help="how many questions to ask (default 100)")
    parser.add_argument("--budgets", default="350,1500,12000",
                        help="comma separated byte budgets (default 350,1500,12000)")
    parser.add_argument("--seed", type=int, default=0,
                        help="seed for the question sample (default 0)")
    parser.add_argument("--tool", default="ask", choices=("ask", "context"),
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
    arguments = parser.parse_args(argv, namespace=EvalArguments())

    out_dir = arguments.map or arguments.output_dir
    if not out_dir:
        parser.error("--map (or --out) is required: the directory holding the map")
    if not os.path.exists(os.path.join(out_dir, "framework_map.md")):
        print(f"no framework_map.md in {out_dir}", file=sys.stderr)
        return 2

    if arguments.graph:
        graph = graph_report(out_dir)
        if arguments.json:
            print(json.dumps(graph, indent=2, sort_keys=True))
        else:
            print_graph(graph)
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
