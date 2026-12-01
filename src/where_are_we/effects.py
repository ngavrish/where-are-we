
import argparse
import json
import re
from collections.abc import Iterable

SCHEMA = "where-are-we-effects/1"

ORDER = ["read", "writes-map-dir", "writes-repo", "writes-config", "network"]

EFFECTS = {
    "-h": "read",
    "--help": "read",
    "--repo": "read",
    "--product": "read",
    "--also": "read",
    "--rules": "read",
    "--for": "read",
    "--only": "read",
    "--skip": "read",
    "--max-lines": "read",
    "--quiet": "read",
    "--ask": "read",
    "--more": "read",
    "--defines": "read",
    "--at": "read",
    "--context": "read",
    "--rank": "read",
    "--files": "read",
    "--limit": "read",
    "--callers": "read",
    "--callees": "read",
    "--impact": "read",
    "--impact-depth": "read",
    "--affected": "read",
    "--changed": "read",
    "--affected-format": "read",
    "--affected-depth": "read",
    "--affected-out": "writes-repo",
    "--reaches": "read",
    "--unreached": "read",
    "--path": "read",
    "--path-depth": "read",
    "--range": "read",
    "--dead": "read",
    "--hot": "read",
    "--sections": "read",
    "--cost": "read",
    "--pointer": "read",
    "--mcp": "read",
    "--lsp": "read",
    "--corpus": "read",
    "--no-semantic": "read",
    "--effects": "read",
    "--json": "read",
    "--dry-run": "read",
    "--diff": "writes-map-dir",
    "--out": "writes-map-dir",
    "--html": "writes-map-dir",
    "--ctags": "writes-map-dir",
    "--force": "writes-map-dir",
    "--watch": "writes-map-dir",
    "--agent-file": "writes-repo",
    "--export": "writes-repo",
    "--init": "writes-repo",
    "--docs": "writes-repo",
    "--install-hook": "writes-config",
    "--specs": "network",
    "--spec-cmd": "network",
    "--spec-source": "network",
    "--spec-depth": "network",
    "--spec-limit": "network",
    "--runs-api": "network",
}

NOTES = {
    "read": "answers from what is already there. The flags that answer from a "
            "map (--ask, --more, --callers, --callees, --impact, --defines, "
            "--at, --context, --affected, --changed, --reaches, "
            "--unreached, --path, --range, --dead, --hot, --rank, "
            "--sections, --cost) "
            "append one line to <out>/.wawe-ask.log unless WAWE_ASK_LOG=0; "
            "nothing else is written, and nothing outside <out> is.",
    "writes-map-dir": "writes the map files and the parse cache under --out.",
    "writes-repo": "writes into the repository being mapped: a manifest, an "
                   "agent file, the READMEs a directory has none of, and the "
                   "files --export and --affected-out were told to write, "
                   "which are at whatever path the caller named.",
    "writes-config": "writes where a tool other than this one reads: "
                     ".git/hooks, ~/.claude/settings.json, "
                     "~/.codex/config.toml, a Cursor rule, a Gemini setting.",
    "network": "goes off this machine: a tracker fetch, a runs API.",
}

NO_MAP_BUILD = frozenset({
    "-h", "--help", "--effects", "--dry-run", "--ask", "--more", "--callers",
    "--callees", "--impact", "--defines", "--at", "--rank", "--sections",
    "--pointer", "--mcp", "--lsp", "--init", "--install-hook", "--specs",
    "--cost", "--export", "--context", "--affected", "--changed",
    "--reaches", "--unreached", "--path", "--range", "--dead", "--hot",
})

BUILD = "build"

UNKNOWN = "unknown"


def worst(classes: Iterable[str]) -> str:
    matches = [candidate for candidate in classes if candidate in ORDER]
    return max(matches, key=ORDER.index) if matches else ORDER[0]


def option_strings(parser: argparse.ArgumentParser) -> list[str]:
    collected: set[str] = set()
    for help_line in parser.format_help().splitlines():
        if help_line.startswith("  -"):
            stripped = help_line.strip()
            gap = re.search(r"\s{2,}", stripped)
            invocation = stripped[:gap.start()] if gap else stripped
            collected.update(spelling.split(" ")[0] for spelling in invocation.split(", "))
    return sorted(collected)


def flags_in(argv: Iterable[str], known: Iterable[str]) -> list[str]:
    known = list(known)
    collected: list[str] = []
    for arg in argv:
        if arg == "--":
            break
        if not arg.startswith("-") or arg == "-":
            continue
        symbol_name = arg.split("=", 1)[0]
        if symbol_name not in known and symbol_name.startswith("--"):
            hits = [entry_key for entry_key in known if entry_key.startswith(symbol_name)]
            if len(hits) == 1:
                symbol_name = hits[0]
        if symbol_name not in collected:
            collected.append(symbol_name)
    return collected


def classify(argv: Iterable[str], known: Iterable[str] | None = None) -> tuple[str, list[tuple[str, str]]]:
    flags = flags_in(argv, known if known is not None else sorted(EFFECTS))
    reasons = [(file_path, EFFECTS.get(file_path, UNKNOWN)) for file_path in flags]
    if not any(file_entry in NO_MAP_BUILD for file_entry in flags):
        reasons.append((BUILD, "writes-map-dir"))
    return worst(candidate for _f, candidate in reasons), reasons


def table() -> dict[str, str | dict[str, str] | list[str]]:
    return {"schema": SCHEMA, "flags": dict(sorted(EFFECTS.items())),
            "order": list(ORDER), "notes": dict(NOTES)}


def as_json() -> str:
    return json.dumps(table(), indent=2) + "\n"


def as_text() -> str:
    width = max(len(file_path) for file_path in EFFECTS)
    lines = [SCHEMA, " < ".join(ORDER), ""]
    lines += [f"{flag:<{width}}  {cls}" for flag, cls in sorted(EFFECTS.items())]
    lines.append("")
    lines += [f"{cls}: {NOTES[cls]}" for cls in ORDER]
    lines.append("")
    lines.append("A command line naming none of "
                 + ", ".join(sorted(NO_MAP_BUILD))
                 + " builds the map into --out.")
    return "\n".join(lines) + "\n"
