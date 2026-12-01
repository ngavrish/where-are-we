#!/bin/sh
set -u
input=$(cat 2>/dev/null || true)
cwd=$(printf '%s' "$input" | python3 -c 'import sys,json
try: print(json.load(sys.stdin).get("cwd",""))
except Exception: print("")' 2>/dev/null)
[ -n "$cwd" ] || cwd=$PWD

emit() {
  python3 -c 'import sys,json
print(json.dumps({"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":sys.argv[1]}}))' "$1"
}

if ! command -v where-are-we >/dev/null 2>&1; then
  emit "where-are-we (the repository map) is not installed, so this session has no map and the map tools will not answer. Install it once, outside this session: pipx install where-are-we   (or: uv tool install where-are-we). Until then search the repository as usual."
  exit 0
fi

[ -d "$cwd" ] && [ -w "$cwd" ] || exit 0

out="$cwd/.wawe"
head=$(git -C "$cwd" rev-parse HEAD 2>/dev/null || echo "")
built=$(cat "$out/.built-at" 2>/dev/null || echo "")
if [ ! -f "$out/framework_map.md" ] || { [ -n "$head" ] && [ "$head" != "$built" ]; }; then
  ( cd "$cwd" && where-are-we --repo . --out .wawe --quiet >/dev/null 2>&1 ) || exit 0
  if [ -n "$head" ]; then
    tmp="$out/.built-at.$$.tmp"
    printf '%s' "$head" > "$tmp" && mv "$tmp" "$out/.built-at"
  fi
fi
[ -f "$out/.gitignore" ] || printf '*\n' > "$out/.gitignore"

ptr=$(cd "$cwd" && where-are-we --repo . --out .wawe --pointer 2>/dev/null || true)
[ -n "$ptr" ] || exit 0
emit "$ptr

The same map is on MCP in this session (server where-are-we): tools ask, find, defines, at, context, rank, affected, reaches, unreached, path, range, dead, hot, sections, callers, callees, impact, more. Prefer them to the CLI and to grep: one call, a list of words or names, and only the rows that mention them come back. Where an answer says it left something out it ends with a handle like (more:rows:...); pass that to more rather than asking again for a bigger answer."
