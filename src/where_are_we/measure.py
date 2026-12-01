
from __future__ import annotations

import argparse
import collections
import glob
import json
import math
import os
import re
import statistics
import sys
from datetime import datetime
from typing import TYPE_CHECKING

from where_are_we.model import AskLogSummary, JsonObject, JsonValue, SessionSummary

if TYPE_CHECKING:
    from collections.abc import Iterable


class _Arguments(argparse.Namespace):
    sessions: str | None
    since: str | None
    json: bool
    ask_log: str | None


_SEARCH_COMMAND = re.compile(
    r"^(?:cd\s+\S+\s*&&\s*)?(grep|rg|find|ls|ag|ack|fd|tree)\b"
)


def _classify(symbol_name: str, tool_input: JsonValue) -> str:
    command = tool_input.get("command", "") if isinstance(tool_input, dict) else ""
    if not isinstance(command, str):
        command = ""
    if "where-are-we" in symbol_name or "where_are_we" in symbol_name:
        return "map"
    if symbol_name == "Bash" and "where-are-we --" in command:
        return "map"
    if symbol_name in ("Grep", "Glob"):
        return "search"
    if symbol_name == "Bash" and _SEARCH_COMMAND.match(command.strip()):
        return "search"
    if symbol_name == "Read":
        return "read"
    return "other"


def _tool_uses(message: JsonObject) -> tuple[list[tuple[str, JsonValue]], int]:
    content = message.get("content")
    if not isinstance(content, list):
        return [], 0
    collected: list[tuple[str, JsonValue]] = []
    skipped = 0
    for block in content:
        if not (isinstance(block, dict) and block.get("type") == "tool_use"):
            continue
        name_section = block.get("name")
        if not isinstance(name_section, str) or not name_section:
            skipped += 1
            continue
        collected.append((name_section, block.get("input") or {}))
    return collected, skipped


def _parse_session(path: str) -> tuple[SessionSummary, int]:
    turns = 0
    searches = 0
    map_calls = 0
    reads = 0
    first_map_call_turn: int | None = None
    first_other_turn: int | None = None
    skipped = 0
    with open(path, encoding="utf-8", errors="replace") as handle:
        for raw_text in handle:
            text_line = raw_text.strip()
            if not text_line:
                continue
            try:
                event: JsonValue = json.loads(text_line)
            except ValueError:
                skipped += 1
                continue
            if not isinstance(event, dict) or event.get("type") != "assistant":
                continue
            message = event.get("message")
            if not isinstance(message, dict):
                continue
            turns += 1
            uses, tool_skips = _tool_uses(message)
            skipped += tool_skips
            kinds = [_classify(number, index) for number, index in uses]
            if "map" in kinds:
                map_calls += kinds.count("map")
                if first_map_call_turn is None:
                    first_map_call_turn = turns
            searches += kinds.count("search")
            reads += kinds.count("read")
            if first_other_turn is None and "other" in kinds:
                first_other_turn = turns
    orientation_turns = (first_other_turn - 1) if first_other_turn is not None else turns
    summary = SessionSummary(
        session=os.path.basename(path),
        turns=turns,
        searches=searches,
        map_calls=map_calls,
        reads=reads,
        first_map_call_turn=first_map_call_turn,
        orientation_turns=orientation_turns,
    )
    return summary, skipped


def _summarise_with_skips(paths: list[str]) -> tuple[list[SessionSummary], int]:
    map_rows: list[SessionSummary] = []
    skipped_total = 0
    for path in paths:
        map_row, skipped = _parse_session(path)
        map_rows.append(map_row)
        skipped_total += skipped
    return map_rows, skipped_total


def summarise(paths: list[str]) -> list[SessionSummary]:
    map_rows, _ = _summarise_with_skips(paths)
    return map_rows


def _default_session_files() -> list[str]:
    return glob.glob(os.path.expanduser("~/.claude/projects/*/*.jsonl"))


def _session_files(sessions_dir: str | None) -> list[str]:
    if sessions_dir is None:
        return _default_session_files()
    return glob.glob(os.path.join(sessions_dir, "*.jsonl"))


def _median(value_list: Iterable[int]) -> float | None:
    ordered_values = list(value_list)
    return statistics.median(ordered_values) if ordered_values else None


_HEADERS = [
    "session", "turns", "searches", "map_calls", "reads",
    "first_map_call_turn", "orientation_turns",
]


def _summary_cells(summary: SessionSummary) -> list[str]:
    return [str(summary["session"]), str(summary["turns"]), str(summary["searches"]),
            str(summary["map_calls"]), str(summary["reads"]),
            str(summary["first_map_call_turn"]), str(summary["orientation_turns"])]


