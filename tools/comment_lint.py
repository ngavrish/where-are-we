#!/usr/bin/env python3
import ast
import io
import subprocess
import sys
import tokenize
from collections import Counter

HASH_PRAGMAS = ("-*-", "coding:", "coding=", "noqa", "type:", "pragma", "pylint:", "fmt:", "ruff:", "shellcheck", "syntax=")
SLASH_PRAGMAS = ("go:", "+build", "nolint", "eslint", "@ts-")
SLASH = {".go", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".java", ".kt", ".c", ".h", ".cc", ".cpp", ".rs", ".swift", ".css", ".scss"}
HASH = {".sh", ".bash", ".zsh", ".yml", ".yaml", ".toml", ".cfg", ".ini", ".conf", ".rb", ".pl", ".r", ".tf", ".hcl"}
HASH_NAMES = {"Dockerfile", "Makefile", "Caddyfile"}


def pragma(comment_text: str) -> bool:
    stripped = comment_text.strip()
    if stripped.startswith("#!"):
        return True
    if stripped.startswith("#"):
        return stripped[1:].strip().startswith(HASH_PRAGMAS)
    if stripped.startswith("//"):
        return stripped[2:].strip().startswith(SLASH_PRAGMAS)
    return False


def git(*git_args: str) -> str:
    return subprocess.run(["git", *git_args], check=True, capture_output=True, text=True).stdout


def base() -> str:
    ref = sys.argv[1] if len(sys.argv) > 1 else "origin/main"
    return git("merge-base", "HEAD", ref).strip()


def changed(merge_base: str) -> list[str]:
    return git("diff", "--name-only", "--diff-filter=AM", merge_base, "HEAD").splitlines()


def at_head(path: str) -> str:
    return git("show", f"HEAD:{path}")


def hunks(merge_base: str, path: str) -> tuple[set[int], Counter]:
    added, removed, new_line_no = set(), Counter(), 0
    for diff_line in git("diff", "-U0", merge_base, "HEAD", "--", path).splitlines():
        if diff_line.startswith("@@"):
            new_line_no = int(diff_line.split()[2][1:].split(",")[0])
        elif diff_line.startswith("+") and not diff_line.startswith("+++"):
            added.add(new_line_no)
            new_line_no += 1
        elif diff_line.startswith("-") and not diff_line.startswith("---"):
            removed[diff_line[1:].strip()] += 1
    return added, removed


def python_comments(file_text: str) -> set[int]:
    lines = set()
    try:
        for tok in tokenize.generate_tokens(io.StringIO(file_text).readline):
            if tok.type == tokenize.COMMENT and not pragma(tok.string):
                lines.add(tok.start[0])
        tree = ast.parse(file_text)
    except (SyntaxError, tokenize.TokenError):
        return lines
    for ast_node in ast.walk(tree):
        if isinstance(ast_node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and ast_node.body:
            first = ast_node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                lines.update(range(first.lineno, first.end_lineno + 1))
    return lines


def marked(source_line: str, mark: str) -> bool:
    stripped = source_line.strip()
    if stripped.startswith(mark) or (mark == "//" and stripped.startswith(("/*", "*"))):
        return not pragma(stripped)
    mark_at = source_line.find(" " + mark)
    return mark_at >= 0 and not any(quote in source_line[:mark_at] for quote in "\"'`") and not pragma(source_line[mark_at + 1:])


def other_comments(file_text: str, mark: str) -> set[int]:
    return {line_no for line_no, source_line in enumerate(file_text.splitlines(), 1) if marked(source_line, mark)}


def kind(path: str) -> str:
    file_name = path.rsplit("/", 1)[-1]
    ext = "." + file_name.rsplit(".", 1)[-1] if "." in file_name else ""
    if ext == ".py":
        return "py"
    if ext in SLASH:
        return "//"
    if ext in HASH or file_name in HASH_NAMES or file_name.startswith("Dockerfile") or at_head(path).startswith("#!"):
        return "#"
    return ""


def main() -> int:
    merge_base = base()
    new_comments = 0
    for path in changed(merge_base):
        comment_mark = kind(path)
        if not comment_mark:
            continue
        file_text = at_head(path)
        comment_lines = python_comments(file_text) if comment_mark == "py" else other_comments(file_text, comment_mark)
        added, removed = hunks(merge_base, path)
        lines_at_head = file_text.splitlines()
        for line_number in sorted(comment_lines & added):
            comment = lines_at_head[line_number - 1].strip()
            if removed[comment]:
                removed[comment] -= 1
                continue
            new_comments += 1
            print(f"{path}:{line_number}: {comment[:120]}")
    if new_comments:
        print(f"COMMENTS RED: {new_comments} new comment line(s). New code carries no comments; why a change was made goes in the commit message.")
        return 1
    print("COMMENTS GREEN: no new comment lines")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
