#!/usr/bin/env python3
import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], check=True, capture_output=True, text=True).stdout.strip())
BASELINE = ROOT / "tools" / "lint-baseline.json"
MYPY_LINE = re.compile(r"^.+?:\d+: error: .*\[(?P<code>[a-z-]+)\]$")


USAGE_EXIT_CODE = 2


def executable(tool: str) -> str:
    located = shutil.which(tool)
    if located is None:
        sys.exit(f"LINT RED: {tool} is not installed (pip install -r tools/lint-requirements.txt). A check that does not run is not a pass.")
    return located


def ruff_counts() -> dict[str, int]:
    run = subprocess.run([executable("ruff"), "check", "--no-cache", "--output-format", "json", "."], capture_output=True, text=True, cwd=ROOT, check=False)
    counts: dict[str, int] = {}
    for violation in json.loads(run.stdout or "[]"):
        rule_key = "ruff-" + (violation.get("code") or "syntax")
        counts[rule_key] = counts.get(rule_key, 0) + 1
    return counts


def mypy_counts() -> dict[str, int]:
    run = subprocess.run([executable("mypy"), "--no-site-packages", "--no-incremental"], capture_output=True, text=True, cwd=ROOT, check=False)
    counts: dict[str, int] = {}
    for output_line in run.stdout.splitlines():
        matched = MYPY_LINE.match(output_line)
        if matched:
            rule_key = "mypy-" + matched["code"]
            counts[rule_key] = counts.get(rule_key, 0) + 1
        elif run.returncode == USAGE_EXIT_CODE:
            print(output_line)
    if run.returncode == USAGE_EXIT_CODE:
        sys.exit("LINT RED: mypy did not run (above)")
    return counts


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", action="store_true", help="record the current counts as the ratchet")
    options = parser.parse_args()
    counts = {**ruff_counts(), **mypy_counts()}
    counts = dict(sorted(counts.items()))
    if options.baseline:
        BASELINE.write_text(json.dumps(counts, indent=2) + "\n")
        print(f"baseline written: {sum(counts.values())} findings in {len(counts)} rules")
        return 0
    recorded = json.loads(BASELINE.read_text()) if BASELINE.exists() else {}
    grown = {rule: (recorded.get(rule, 0), count) for rule, count in counts.items() if count > recorded.get(rule, 0)}
    fell = {rule: (before, counts.get(rule, 0)) for rule, before in recorded.items() if counts.get(rule, 0) < before}
    for rule, (before, now) in sorted(grown.items()):
        print(f"  grew    {rule}: {before} -> {now}  (run `ruff check` or `mypy` and fix the new ones)")
    for rule, (before, now) in sorted(fell.items()):
        print(f"  fell    {rule}: {before} -> {now}")
    if grown:
        print(f"LINT RED: {len(grown)} rule(s) grew. Debt can be paid, never taken on.")
        return 1
    if fell:
        print("LINT GREEN, and debt was paid: run `python3 tools/lint.py --baseline` and commit it so the ratchet tightens.")
        return 1
    print(f"LINT GREEN: {sum(counts.values())} findings, none new")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
