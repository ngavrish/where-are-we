#!/bin/sh
set -u
[ "${WAWE_STRICT:-0}" = "1" ] || exit 0
input=$(cat 2>/dev/null || true)
python3 - "$input" <<'PY'
import json, os, re, sys
try:
    d = json.loads(sys.argv[1])
except Exception:
    sys.exit(0)
tool = d.get("tool_name", "")
args = d.get("tool_input") or {}
cwd = d.get("cwd") or os.getcwd()
if not os.path.exists(os.path.join(cwd, ".wawe", "framework_map.md")):
    sys.exit(0)
searching = tool in ("Grep", "Glob")
if tool == "Bash":
    cmd = str(args.get("command", ""))
    m = re.match(r"^\s*(?:\w+=\S*\s+)*(grep|rg|ag|find|fd|ack)(?=\s|$)", cmd)
    searching = bool(m)
    if searching and m.group(1) == "find" and re.search(
            r"-delete\b|-(?:exec|execdir|ok|okdir)\s+"
            r"(?:rm|mv|cp|chmod|chown|touch|sed|unlink|truncate|dd)\b", cmd):
        searching = False
if not searching:
    sys.exit(0)
print(json.dumps({"hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "permissionDecision": "deny",
    "permissionDecisionReason": (
        "This repository has a map; ask it instead of searching. Where a name "
        "is defined: where-are-we defines(name=[...]). What a line is inside: "
        "at(place=[...]). Everything about one name at once: "
        "context(name=[...]). Where a phrase lives: "
        "find(phrase=[...]). Anything else: ask(words=[...]). Lists, so ask for "
        "everything in one call. (WAWE_STRICT=1 refuses repository searches.)")}}))
PY
