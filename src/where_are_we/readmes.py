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
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if isinstance(dec, ast.Call) and dec.args:
                name = getattr(dec.func, "id", "") or getattr(dec.func, "attr", "")
                if name.lower() in {"step", "given", "when", "then"}:
                    a = dec.args[0]
                    if isinstance(a, ast.Constant) and isinstance(a.value, str):
                        out.append(a.value)
    return out


def describe(d: str) -> str | None:
    files = sorted(f for f in os.listdir(d)
                   if os.path.isfile(os.path.join(d, f)) and f.endswith(CODE))
    if not files:
        return None
    title = os.path.basename(d) or "."
    lines = [f"# `{title}`", "",
             "<!-- Written from the contents of this directory. Replace the line",
             "     below with one sentence a newcomer needs; the rest is derived. -->",
             "", "TODO: one sentence on what this directory is for.", ""]

    phrases, classes, docs, usages, scenarios = [], [], [], [], []
    for f in files:
        p = os.path.join(d, f)
        if f.endswith(".py"):
            phrases += [(f, t) for t in _steps(p)]
            try:
                tree = ast.parse(pathlib.Path(p).read_text(encoding="utf-8", errors="replace"))
                doc = ast.get_docstring(tree)
                if doc:
                    docs.append((f, doc.strip().splitlines()[0][:160]))
                classes += [(f, n.name) for n in tree.body if isinstance(n, ast.ClassDef)]
            except (OSError, SyntaxError):
                pass
        elif f.endswith(".feature"):
            try:
                body = pathlib.Path(p).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            scenarios.append((f, len(re.findall(r"^\s*Scenario(?: Outline)?:", body, re.MULTILINE))))
        elif f.endswith(".sh"):
            try:
                with open(p, encoding="utf-8", errors="replace") as handle:
                    head = handle.read(1200)
            except OSError:
                continue
            u = [text_line.lstrip("# ").rstrip() for text_line in head.splitlines()[:16]
                 if text_line.startswith("#") and ("usage" in text_line.lower() or ".sh " in text_line)]
            if u:
                usages.append((f, u[0][:140]))

    lines += [(f"Contents: {len(files)} files "
              f"({', '.join(sorted({os.path.splitext(f)[1] for f in files}))})."), ""]
    if phrases:
        lines += [f"## Step phrases ({len(phrases)})", ""]
        for f, t in phrases[:12]:
            lines.append(f"- `{f}` — {t}")
        if len(phrases) > MAX_PHRASES:
            lines.append(f"- … {len(phrases) - 12} more")
        lines.append("")
    if scenarios:
        lines += ["## Feature files", ""]
        for f, n in scenarios[:20]:
            lines.append(f"- `{f}` — {n} scenarios")
        lines.append("")
    if classes:
        lines += ["## Classes", ""]
        for f, c in classes[:20]:
            lines.append(f"- `{c}` in `{f}`")
        lines.append("")
    if usages:
        lines += ["## Scripts", ""]
        for f, u in usages[:20]:
            lines.append(f"- `{f}` — {u}")
        lines.append("")
    if docs:
        lines += ["## Module docstrings, first line", ""]
        for f, doc in docs[:20]:
            lines.append(f"- `{f}` — {doc}")
        lines.append("")
    return "\n".join(lines)


def main(argv: list | None = None) -> int:
    """Offer a repository the READMEs it is missing.

    Nothing is written unless asked: the default lists what would be written.
    Until 0.12.3 this entry point parsed no arguments at all - `--help` ran it,
    and with AGENT_REPO set it wrote files into that tree without a word.
    """
    import argparse

    ap = argparse.ArgumentParser(
        prog="wawe-readmes",
        description="Draft a README.md for every directory that lacks one, from what "
                    "the directory holds. Lists by default; writes only with --write.")
    ap.add_argument("--repo", default=os.getenv("AGENT_REPO") or ".",
                    help="the repository to walk (default: $AGENT_REPO or the current directory)")
    ap.add_argument("--write", action="store_true",
                    help="write the drafts; without it, only list what would be written")
    ap.add_argument("--quiet", action="store_true", help="no per-file lines, only the count")
    args = ap.parse_args(argv)

    repo = os.path.abspath(args.repo)
    if not os.path.isdir(repo):
        print(f"no such directory: {repo}", file=sys.stderr)
        return 2
    verb = "wrote" if args.write else "would write"
    count = 0
    for base, dirs, _ in os.walk(repo):
        dirs[:] = [x for x in dirs if x not in SKIP]
        target = os.path.join(base, "README.md")
        if os.path.exists(target):
            continue
        text = describe(base)
        if not text:
            continue
        if args.write:
            with open(target, "w", encoding="utf-8") as fh:
                fh.write(text)
        count += 1
        if not args.quiet:
            print(verb, os.path.relpath(target, repo))
    print(f"{count} README files {'written' if args.write else 'would be written'}"
          + ("" if args.write else " (add --write to write them)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
