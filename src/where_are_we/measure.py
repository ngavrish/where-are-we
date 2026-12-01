"""Turns and searches per session, counted from Claude Code agent transcripts.

A session under `~/.claude/projects/<project>/<session>.jsonl` is one JSON
object per line: "assistant", "user" and other event types ("summary",
"system", "queue-operation", "attachment", ...) share the file, and only
"assistant" lines carry the tool calls an agent made. This module counts, per
session, how many turns (assistant messages) it took, how many of those
turns were spent looking around (`Grep`/`Glob`, a `Bash` search command, or
this project's own map tools) versus doing something else (an edit, a write,
a test run), and how many turns went by before the first non-looking-around
action - the numbers behind "orientation replaced by one --ask" in the
README.

Nothing here reads a whole transcript into memory at once beyond one file's
lines; a session can run to tens of thousands of lines.

`ask_log_summary()` is a second, unrelated report over a different file:
`ask.log_answer` writes one line per map answer to `.wawe-ask.log`, and this
reduces that log to the numbers a README row can quote instead of promising -
median, worst case, and which tool asked for it. `--ask-log DIR` prints it.
"""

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

# A Bash command counts as a search when it starts with one of these words,
# optionally after "cd <dir> &&" (an agent moving into a directory first).
_SEARCH_COMMAND = re.compile(
    r"^(?:cd\s+\S+\s*&&\s*)?(grep|rg|find|ls|ag|ack|fd|tree)\b"
)


def _classify(symbol_name: str, tool_input: dict) -> str:
    """Classify one tool_use block as "map", "search", "read" or "other"."""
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


def _tool_uses(message: dict) -> tuple[list[tuple[str, dict]], int]:
    """The (name, input) pairs of every tool_use block in one message, and
    the count of blocks skipped for carrying no usable name - a transcript
    is a third-party file across many versions, and one odd block should
    not cost the whole session's classification. A missing `input` is not
    one of those: it defaults to {}, same as it always has."""
    content = message.get("content")
    if not isinstance(content, list):
        return [], 0
    collected = []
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


def _parse_session(path: str) -> tuple[dict, int]:
    """One session's summary dict, and the count of lines that did not parse."""
    turns = 0
    searches = 0
    map_calls = 0
    reads = 0
    first_map_call_turn = None
    first_other_turn = None
    skipped = 0
    with open(path, encoding="utf-8", errors="replace") as handle:
        for raw_text in handle:
            text_line = raw_text.strip()
            if not text_line:
                continue
            try:
                event = json.loads(text_line)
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
    summary = {
        "session": os.path.basename(path),
        "turns": turns,
        "searches": searches,
        "map_calls": map_calls,
        "reads": reads,
        "first_map_call_turn": first_map_call_turn,
        "orientation_turns": orientation_turns,
    }
    return summary, skipped


def _summarise_with_skips(paths: list[str]) -> tuple[list[dict], int]:
    map_rows = []
    skipped_total = 0
    for path in paths:
        map_row, skipped = _parse_session(path)
        map_rows.append(map_row)
        skipped_total += skipped
    return map_rows, skipped_total


def summarise(paths: list[str]) -> list[dict]:
    """One summary dict per session file in `paths`, in the order given."""
    map_rows, _ = _summarise_with_skips(paths)
    return map_rows


def _default_session_files() -> list[str]:
    return glob.glob(os.path.expanduser("~/.claude/projects/*/*.jsonl"))


def _session_files(sessions_dir: str | None) -> list[str]:
    if sessions_dir is None:
        return _default_session_files()
    return glob.glob(os.path.join(sessions_dir, "*.jsonl"))


def _median(value_list) -> float | None:
    value_list = list(value_list)
    return statistics.median(value_list) if value_list else None


def _median_row(map_rows: list[dict]) -> dict:
    map_row = {"session": "median"}
    for lookup_key in ("turns", "searches", "map_calls", "reads", "orientation_turns"):
        map_row[lookup_key] = _median(reply[lookup_key] for reply in map_rows)
    map_row["first_map_call_turn"] = _median(
        outcome["first_map_call_turn"] for outcome in map_rows if outcome["first_map_call_turn"] is not None
    )
    return map_row


_HEADERS = [
    "session", "turns", "searches", "map_calls", "reads",
    "first_map_call_turn", "orientation_turns",
]


def _print_table(map_rows: list[dict]) -> None:
    display_rows = [*map_rows, _median_row(map_rows)] if map_rows else []
    widths = {heading: len(heading) for heading in _HEADERS}
    for map_row in display_rows:
        for heading in _HEADERS:
            widths[heading] = max(widths[heading], len(str(map_row.get(heading, ""))))

    def fmt(value_list: dict) -> str:
        return "  ".join(str(value_list.get(heading, "")).ljust(widths[heading]) for heading in _HEADERS)

    print(fmt({heading: heading for heading in _HEADERS}))
    for map_row in display_rows:
        print(fmt(map_row))


def _percentile(sorted_vals: list, pct: float) -> float:
    """Linear-interpolation percentile, the way most stats libraries define
    it, without pulling one in for four lines of arithmetic."""
    if not sorted_vals:
        return 0.0
    entry_key = (len(sorted_vals) - 1) * pct
    lower_index, upper_index = math.floor(entry_key), math.ceil(entry_key)
    if lower_index == upper_index:
        return float(sorted_vals[int(entry_key)])
    return (sorted_vals[lower_index] * (upper_index - entry_key)) + (sorted_vals[upper_index] * (entry_key - lower_index))


def ask_log_summary(path: str) -> dict:
    """Median, p95 and max token size of every logged answer, plus how many
    came from each tool. A missing or empty log summarises to all zeros -
    there is nothing wrong with a run that never asked."""
    tokens, by_tool = [], collections.Counter()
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
            map_row = json.loads(text_line)
        except ValueError:
            continue
        tokens.append(map_row.get("tokens", 0))
        by_tool[map_row.get("tool", "?")] += 1
    if not tokens:
        return {"n": 0, "median_tokens": 0, "p95_tokens": 0, "max_tokens": 0,
                "by_tool": {}}
    ordered = sorted(tokens)
    return {
        "n": len(tokens),
        "median_tokens": round(statistics.median(ordered)),
        "p95_tokens": round(_percentile(ordered, 0.95)),
        "max_tokens": max(ordered),
        "by_tool": dict(by_tool),
    }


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
    arguments = parser.parse_args(argv)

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
