#!/bin/bash
set -u
root=$(git rev-parse --show-toplevel)
cd "$root" || exit 1
PY=${PY:-$(command -v python3.12 || command -v python3)}
failed=()
step() {
  local name=$1; shift
  echo "== $name"
  "$@" || failed+=("$name")
}

step "ruff and mypy ratchet" "$PY" tools/lint.py
step "no new comments" "$PY" tools/comment_lint.py
step "names in added lines say what they hold, output is English" "$PY" tools/naming_lint.py

if [ ${#failed[@]} -gt 0 ]; then
  echo "CI LINT RED: ${failed[*]}"
  exit 1
fi
echo "CI LINT GREEN"
