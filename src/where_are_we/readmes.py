"""Give every directory a README, written from what is actually in it.

The framework map reads a directory's README as that directory explaining
itself, which beats anything inferred — but only where a README exists, and in
this suite twenty content directories had none. Rather than let an agent guess
what `Base/Misc` or `steps/data_steps` is for, each directory gets a stub built
from its own contents: how many step phrases it declares and a sample, which
classes it defines, what its scripts say their usage is, the first line of each
module docstring.

Nothing here is invented: every line is derived from the files in the directory.
A human can then correct the one sentence at the top, which is the sentence
worth a human's time.
"""

from __future__ import annotations

import argparse
import ast
import os
import pathlib
import re
import sys

SKIP = {".git", ".venv", "node_modules", "__pycache__", ".runs", ".pytest_cache"}
CODE = (".py", ".feature", ".sh", ".sql")


MAX_PHRASES = 12


def _steps(path: str) -> list[str]:
    try:
        tree = ast.parse(pathlib.Path(path).read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return []
    collected = []
    for tree_node in ast.walk(tree):
        if not isinstance(tree_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in tree_node.decorator_list:
            if isinstance(dec, ast.Call) and dec.args:
                symbol_name = getattr(dec.func, "id", "") or getattr(dec.func, "attr", "")
                if symbol_name.lower() in {"step", "given", "when", "then"}:
                    first_item = dec.args[0]
                    if isinstance(first_item, ast.Constant) and isinstance(first_item.value, str):
                        collected.append(first_item.value)
    return collected


def describe(dir_name: str) -> str | None:
    files = sorted(file_path for file_path in os.listdir(dir_name)
                   if os.path.isfile(os.path.join(dir_name, file_path)) and file_path.endswith(CODE))
    if not files:
        return None
    title = os.path.basename(dir_name) or "."
    lines = [f"# `{title}`", "",
             "<!-- Written from the contents of this directory. Replace the line",
             "     below with one sentence a newcomer needs; the rest is derived. -->",
             "", "TODO: one sentence on what this directory is for.", ""]

    phrases, classes, docs, usages, scenarios = [], [], [], [], []
    for file_path in files:
        path_item = os.path.join(dir_name, file_path)
        if file_path.endswith(".py"):
            phrases += [(file_path, token_text) for token_text in _steps(path_item)]
            try:
                tree = ast.parse(pathlib.Path(path_item).read_text(encoding="utf-8", errors="replace"))
                document = ast.get_docstring(tree)
                if document:
                    docs.append((file_path, document.strip().splitlines()[0][:160]))
                classes += [(file_path, number.name) for number in tree.body if isinstance(number, ast.ClassDef)]
            except (OSError, SyntaxError):
                pass
        elif file_path.endswith(".feature"):
            try:
                body_text = pathlib.Path(path_item).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            scenarios.append((file_path, len(re.findall(r"^\s*Scenario(?: Outline)?:", body_text, re.MULTILINE))))
        elif file_path.endswith(".sh"):
            try:
                with open(path_item, encoding="utf-8", errors="replace") as handle:
                    heading = handle.read(1200)
            except OSError:
                continue
            usage_list = [text_line.lstrip("# ").rstrip() for text_line in heading.splitlines()[:16]
                 if text_line.startswith("#") and ("usage" in text_line.lower() or ".sh " in text_line)]
            if usage_list:
                usages.append((file_path, usage_list[0][:140]))

    lines += [(f"Contents: {len(files)} files "
              f"({', '.join(sorted({os.path.splitext(file_path)[1] for file_path in files}))})."), ""]
    if phrases:
        lines += [f"## Step phrases ({len(phrases)})", ""]
        for file_path, token_text in phrases[:12]:
            lines.append(f"- `{file_path}` — {token_text}")
        if len(phrases) > MAX_PHRASES:
            lines.append(f"- … {len(phrases) - 12} more")
        lines.append("")
    if scenarios:
        lines += ["## Feature files", ""]
        for file_path, number in scenarios[:20]:
            lines.append(f"- `{file_path}` — {number} scenarios")
        lines.append("")
    if classes:
        lines += ["## Classes", ""]
        for file_path, candidate in classes[:20]:
            lines.append(f"- `{candidate}` in `{file_path}`")
        lines.append("")
    if usages:
        lines += ["## Scripts", ""]
        for file_path, usage_list in usages[:20]:
            lines.append(f"- `{file_path}` — {usage_list}")
        lines.append("")
    if docs:
        lines += ["## Module docstrings, first line", ""]
        for file_path, document in docs[:20]:
            lines.append(f"- `{file_path}` — {document}")
        lines.append("")
    return "\n".join(lines)


def main(argv: list | None = None) -> int:
    """Offer a repository the READMEs it is missing.

    Nothing is written unless asked: the default lists what would be written.
    Until 0.12.3 this entry point parsed no arguments at all - `--help` ran it,
    and with AGENT_REPO set it wrote files into that tree without a word.
    """
    arg_parser = argparse.ArgumentParser(
        prog="wawe-readmes",
        description="Draft a README.md for every directory that lacks one, from what "
                    "the directory holds. Lists by default; writes only with --write.")
    arg_parser.add_argument("--repo", default=os.getenv("AGENT_REPO") or ".",
                    help="the repository to walk (default: $AGENT_REPO or the current directory)")
    arg_parser.add_argument("--write", action="store_true",
                    help="write the drafts; without it, only list what would be written")
    arg_parser.add_argument("--quiet", action="store_true", help="no per-file lines, only the count")
    arguments = arg_parser.parse_args(argv)

    repo = os.path.abspath(arguments.repo)
    if not os.path.isdir(repo):
        print(f"no such directory: {repo}", file=sys.stderr)
        return 2
    verb = "wrote" if arguments.write else "would write"
    count = 0
    for base, dirs, _ in os.walk(repo):
        dirs[:] = [element for element in dirs if element not in SKIP]
        target = os.path.join(base, "README.md")
        if os.path.exists(target):
            continue
        content = describe(base)
        if not content:
            continue
        if arguments.write:
            with open(target, "w", encoding="utf-8") as handle:
                handle.write(content)
        count += 1
        if not arguments.quiet:
            print(verb, os.path.relpath(target, repo))
    print(f"{count} README files {'written' if arguments.write else 'would be written'}"
          + ("" if arguments.write else " (add --write to write them)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
