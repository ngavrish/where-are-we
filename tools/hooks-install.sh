#!/bin/sh
set -e
root=$(git rev-parse --show-toplevel)
cd "$root"
chmod +x .githooks/* tools/ci_lint.sh
git config core.hooksPath .githooks
echo "hooks: core.hooksPath -> .githooks"
if ! command -v ruff >/dev/null 2>&1 || ! command -v mypy >/dev/null 2>&1; then
  echo "note: ruff and mypy must be on PATH: pip install -r tools/lint-requirements.txt"
fi