def _median_cells(map_rows: list[SessionSummary]) -> list[str]:
    first_turns = [outcome["first_map_call_turn"] for outcome in map_rows
                   if outcome["first_map_call_turn"] is not None]
    return ["median",
            str(_median(reply["turns"] for reply in map_rows)),
            str(_median(reply["searches"] for reply in map_rows)),
            str(_median(reply["map_calls"] for reply in map_rows)),
            str(_median(reply["reads"] for reply in map_rows)),
            str(_median(first_turns)),
            str(_median(reply["orientation_turns"] for reply in map_rows))]


def _print_table(map_rows: list[SessionSummary]) -> None:
    display_rows = [_summary_cells(map_row) for map_row in map_rows]
    if map_rows:
        display_rows.append(_median_cells(map_rows))
    widths = [len(heading) for heading in _HEADERS]
    for cells in display_rows:
        widths = [max(width, len(cell)) for width, cell in zip(widths, cells, strict=True)]

    def fmt(cells: list[str]) -> str:
        return "  ".join(cell.ljust(width) for cell, width in zip(cells, widths, strict=True))

    print(fmt(_HEADERS))
    for cells in display_rows:
        print(fmt(cells))


def _percentile(sorted_vals: list[int], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    entry_key = (len(sorted_vals) - 1) * pct
    lower_index, upper_index = math.floor(entry_key), math.ceil(entry_key)
    if lower_index == upper_index:
        return float(sorted_vals[int(entry_key)])
    return (sorted_vals[lower_index] * (upper_index - entry_key)) + (sorted_vals[upper_index] * (entry_key - lower_index))


def ask_log_summary(path: str) -> AskLogSummary:
    tokens: list[int] = []
    by_tool: collections.Counter[str] = collections.Counter()
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        lines = []
    for raw_line in lines:
        text_line = raw_line.strip()
        if not text_line:
            continue
        try:
            map_row: JsonValue = json.loads(text_line)
        except ValueError:
            continue
        if not isinstance(map_row, dict):
            continue
        token_count = map_row.get("tokens", 0)
        tool_name = map_row.get("tool", "?")
        if not isinstance(token_count, int) or not isinstance(tool_name, str):
            continue
        tokens.append(token_count)
        by_tool[tool_name] += 1
    if not tokens:
        return AskLogSummary(n=0, median_tokens=0, p95_tokens=0, max_tokens=0,
                             by_tool={})
    ordered = sorted(tokens)
    return AskLogSummary(
        n=len(tokens),
        median_tokens=round(statistics.median(ordered)),
        p95_tokens=round(_percentile(ordered, 0.95)),
        max_tokens=max(ordered),
        by_tool=dict(by_tool),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="wawe-measure",
        description="Turns, searches and map calls per session, from Claude Code agent transcripts.",
    )
    parser.add_argument(
        "--sessions", default=None,
        help="directory of *.jsonl transcripts (default: every ~/.claude/projects/*/ directory)",
    )
    parser.add_argument(
        "--since", default=None,
        help="only sessions whose file was modified on or after this date (YYYY-MM-DD)",
    )
    parser.add_argument("--json", action="store_true", help="print the rows as JSON, no table")
    parser.add_argument(
        "--ask-log", default=None, metavar="DIR",
        help="print the size of every map answer logged under DIR/.wawe-ask.log "
             "instead: n, median/p95/max tokens, and how many came from each tool",
    )
    arguments = parser.parse_args(argv, namespace=_Arguments())

    if arguments.ask_log:
        summary = ask_log_summary(os.path.join(arguments.ask_log, ".wawe-ask.log"))
        if arguments.json:
            print(json.dumps(summary))
        else:
            print(f"n={summary['n']}  median_tokens={summary['median_tokens']}  "
                  f"p95_tokens={summary['p95_tokens']}  max_tokens={summary['max_tokens']}  "
                  f"by_tool={summary['by_tool']}")
        return 0

    paths = sorted(_session_files(arguments.sessions))
    if arguments.since:
        cutoff = datetime.strptime(arguments.since, "%Y-%m-%d").timestamp()
        paths = [path_item for path_item in paths if os.path.getmtime(path_item) >= cutoff]

    map_rows, skipped = _summarise_with_skips(paths)

    if arguments.json:
        print(json.dumps(map_rows))
    else:
        _print_table(map_rows)

    if skipped:
        print(f"skipped {skipped} unparsable lines", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
