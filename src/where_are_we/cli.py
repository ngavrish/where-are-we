
import argparse
import contextlib
import html as html_mod
import io
import json
import os
import re
import sys
import time
from collections.abc import Callable
from typing import NamedTuple, NoReturn, TextIO

from where_are_we import ask as _ask
from where_are_we import effects, graph, hooks, lsp, mcp, specs
from where_are_we import readmes as _readmes
from where_are_we import semantic as _sem
from where_are_we._mapper import state
from where_are_we._mapper.build import build, declares_rows, sort_xrefs
from where_are_we._mapper.declare import spans_index
from where_are_we._mapper.render import (
    CTAGS_NAME,
    _cap_sections,
    brief,
    changed_since,
    cost,
    ctags,
    digest,
    export,
    for_audience,
    meaning_tail,
    pointer,
)
from where_are_we._mapper.state import DEFINITIONS, INDEXED
from where_are_we._mapper.walk import (
    _PARSE_CACHE_FILE,
    _config,
    _load_parse_cache,
    _product_roots,
    _write_atomic,
    _write_atomic_group,
    config_synonyms,
    content_root,
    fingerprint,
    redact_document,
    skipped,
)
from where_are_we.ask import (
    AFFECTED_BUDGET,
    GRAPH_BUDGET,
    IMPACT_MAX_DEPTH,
    RANK_LIMIT,
    affected_answer,
    ask,
    callees_line,
    callers,
    context,
    dead_answer,
    definition_at,
    file_list,
    hot_answer,
    impact,
    log_answer,
    map_heads,
    path_answer,
    range_answer,
    rank_lines,
    reaches_answer,
    selection_lines,
    spans_for,
    unreached_answer,
)
from where_are_we.graph import UNREACHED_LIMIT
from where_are_we.model import (
    SURVIVABLE_FAILURES,
    IndexDocument,
    JsonObject,
    JsonValue,
    MapDocument,
    load_json,
    parse_json,
)

EDGE_ENDS = 2


class Arguments(argparse.Namespace):
    repo: str | None
    repo_root: str = ""
    out_dir: str
    product: str
    rules: str
    runs_api: str | None
    init: bool
    agent_file: str
    install_hook: str
    audience: str
    only: str
    skip: str
    max_lines: int
    diff: bool
    also: str
    docs: str | None
    watch: int
    html: bool
    ctags: bool
    force: bool
    quiet: bool
    ask: str
    more_handle: str
    defines: str
    at_place: str
    context_name: str
    rank_files: str | None
    files: str
    limit: int
    callers: str
    callees: str
    impact: str
    impact_depth: int
    affected: str
    changed: str | None
    affected_format: str
    affected_out: str
    affected_depth: int
    reaches: str
    unreached: bool
    call_path: str
    path_depth: int
    range_name: str
    dead: bool
    hot: bool
    specs: str | None
    spec_cmd: str
    spec_source: str
    spec_depth: int
    spec_limit: int
    mcp: bool
    lsp: bool
    pointer: bool
    sections: bool
    cost: int | None
    export: str | None
    corpus: list[str]
    no_semantic: bool
    effects: bool
    json: bool
    dry_run: bool


def _read_stdin() -> str:
    stdin: TextIO = sys.stdin
    return stdin.read()


def _unique(names: list[str]) -> list[str]:
    kept_names: set[str] = set()
    ordered: list[str] = []
    for candidate_name in names:
        if candidate_name not in kept_names:
            kept_names.add(candidate_name)
            ordered.append(candidate_name)
    return ordered


def _write_error(exc: OSError, fallback: str = "") -> int:
    failed_name: str | bytes | None = exc.filename
    path = re.sub(r"\.\d+\.tmp$", "", str(failed_name or fallback))
    print(f"framework_map: cannot write {path}: {exc.strerror or exc}",
          file=sys.stderr)
    return 1


INDEX_NAME = "framework_map_index.json"


def map_index(map_doc: MapDocument) -> IndexDocument:
    index: IndexDocument = {"schema": map_doc["schema"], "repo": map_doc["repo"],
                            "content_root": map_doc["content_root"]}
    if "fingerprint" in map_doc:
        index["fingerprint"] = map_doc["fingerprint"]
    index["features"] = map_doc["features"]
    index["steps"] = map_doc["steps"]
    index["feature_links"] = map_doc["feature_links"]
    index["testids"] = map_doc["testids"]
    index["helpers"] = map_doc["helpers"]
    return index


def _write_map_files(out_dir: str, json_text: str, md_text: str,
                     brief_text: str, index_text: str = "") -> None:
    _write_atomic_group([
        (os.path.join(out_dir, "framework_map.json"), json_text),
        (os.path.join(out_dir, "framework_map_brief.md"), brief_text),
        (os.path.join(out_dir, "framework_map.md"), md_text),
    ] + ([(os.path.join(out_dir, INDEX_NAME), index_text)] if index_text else []))


def _write_artifacts(out_dir: str, map_doc: MapDocument, arguments: Arguments) -> None:
    os.makedirs(out_dir, exist_ok=True)
    map_json = json.dumps(map_doc, indent=2)
    map_md = digest(map_doc)
    content = for_audience(brief(map_doc), arguments.audience)

    if arguments.only or arguments.skip:
        keep = [element.strip().lower() for element in arguments.only.split(",") if element.strip()]
        drop = [member.strip().lower() for member in arguments.skip.split(",") if member.strip()]
        out_lines, current_ok = [], True
        for text_line in content.splitlines():
            if text_line.startswith("## "):
                title = text_line[3:].lower()
                current_ok = (not keep or any(entry_key in title for entry_key in keep)) \
                    and not any(dir_name in title for dir_name in drop)
            elif text_line.startswith("# "):
                current_ok = True
            if current_ok:
                out_lines.append(text_line)
        content = "\n".join(out_lines) + "\n"
    if arguments.max_lines and content.count("\n") > arguments.max_lines:
        content = _cap_sections(content, arguments.max_lines)
    _write_map_files(out_dir, map_json, map_md, content,
                     json.dumps(map_index(map_doc), indent=2))
    if arguments.html:
        body_html = []
        for text_line in content.splitlines():
            if text_line.startswith("## "):
                body_html.append(f"<h2>{html_mod.escape(text_line[3:])}</h2>")
            elif text_line.startswith("# "):
                body_html.append(f"<h1>{html_mod.escape(text_line[2:])}</h1>")
            elif text_line.startswith("- "):
                body_html.append(f"<li>{html_mod.escape(text_line[2:])}</li>")
            elif text_line.strip():
                body_html.append(f"<p>{html_mod.escape(text_line)}</p>")
        html = ("<!doctype html><meta charset=utf-8><title>where are we</title>"
                "<style>body{max-width:60rem;margin:3rem auto;padding:0 1rem;"
                "font:15px/1.6 ui-sans-serif,system-ui,sans-serif;color:#111}"
                "h1{font-size:1.7rem}h2{font-size:1.05rem;margin-top:2.2rem;"
                "border-bottom:1px solid #ddd;padding-bottom:.3rem}"
                "li{margin:.15rem 0}code{background:#f4f4f4;padding:0 .2em;border-radius:3px}"
                "@media(prefers-color-scheme:dark){body{background:#111;color:#eee}"
                "h2{border-color:#333}code{background:#222}}</style>"
                + "\n".join(body_html))
        _write_atomic(os.path.join(out_dir, "framework_map.html"), html)
    if arguments.ctags:
        _write_atomic(os.path.join(out_dir, CTAGS_NAME), ctags(map_doc, out_dir))
    if arguments.agent_file:
        start, end = "<!-- where-are-we:start -->", "<!-- where-are-we:end -->"
        block = f"{start}\n{content}{end}\n"
        try:
            with open(arguments.agent_file, encoding="utf-8") as handle:
                current = handle.read()
        except OSError:
            current = ""
        if start in current and end in current:
            current = re.sub(re.escape(start) + r".*?" + re.escape(end), block.rstrip("\n"),
                         current, flags=re.DOTALL)
        else:
            current = (current.rstrip() + "\n\n" if current.strip() else "") + block
        os.makedirs(os.path.dirname(os.path.abspath(arguments.agent_file)), exist_ok=True)
        _write_atomic(arguments.agent_file, current)


def init_manifest(repo: str, map_doc: MapDocument) -> str:
    path = os.path.join(repo, ".framework-map.json")
    if os.path.exists(path):
        return f"{path} exists, left alone"
    skeleton = {
        "name": os.path.basename(os.path.abspath(repo)),
        "purpose": "TODO: one sentence on what this suite tests.",
        "layers": dict(map_doc.get("layers") or {}),
        "product_src": _product_roots(),
        "entry_points": dict.fromkeys(list((map_doc.get("entry_points") or {}).keys())[:6], "TODO: what this runs"),
        "conventions": ["TODO: the rules a newcomer must not break."],
        "notes": "",
    }
    _write_atomic(path, json.dumps(skeleton, indent=2, ensure_ascii=False))
    return f"wrote {path}"


def propose_docs(repo: str, map_doc: MapDocument, *, apply: bool = False) -> list[tuple[str, str, str]]:
    planned: list[tuple[str, str, str]] = []

    for base, dirs, _files in os.walk(repo):
        dirs[:] = [dir_name for dir_name in dirs if not skipped(base, dir_name)]
        target = os.path.join(base, "README.md")
        if os.path.exists(target):
            continue
        content = _readmes.describe(base)
        if not content:
            continue
        planned.append((os.path.relpath(target, repo), content,
                        "explains what this directory holds"))

    manifest = os.path.join(repo, ".framework-map.json")
    if not os.path.exists(manifest):
        proposed = {
            "name": os.path.basename(os.path.abspath(repo)),
            "purpose": "TODO: one sentence on what this repository is.",
            "layers": dict(map_doc.get("layers") or {}),
            "product_src": _product_roots(),
            "conventions": ["TODO: the rules a newcomer must not break."],
        }
        planned.append((".framework-map.json",
                        json.dumps(proposed, indent=2, ensure_ascii=False) + "\n",
                        ("lets this repository state its own vocabulary, which then "
                        "wins over anything guessed")))

    agent_file = os.path.join(repo, "AGENTS.md")
    if not os.path.exists(agent_file):
        planned.append(("AGENTS.md",
                        "<!-- where-are-we:start -->\n"
                        + pointer(os.path.join(os.getenv("RUN_DIR", "."),
                                               "framework_map.md"))
                        + "<!-- where-are-we:end -->\n",
                        ("a pointer to the map, where every agent harness already "
                        "looks — the map itself stays on disk")))

    arch = os.path.join(repo, "docs", "ARCHITECTURE.md")
    if not os.path.exists(arch):
        pieces = ["# Architecture", "",
                 ("Assembled from the tree by `where-are-we`. Correct it freely: "
                 "the sections below are derived, the sentences are yours."), ""]
        if map_doc.get("languages"):
            pieces += ["## Made of", "",
                      ", ".join(f"{key_item} ({value_item})" for key_item, value_item in list(map_doc["languages"].items())[:10]), ""]
        if map_doc.get("layers"):
            pieces += ["## Layers", ""] + [f"- **{entry_key}** — {entry_value}" for entry_key, entry_value in map_doc["layers"].items()] + [""]
        if map_doc.get("entry"):
            pieces += ["## Entry points", ""] + \
                [f"- {entry_key}: {', '.join(str(element)[:60] for element in entry_value[:6])}"
                 for entry_key, entry_value in list(map_doc["entry"].items())[:8]] + [""]
        if map_doc.get("routes_served"):
            pieces += ["## HTTP surface", ""] + [f"- {outcome}" for outcome in map_doc["routes_served"][:30]] + [""]
        if map_doc.get("models"):
            pieces += ["## Data model", ""] + \
                [f"- `{entry_key}`: {', '.join(entry_value[:10])}" for entry_key, entry_value in list(map_doc["models"].items())[:15]] + [""]
        if map_doc.get("import_graph"):
            pieces += ["## How the packages depend on each other", ""] + \
                [f"- `{entry_key}` → {', '.join(entry_value)}" for entry_key, entry_value in map_doc["import_graph"].items()] + [""]
        planned.append(("docs/ARCHITECTURE.md", "\n".join(pieces),
                        "one page a person can read before touching anything"))

    if apply:
        for rel, content, _why in planned:
            path = os.path.join(repo, rel)
            os.makedirs(os.path.dirname(path) or repo, exist_ok=True)
            _write_atomic(path, content)

    return planned


def install_hook(repo: str, kind: str, product: str, collected: str, agent_file: str) -> str:
    return hooks.install(repo, kind, product, collected, agent_file)


def _impact_depth(content: str) -> int:
    try:
        entry_value = int(content)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{content!r} is not a whole number") from None
    if not 1 <= entry_value <= IMPACT_MAX_DEPTH:
        raise argparse.ArgumentTypeError(
            f"must be from 1 to {IMPACT_MAX_DEPTH}, not {entry_value}")
    return entry_value


def _affected_depth(content: str) -> int:
    try:
        entry_value = int(content)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{content!r} is not a whole number") from None
    if not 1 <= entry_value <= graph.MAX_DEPTH:
        raise argparse.ArgumentTypeError(
            f"must be from 1 to {graph.MAX_DEPTH}, not {entry_value}")
    return entry_value


def _row_limit(content: str) -> int:
    try:
        entry_value = int(content)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{content!r} is not a whole number") from None
    if entry_value < 1:
        raise argparse.ArgumentTypeError(
            f"must be a positive integer, not {entry_value}")
    return entry_value


def _say_unknown(map_path: str, files: list[str]) -> None:
    missing = _ask.unknown_files(map_path, files)
    if missing:
        print("nothing indexed under " + ", ".join(repr(map_doc) for map_doc in missing),
              file=sys.stderr)


def _resolve_repo(given: str | None, collected: str | None) -> str:
    if given:
        return given
    env = os.getenv("AGENT_REPO")
    if env:
        return env
    out_abs = os.path.abspath(collected or ".")
    if os.path.basename(out_abs) == ".wawe":
        return os.path.dirname(out_abs)
    if os.path.isdir("/work"):
        return "/work"
    return os.getcwd()


def _reconfigure_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            with contextlib.suppress(ValueError, OSError):
                stream.reconfigure(errors="replace")


def build_parser() -> argparse.ArgumentParser:
    run_dir: str = os.getenv("RUN_DIR", ".")
    product_src: str = os.getenv("PRODUCT_SRC", "")
    rules_repo: str = os.getenv("RULES_REPO", "")
    runs_api_read: str = os.getenv("RUNS_API_READ", "")
    spec_roots: str = os.getenv("SPEC_ROOTS", "")
    spec_fetch_cmd: str = os.getenv("SPEC_FETCH_CMD", "")
    spec_source: str = os.getenv("SPEC_SOURCE", "cmd")
    hook_kinds: list[str] = ["git", "agent", "claude", "cursor", "codex", "gemini"]
    audiences: list[str] = ["author", "coder"]
    docs_modes: list[str] = ["plan", "write"]
    selection_formats: list[str] = ["behave", "pytest"]
    spec_sources: list[str] = ["cmd", "github", "linear"]
    no_corpora: list[str] = []
    arg_parser = argparse.ArgumentParser(
        prog="framework_map",
        description="Index a test framework into a map an agent can read: layers, "
                    "entry points, public API, steps, features, fixtures, env, CI, "
                    "duplicates, dead code and the product under test.",
        epilog="Examples:\n"
               "  framework_map.py --repo ~/work/my-suite --out /tmp/map\n"
               "  framework_map.py --repo . --product ../my-app/src --out .\n"
               "  framework_map.py --repo . --init      # write a starter .framework-map.json\n",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    arg_parser.add_argument("--repo", default=None,
                    help="the repository to index or answer about (default: "
                         "$AGENT_REPO; then the parent of a .wawe --out; then "
                         "/work if it exists; then the current directory)")
    arg_parser.add_argument("--out", dest="out_dir", metavar="OUT", default=run_dir,
                    help="where to write framework_map.{json,md} and the brief "
                         "(default: $RUN_DIR or the current directory)")
    arg_parser.add_argument("--product", default=product_src,
                    help="source roots of the application under test, comma separated; "
                         "without it, a test suite tries its sibling directories; a plain code repository does not; 'none' switches the guess off")
    arg_parser.add_argument("--rules", default=rules_repo,
                    help="a corpus of rules to list by name")
    arg_parser.add_argument("--runs-api", nargs="?", const=runs_api_read,
                    default=None,
                    help="read endpoint of a runs database, to carry what earlier runs "
                         "concluded. Bare, it takes $RUNS_API_READ")
    arg_parser.add_argument("--init", action="store_true",
                    help="write a starter .framework-map.json into the repository and exit")
    arg_parser.add_argument("--agent-file", default="",
                    help="also write the brief into a file an agent reads on its own: "
                         "AGENTS.md, CLAUDE.md, .cursorrules, .github/copilot-instructions.md — "
                         "the map is written between markers, so anything else in the file survives")
    arg_parser.add_argument("--install-hook",
                    choices=hook_kinds,
                    default="",
                    help="wire the map into something that already runs: git "
                         "hooks (post-checkout, post-merge, post-commit); claude "
                         "(agent is the same thing) for a SessionStart hook in "
                         "Claude Code; cursor, codex or gemini to point that "
                         "CLI's own conventions and MCP config at this repository")
    arg_parser.add_argument("--for", dest="audience", default="",
                    choices=audiences,
                    help="who the brief is for: author writes scenarios and needs the "
                         "vocabulary in full; coder edits the code behind them and needs "
                         "the layers, the public API and the overlaps, not fourteen "
                         "hundred phrases in its context window")
    arg_parser.add_argument("--only", default="",
                    help="comma separated section titles (substring match) to keep "
                         "in the brief — everything else is left in the full map")
    arg_parser.add_argument("--skip", default="",
                    help="comma separated section titles to drop from the brief")
    arg_parser.add_argument("--max-lines", type=int, default=0,
                    help="cap the brief at this many lines; the map itself is untouched")
    arg_parser.add_argument("--diff", action="store_true",
                    help="print what changed since the map already in --out: "
                         "the files that moved, then the keys, and exit")
    arg_parser.add_argument("--also", default="",
                    help="other repositories to fold into the same map, comma separated")
    arg_parser.add_argument("--docs", nargs="?", const="plan", choices=docs_modes,
                    help="offer the repository the documentation it lacks — a README in "
                         "every content directory, a manifest, an agent file and an "
                         "architecture page. Without an argument it only says what it "
                         "would write; 'write' creates them, and never overwrites")
    arg_parser.add_argument("--watch", type=int, default=0, metavar="SECONDS",
                    help="rebuild whenever the tree moves, checking every SECONDS")
    arg_parser.add_argument("--html", action="store_true",
                    help="also write framework_map.html — the brief, readable in a browser")
    arg_parser.add_argument("--ctags", action="store_true",
                    help="also write <out>/tags: every declaration the map "
                         "holds in universal-ctags format, sorted by name in "
                         "the C locale, with the kind, the line it starts on "
                         "and, where a parser knew it, the line it ends on. "
                         "vim, emacs, helix, kakoune and readtags read it with "
                         "no server running")
    arg_parser.add_argument("--force", action="store_true",
                    help="rebuild even when the existing map still matches the "
                         "repository (by default a map is built when it is missing "
                         "or the repository has moved, and skipped otherwise), and "
                         "read nothing from the parse cache while doing it: every "
                         "file is parsed again and the cache is rewritten from "
                         "what this build found. Use it when a file was restored "
                         "or copied with its timestamp kept (rsync --times, cp -p, "
                         "a build cache), which the cache cannot tell from no "
                         "change at all")
    arg_parser.add_argument("--quiet", action="store_true", help="no summary line")
    arg_parser.add_argument("--ask", default="", metavar="WORDS",
                    help="answer from an existing map instead of building one: "
                         "print the rows that mention these words, whole, with a "
                         "count of what was left out, and nothing else. Reads "
                         "framework_map.md under --out.")
    arg_parser.add_argument("--more", default="", dest="more_handle", metavar="HANDLE",
                    help="print what an answer left out, by the handle it "
                         "ended with: `--more 'more:rows:step-phrases:"
                         "invoice:12'`. Continues that same list where the "
                         "answer stopped and ends with the next handle if "
                         "there is more still. Reads the map under --out")
    arg_parser.add_argument("--defines", default="", metavar="NAME",
                    help="print every place NAME is declared: one line per "
                         "name, each home as `file:start-end (kind)`, in path "
                         "order. `-` for an end no parser knew. Reads "
                         "framework_map.json under --out")
    arg_parser.add_argument("--at", default="", dest="at_place", metavar="FILE:LINE",
                    help="print the whole definition that encloses that line, "
                         "the way a stack trace names it: the innermost one, "
                         "whole lines, cut to 12000 characters with a handle "
                         "for the rest. Reads framework_map.json under --out")
    arg_parser.add_argument("--context", default="", dest="context_name",
                    metavar="NAME",
                    help="print everything the map holds about NAME in one "
                         "answer: where it is declared, the map rows that "
                         "mention it, its callers, its callees and its "
                         "impact one hop out. The five reads --defines, "
                         "--ask, --callers, --callees and --impact do, in "
                         "one, each block on a fixed share of 12000 "
                         "characters with a handle for what it cut. Reads "
                         "the map under --out")
    arg_parser.add_argument("--rank", nargs="?", const="", default=None,
                    dest="rank_files", metavar="FILE[,FILE...]",
                    help="print the definitions this repository is built "
                         "around, best first, by PageRank over its own file "
                         "graph. Given files, the walk is personalised on "
                         "them: what to read when you are editing those. "
                         "`--ask WORDS` alongside it weighs the names in the "
                         "question ten times. Reads framework_map.json "
                         "under --out")
    arg_parser.add_argument("--files", default="", metavar="FILE[,FILE...]",
                    help="the files you are working in: on --ask, the rows "
                         "naming one of them are printed first inside every "
                         "section and the rest follow as usual. `-` reads a "
                         "newline separated list on stdin, which is what "
                         "`git diff --name-only` hands over")
    arg_parser.add_argument("--limit", type=_row_limit, default=0, metavar="N",
                    help="how many rows --rank, --dead and --hot print, and "
                         "how many definitions --unreached ranks "
                         f"(default {RANK_LIMIT} for --rank and --unreached, "
                         f"{graph.DEAD_LIMIT} files for --dead, "
                         f"{graph.HOT_LIMIT} for --hot)")
    arg_parser.add_argument("--callers", default="", metavar="NAME",
                    help="print who calls NAME, exactly: one `file:func` per "
                         "line, from the call graphs already in the map. "
                         "Case-sensitive, like the identifier itself. Reads "
                         "framework_map.json under --out")
    arg_parser.add_argument("--callees", default="", metavar="NAME",
                    help="print what NAME calls, the other direction of "
                         "--callers: every callee with the file it is defined "
                         "in, from the same graphs. Cross-file only. Reads "
                         "framework_map.json under --out")
    arg_parser.add_argument("--impact", default="", metavar="NAME",
                    help="print the blast radius of NAME: every `file:func` "
                         "that reaches it, grouped by how many calls away it "
                         "is. Cycles are walked once. Reads "
                         "framework_map.json under --out")
    arg_parser.add_argument("--impact-depth", type=_impact_depth, default=3,
                    metavar="N",
                    help="how many hops back --impact follows, 1 to 6 "
                         "(default 3)")
    arg_parser.add_argument("--affected", default="", metavar="FILE[,FILE...]",
                    help="print which tests a change to those files reaches: "
                         "the scenarios whose steps call into them, their "
                         "feature files, the routes and page objects reached, "
                         "and the files the graph holds no row for. Walks the "
                         "map's `xrefs` calls rows upward from what those "
                         "files declare. `-` reads a newline separated list "
                         "on stdin. Reads framework_map.json under --out")
    arg_parser.add_argument("--changed", nargs="?", const="HEAD", default=None,
                    metavar="REF",
                    help="the files `git diff --name-only REF` names in the "
                         "repository the map was built from (HEAD when REF is "
                         "left off), answered as --affected would answer "
                         "them, so a pipeline passes nothing")
    arg_parser.add_argument("--affected-format", dest="affected_format", default="",
                    choices=selection_formats,
                    help="print a runner's own selection instead of the "
                         "blocks: `behave` an include list, one pattern per "
                         "line for -i, or the tags where the map holds a tag "
                         "on the affected feature files alone; `pytest` the "
                         "node ids of the reached cases")
    arg_parser.add_argument("--affected-out", dest="affected_out", default="",
                    metavar="FILE",
                    help="write the --affected-format selection, and nothing "
                         "else, to FILE, and print the answer a person reads "
                         "to stdout. One argument pair or node id per line, "
                         "no first line and no head, so `xargs behave < FILE` "
                         "is all the parsing a pipeline does. FILE is empty, "
                         "zero bytes, when the change reaches nothing and "
                         "when nothing changed at all, so an empty file means "
                         "run nothing and never the previous run's selection. "
                         "Needs --affected-format")
    arg_parser.add_argument("--affected-depth", type=_affected_depth,
                    default=graph.DEFAULT_DEPTH, metavar="N",
                    help="how many call hops --affected follows upward, 1 to "
                         f"{graph.MAX_DEPTH} (default {graph.DEFAULT_DEPTH})")
    arg_parser.add_argument("--reaches", default="", metavar="NAME",
                    help="print which scenarios, pytest cases and routes "
                         "reach NAME: the other direction of --affected, "
                         "walked from that one name up the map's `xrefs` "
                         "calls rows to any depth, grouped by feature file "
                         "with the hop chain for the first scenario of each. "
                         "A class is answered by what is declared inside its "
                         "span. Reads framework_map.json under --out")
    arg_parser.add_argument("--unreached", action="store_true",
                    help="print the product definitions no test reaches: "
                         "every function and class in a file the map does "
                         "not name as suite that the walk down from the step "
                         "functions, the pytest cases and the other runners' "
                         "test files never arrives at, grouped by file and "
                         "ranked by the map's own rank. The first line says "
                         "how much of the call graph resolved, because that "
                         "is how much of this is untested rather than "
                         "unknown. --limit sets how many are ranked. Reads "
                         "framework_map.json under --out")
    arg_parser.add_argument("--path", dest="call_path", default="", metavar="A,B",
                    help="print the shortest call chain from A to B over the "
                         "map's `xrefs` calls rows, one hop per line with the "
                         "rule that placed each edge and the line the call is "
                         "on. Each endpoint is a name, or FILE:NAME where "
                         "several files declare it. Only cross-file calls are "
                         "in the graph. Reads framework_map.json under --out")
    arg_parser.add_argument("--path-depth", type=_affected_depth,
                    default=graph.DEFAULT_DEPTH, metavar="N",
                    help="how many call hops --path follows forward, 1 to "
                         f"{graph.MAX_DEPTH} (default {graph.DEFAULT_DEPTH})")
    arg_parser.add_argument("--range", dest="range_name", default="", metavar="NAME",
                    help="print every home of NAME as file:start-end kind, "
                         "the text of the shortest one, and the lines an "
                         "editor anchors on: the first, the last, and the one "
                         "after the last. A line this map redacted is "
                         "printed with a warning beside it: it is not the "
                         "line on disk, so an edit anchored there will not "
                         "match. An end of ? is a declaration this map could "
                         "not measure, and the row says why. Reads "
                         "framework_map.json under --out")
    arg_parser.add_argument("--dead", action="store_true",
                    help="print the definitions no `xrefs` calls row lands "
                         "on, grouped by file: a route handler, a step "
                         "function, an entry point and a test case are left "
                         "out, and the first line names the whole exclusion "
                         "list. Reads framework_map.json under --out")
    arg_parser.add_argument("--hot", action="store_true",
                    help="print the definitions with the most behind them "
                         "that also change the most: the map's own `rank` "
                         "score times the commits its most-changed-files "
                         "section records, both numbers shown. Reads "
                         "framework_map.json under --out")
    arg_parser.add_argument("--specs", nargs="?", const=spec_roots,
                    default=None,
                    help="ticket keys to map, comma separated: the tracker walked "
                         "once into spec_map.{json,md} so no session has to ask it "
                         "again. Bare, it takes $SPEC_ROOTS")
    arg_parser.add_argument("--spec-cmd", default=spec_fetch_cmd,
                    help="how to fetch one ticket as JSON; {key} is substituted. "
                         "This tool knows no tracker — the caller supplies the "
                         "source, as with everything else here. Ignored when "
                         "--spec-source is github or linear, which fill it in")
    arg_parser.add_argument("--spec-source", choices=spec_sources,
                    default=spec_source,
                    help="'cmd' (default) uses --spec-cmd as given. 'github' "
                         "builds the gh CLI command for the repo under --repo, "
                         "reading owner/name off its origin remote. 'linear' "
                         "builds the GraphQL call and needs LINEAR_API_KEY set")
    arg_parser.add_argument("--spec-depth", type=int, default=0,
                    help="how many hops from the roots to follow (default 2)")
    arg_parser.add_argument("--spec-limit", type=int, default=0,
                    help="how many tickets to fetch at most (default 60). A "
                         "tracker is a graph and a graph will happily hand over a "
                         "thousand; whatever is left out is named in the map")
    arg_parser.add_argument("--mcp", action="store_true",
                    help="serve the map over MCP on stdin/stdout instead of "
                         "answering once and exiting. Same index, same answers — "
                         "asked as a tool call rather than through a shell, so "
                         "the question and its answer do not land in the "
                         "conversation and get re-read on every turn after")
    arg_parser.add_argument("--lsp", action="store_true",
                    help="serve the map as a language server on stdin/stdout: "
                         "go to definition and workspace symbol search, "
                         "answered from the same index as --mcp, framed for "
                         "an editor instead of an agent")
    arg_parser.add_argument("--pointer", action="store_true",
                    help="print what belongs in a prompt: where the map is, what "
                         "sections it has, and how to ask it — never the map itself")
    arg_parser.add_argument("--sections", action="store_true",
                    help="list the section headings of an existing map and exit")
    arg_parser.add_argument("--cost", nargs="?", type=int, const=0, default=None,
                    metavar="THRESHOLD",
                    help="print what each section of an existing map costs to "
                         "carry: rows, bytes and tokens, heaviest first, with "
                         "a total. THRESHOLD hides every section under that "
                         "many bytes. With --json, the same table as JSON. "
                         "Reads framework_map.md under --out")
    arg_parser.add_argument("--export", default=None, metavar="FILE",
                    help="write the map as one self-contained file: what it "
                         "admits it is missing, what it indexed, its sections "
                         "and what each costs, then the brief. For a channel "
                         "with no filesystem - a PR comment, a paste. `-` "
                         "writes it to stdout, which is where a paste usually "
                         "comes from. Any other FILE is wherever the caller "
                         "says, which is why the effects table calls this "
                         "flag writes-repo")
    arg_parser.add_argument("--corpus", action="append", default=no_corpora, metavar="NAME=PATH",
                    help="an extra corpus for the semantic index: a markdown "
                         "file or a directory of md/mdc/txt (a rules corpus, a "
                         "runbook). Repeatable. Indexed beside the map when the "
                         "optional [semantic] extra is installed; ignored, "
                         "loudly, when it is not")
    arg_parser.add_argument("--no-semantic", action="store_true",
                    help="skip building the semantic index even when fastembed "
                         "is available")
    arg_parser.add_argument("--effects", action="store_true",
                    help="print what every flag of this tool does to the disk: "
                         "read, writes-map-dir, writes-repo, writes-config or "
                         "network. With --json, the same table as JSON, which "
                         "is also installed beside the code as effects.json. "
                         "With `-- <command line>`, the class of that command "
                         "line and the flags that gave it")
    arg_parser.add_argument("--json", action="store_true",
                    help="with --effects or --cost: print the table as JSON")
    arg_parser.add_argument("--dry-run", action="store_true",
                    help="print every path this command line would write, one "
                         "per line, and exit without writing any of them")
    return arg_parser


def _effects_command(arg_parser: argparse.ArgumentParser, argv: list[str]) -> int:
    cut = argv.index("--") if "--" in argv else len(argv)
    heading, remainder = argv[:cut], argv[cut + 1:]
    if not remainder:
        print(effects.as_json() if "--json" in heading else effects.as_text(), end="")
        return 0
    cls, reasons = effects.classify(remainder, effects.option_strings(arg_parser))
    refused = False
    with contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        try:
            arg_parser.parse_known_args(remainder)
        except SystemExit:
            refused = True
    if any(flag in ("-h", "--help") for flag, _why in reasons):
        refused = False
    print(cls)
    for symbol_name, why in reasons:
        print(f"{symbol_name} {why}")
    if refused:
        print("this command line does not parse")
    return 0


def _would(path: str) -> str:
    return f"would {'replace' if os.path.exists(path) else 'write'} {path}"


EXPORT_EMPTY = ("--export needs a path, or `-` for stdout; "
                "an empty one names no file")


def _missing_parents(path: str) -> list[str]:
    missing: list[str] = []
    base = os.path.dirname(os.path.abspath(path))
    while base and not os.path.exists(base):
        missing.append(base)
        parent = os.path.dirname(base)
        if parent == base:
            break
        base = parent
    return list(reversed(missing))


def _dry_run_answer(arguments: Arguments) -> int:
    out_dir = os.path.abspath(arguments.out_dir)
    if arguments.specs:
        for symbol_name in ("spec_map.json", "spec_map.md"):
            print(_would(os.path.join(out_dir, symbol_name)))
        return 0
    if arguments.affected_out:
        target = os.path.abspath(arguments.affected_out)
        for missing in _missing_parents(target):
            print(f"would create {missing}")
        print(_would(target))
        return 0
    if arguments.export is not None:
        if arguments.export == "-":
            print("nothing to write: --export - writes to stdout")
            return 0
        if not arguments.export.strip():
            print(EXPORT_EMPTY, file=sys.stderr)
            return 2
        target = os.path.abspath(arguments.export)
        for missing in _missing_parents(target):
            print(f"would create {missing}")
        print(_would(target))
        return 0
    named = [flag for flag, given in (
        ("--mcp", arguments.mcp), ("--lsp", arguments.lsp), ("--sections", arguments.sections),
        ("--pointer", arguments.pointer), ("--ask", arguments.ask),
        ("--more", arguments.more_handle), ("--callers", arguments.callers),
        ("--callees", arguments.callees), ("--impact", arguments.impact),
        ("--defines", arguments.defines), ("--at", arguments.at_place),
        ("--context", arguments.context_name), ("--affected", arguments.affected),
        ("--affected-out", arguments.affected_out),
        ("--changed", arguments.changed is not None),
        ("--reaches", arguments.reaches), ("--unreached", arguments.unreached),
        ("--path", arguments.call_path),
        ("--path", arguments.call_path), ("--range", arguments.range_name),
        ("--dead", arguments.dead), ("--hot", arguments.hot),
        ("--rank", arguments.rank_files is not None),
        ("--cost", arguments.cost is not None)) if given]
    print(f"nothing to write: {', '.join(named)} only read")
    return 0


def _dry_run(arguments: Arguments, repo: str) -> int:
    out_dir = os.path.abspath(arguments.out_dir)
    if arguments.docs:
        if arguments.docs != "write":
            print("nothing to write: --docs without `write` already only says "
                  "what it would write")
            return 0
        planned = propose_docs(repo, build(repo, out_dir=None), apply=False)
        if not planned:
            print("nothing to write: every directory already explains itself")
            return 0
        targets = [os.path.join(repo, rel) for rel, _text, _why in planned]
    elif arguments.install_hook:
        refusal = hooks.home_refusal(arguments.install_hook)
        if refusal:
            print(refusal)
            return 2
        targets = hooks.paths(repo, arguments.install_hook)
    elif arguments.init:
        targets = [os.path.join(repo, ".framework-map.json")]
    else:
        targets = [os.path.join(out_dir, _PARSE_CACHE_FILE),
                   os.path.join(out_dir, "framework_map.json"),
                   os.path.join(out_dir, "framework_map_brief.md"),
                   os.path.join(out_dir, "framework_map.md")]
        if arguments.html:
            targets.append(os.path.join(out_dir, "framework_map.html"))
        if arguments.ctags:
            targets.append(os.path.join(out_dir, CTAGS_NAME))
        if arguments.agent_file:
            targets.append(os.path.abspath(arguments.agent_file))
    for path in targets:
        print(_would(path))
    return 0


class _Question(NamedTuple):
    arguments: Arguments
    out_dir: str
    map_path: str


_QuestionHandler = Callable[[_Question], int]


def _answer_printed(out_dir: str, tool: str, words: str, answer: str, room: int) -> int:
    log_answer(out_dir, tool, words, answer, room)
    print(answer)
    return 0


def _pointer_command(question: _Question) -> int:
    changed = changed_since(os.path.abspath(question.arguments.repo_root), question.out_dir)
    print(pointer(question.map_path, changed=changed), end="")
    return 0


def _sections_command(question: _Question) -> int:
    try:
        answer = "\n".join(map_heads(question.map_path))
    except OSError as exc:
        print(f"no map at {question.map_path}: {exc}", file=sys.stderr)
        return 1
    return _answer_printed(question.out_dir, "sections", "", answer, len(answer))


def _cost_command(question: _Question) -> int:
    threshold = question.arguments.cost or 0
    answer = cost(question.map_path, threshold, as_json=question.arguments.json)
    log_answer(question.out_dir, "cost", str(question.arguments.cost), answer, len(answer))
    print(answer, end="")
    return 0


def _export_command(question: _Question) -> int:
    content = export(question.map_path)
    destination = question.arguments.export or ""
    if destination == "-":
        print(content, end="")
        return 0
    if not destination.strip():
        print(EXPORT_EMPTY, file=sys.stderr)
        return 2
    target = os.path.abspath(destination)
    try:
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        _write_atomic(target, content)
    except OSError as exc:
        return _write_error(exc, target)
    print(f"wrote {target}")
    return 0


def _more_command(question: _Question) -> int:
    answer = _ask.more(question.map_path, question.arguments.more_handle, 12000)
    return _answer_printed(question.out_dir, "more", question.arguments.more_handle, answer, 12000)


def _defines_command(question: _Question) -> int:
    hits = spans_for(question.map_path, [question.arguments.defines.lower()])
    answer = ("\n".join(hits) if hits
              else f"no declaration of {question.arguments.defines!r} in the map")
    return _answer_printed(question.out_dir, "defines", question.arguments.defines, answer, len(answer))


def _at_command(question: _Question) -> int:
    answer = definition_at(question.map_path, question.arguments.at_place)
    return _answer_printed(question.out_dir, "at", question.arguments.at_place, answer, _ask.AT_BUDGET)


def _context_command(question: _Question) -> int:
    answer = context(question.map_path, question.arguments.context_name)
    return _answer_printed(question.out_dir, "context", question.arguments.context_name, answer,
                           _ask.CONTEXT_BUDGET)


def _nothing_changed_command(arguments: Arguments) -> int:
    if arguments.affected_out:
        target = os.path.abspath(arguments.affected_out)
        try:
            os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
            _write_atomic(target, "")
        except OSError as exc:
            return _write_error(exc, target)
        print(f"nothing changed since {arguments.changed}; wrote "
              f"an empty selection to {target}")
        return 0
    print(f"nothing changed since {arguments.changed}")
    return 0


def _affected_command(question: _Question) -> int:
    chosen = file_list(question.arguments.affected, _read_stdin)
    if question.arguments.changed is not None:
        repo = graph.load(question.out_dir).get("repo") or ""
        moved, problem = graph.changed_files(repo, question.arguments.changed)
        if problem:
            print(problem, file=sys.stderr)
            return 2
        chosen = _unique(chosen + moved)
        if not chosen:
            return _nothing_changed_command(question.arguments)
    if question.arguments.affected_out:
        target = os.path.abspath(question.arguments.affected_out)
        try:
            os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
            _write_atomic(target, selection_lines(
                question.map_path, chosen, question.arguments.affected_depth,
                question.arguments.affected_format))
        except OSError as exc:
            return _write_error(exc, target)
    answer = affected_answer(question.map_path, chosen, question.arguments.affected_depth,
                             question.arguments.affected_format
                             if not question.arguments.affected_out else "")
    return _answer_printed(question.out_dir, "affected", ",".join(chosen), answer,
                           AFFECTED_BUDGET)


def _reaches_command(question: _Question) -> int:
    answer = reaches_answer(question.map_path, question.arguments.reaches)
    return _answer_printed(question.out_dir, "reaches", question.arguments.reaches, answer,
                           _ask.REACHES_BUDGET)


def _unreached_command(question: _Question) -> int:
    answer = unreached_answer(question.map_path, question.arguments.limit or UNREACHED_LIMIT)
    return _answer_printed(question.out_dir, "unreached",
                           str(question.arguments.limit or UNREACHED_LIMIT), answer,
                           _ask.UNREACHED_BUDGET)


def _path_command(question: _Question) -> int:
    ends = [error.strip() for error in question.arguments.call_path.split(",") if error.strip()]
    if len(ends) != EDGE_ENDS:
        print("--path takes two names, A,B: the chain runs from the "
              "first to the second", file=sys.stderr)
        return 2
    answer = path_answer(question.map_path, ends[0], ends[1], question.arguments.path_depth)
    return _answer_printed(question.out_dir, "path", ",".join(ends), answer, GRAPH_BUDGET)


def _range_command(question: _Question) -> int:
    answer = range_answer(question.map_path, question.arguments.range_name)
    return _answer_printed(question.out_dir, "range", question.arguments.range_name, answer, GRAPH_BUDGET)


def _dead_command(question: _Question) -> int:
    answer = dead_answer(question.map_path, question.arguments.limit or graph.DEAD_LIMIT)
    return _answer_printed(question.out_dir, "dead", str(question.arguments.limit or graph.DEAD_LIMIT),
                           answer, GRAPH_BUDGET)


def _hot_command(question: _Question) -> int:
    answer = hot_answer(question.map_path, question.arguments.limit or graph.HOT_LIMIT)
    return _answer_printed(question.out_dir, "hot", str(question.arguments.limit or graph.HOT_LIMIT),
                           answer, GRAPH_BUDGET)


def _rank_command(question: _Question) -> int:
    chosen = file_list(question.arguments.rank_files) + file_list(question.arguments.files,
                                                         _read_stdin)
    chosen = _unique(chosen)
    _say_unknown(question.map_path, chosen)
    answer = rank_lines(question.map_path, chosen, question.arguments.ask,
                        question.arguments.limit or RANK_LIMIT)
    return _answer_printed(question.out_dir, "rank", ",".join(chosen), answer, len(answer))


def _callers_command(question: _Question) -> int:
    json_path = os.path.join(question.out_dir, "framework_map.json")
    hits = callers(json_path, question.arguments.callers)
    answer = ("\n".join(hits) if hits
              else f"nothing in the map calls {question.arguments.callers}")
    return _answer_printed(question.out_dir, "callers", question.arguments.callers, answer, len(answer))


def _callees_command(question: _Question) -> int:
    json_path = os.path.join(question.out_dir, "framework_map.json")
    answer = callees_line(json_path, question.arguments.callees)
    return _answer_printed(question.out_dir, "callees", question.arguments.callees, answer, len(answer))


def _impact_command(question: _Question) -> int:
    json_path = os.path.join(question.out_dir, "framework_map.json")
    answer = impact(json_path, question.arguments.impact, question.arguments.impact_depth)
    return _answer_printed(question.out_dir, "impact", question.arguments.impact, answer, len(answer))


def _ask_command(question: _Question) -> int:
    _ask.set_synonyms(config_synonyms(os.path.abspath(question.arguments.repo_root)))
    spec_path = os.path.join(question.out_dir, "spec_map.md")
    scope = file_list(question.arguments.files, _read_stdin)
    _say_unknown(question.map_path, scope)
    pieces = []
    if os.path.exists(question.map_path):
        pieces.append(ask(question.map_path, question.arguments.ask, files=scope))
    if os.path.exists(spec_path):
        pieces.append(ask(spec_path, question.arguments.ask, files=scope))
    answer = "\n\n".join(pieces)
    answer += meaning_tail(question.out_dir, question.arguments.ask, answer)
    return _answer_printed(question.out_dir, "ask", question.arguments.ask, answer, 12000)


_QUESTION_HANDLERS: tuple[tuple[Callable[[Arguments], bool], _QuestionHandler], ...] = (
    (lambda arguments: bool(arguments.pointer), _pointer_command),
    (lambda arguments: bool(arguments.sections), _sections_command),
    (lambda arguments: arguments.cost is not None, _cost_command),
    (lambda arguments: arguments.export is not None, _export_command),
    (lambda arguments: bool(arguments.more_handle), _more_command),
    (lambda arguments: bool(arguments.defines), _defines_command),
    (lambda arguments: bool(arguments.at_place), _at_command),
    (lambda arguments: bool(arguments.context_name), _context_command),
    (lambda arguments: bool(arguments.affected) or arguments.changed is not None,
     _affected_command),
    (lambda arguments: bool(arguments.reaches), _reaches_command),
    (lambda arguments: bool(arguments.unreached), _unreached_command),
    (lambda arguments: bool(arguments.call_path), _path_command),
    (lambda arguments: bool(arguments.range_name), _range_command),
    (lambda arguments: bool(arguments.dead), _dead_command),
    (lambda arguments: bool(arguments.hot), _hot_command),
    (lambda arguments: arguments.rank_files is not None, _rank_command),
    (lambda arguments: bool(arguments.callers), _callers_command),
    (lambda arguments: bool(arguments.callees), _callees_command),
    (lambda arguments: bool(arguments.impact), _impact_command),
)


def _reads_code_map_only(arguments: Arguments) -> bool:
    return any(asked(arguments) for asked, _handler in _QUESTION_HANDLERS)


def _asks_a_question(arguments: Arguments) -> bool:
    return bool(arguments.ask) or _reads_code_map_only(arguments)


def _answer_question(arguments: Arguments) -> int:
    out_dir = os.path.abspath(arguments.out_dir)
    map_path = os.path.join(out_dir, "framework_map.md")
    spec_path = os.path.join(out_dir, "spec_map.md")
    have_map = os.path.exists(map_path)
    if not have_map and not os.path.exists(spec_path):
        print(f"no map at {map_path}: build one with "
              f"`where-are-we --repo . --out {arguments.out_dir}`", file=sys.stderr)
        return 1
    if not have_map and _reads_code_map_only(arguments):
        print(f"no map at {map_path}: {spec_path} is there, and only "
              f"--ask reads it", file=sys.stderr)
        return 1
    for asked, handler in _QUESTION_HANDLERS:
        if asked(arguments):
            return handler(_Question(arguments, out_dir, map_path))
    return _ask_command(_Question(arguments, out_dir, map_path))


def _say_line(text_line: str) -> None:
    print(text_line, flush=True)


def _fetch_specs(arguments: Arguments) -> int:
    key_re = specs.TICKET_KEY
    spec_stdin = None
    if arguments.spec_source != "cmd":
        try:
            arguments.spec_cmd, key_re = specs.command_for(
                arguments.spec_source, os.path.abspath(arguments.repo_root))
        except ValueError as exc:
            print(f"--spec-source {arguments.spec_source}: {exc}", file=sys.stderr)
            return 2
        if arguments.spec_source == "linear":
            spec_stdin = specs.linear_query
    if not arguments.spec_cmd:
        print("--specs needs --spec-cmd: this tool does not know your tracker",
              file=sys.stderr)
        return 2
    out_dir = os.path.abspath(arguments.out_dir)
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as exc:
        return _write_error(exc, out_dir)
    roots = [entry_key.strip() for entry_key in (arguments.specs or "").split(",") if entry_key.strip()]
    say = None if arguments.quiet else _say_line
    spec = specs.walk(arguments.spec_cmd, roots,
                      depth=arguments.spec_depth or specs.DEFAULT_DEPTH,
                      limit=arguments.spec_limit or specs.DEFAULT_LIMIT, say=say,
                      key_re=key_re, stdin=spec_stdin)
    try:
        _write_atomic_group([
            (os.path.join(out_dir, "spec_map.json"),
             json.dumps(spec, indent=2, ensure_ascii=False)),
            (os.path.join(out_dir, "spec_map.md"), specs.digest(spec)),
        ])
    except OSError as exc:
        return _write_error(exc, out_dir)
    if not arguments.quiet:
        print(f"spec map: {len(spec['tickets'])} ticket(s) -> "
              f"{os.path.join(out_dir, 'spec_map.md')}")
    return 0


def _serve_or_fetch(arguments: Arguments) -> int | None:
    if arguments.mcp:
        _ask.set_synonyms(config_synonyms(os.path.abspath(arguments.repo_root)))
        return mcp.serve(os.path.abspath(arguments.out_dir))
    if arguments.lsp:
        return lsp.serve(os.path.abspath(arguments.out_dir), os.path.abspath(arguments.repo_root))
    if arguments.specs:
        return _fetch_specs(arguments)
    return None


def _checked_arguments(arguments: Arguments) -> int | None:
    if arguments.specs == "":
        print("--specs needs ticket keys: name them, or set SPEC_ROOTS",
              file=sys.stderr)
        return 2
    if arguments.runs_api == "":
        print("--runs-api needs an endpoint: name it, or set RUNS_API_READ",
              file=sys.stderr)
        return 2
    if arguments.runs_api:
        os.environ["RUNS_API_READ"] = arguments.runs_api
    else:
        os.environ.pop("RUNS_API_READ", None)

    if arguments.affected_out and not (arguments.affected or arguments.changed is not None):
        print("--affected-out needs --affected or --changed: it writes the "
              "selection they produce", file=sys.stderr)
        return 2
    if arguments.affected_out and not arguments.affected_format:
        print("--affected-out needs --affected-format behave or pytest: a "
              "selection is a runner's own list", file=sys.stderr)
        return 2
    return None


def _list_config_values(entry_value: JsonValue) -> str:
    if isinstance(entry_value, list):
        return ",".join(str(element) for element in entry_value)
    return entry_value if isinstance(entry_value, str) else ""


def _apply_config(arguments: Arguments, repo: str) -> None:
    conf = _config(repo)
    if not arguments.product and conf.get("product"):
        arguments.product = _list_config_values(conf["product"])
    if arguments.out_dir in (".", os.getenv("RUN_DIR", ".")) and conf.get("out"):
        arguments.out_dir = _list_config_values(conf["out"])
    if not arguments.agent_file and conf.get("agent_file"):
        arguments.agent_file = _list_config_values(conf["agent_file"])
    if not arguments.only and conf.get("only"):
        arguments.only = _list_config_values(conf["only"])
    if not arguments.skip and conf.get("skip"):
        arguments.skip = _list_config_values(conf["skip"])
    if not arguments.max_lines and conf.get("max_lines"):
        max_lines = conf["max_lines"]
        arguments.max_lines = int(max_lines) if isinstance(max_lines, (int, float, str)) else arguments.max_lines
    if arguments.product:
        os.environ["PRODUCT_SRC"] = arguments.product
    if arguments.rules:
        os.environ["RULES_REPO"] = arguments.rules


def _docs_command(repo: str, out_dir: str, mode: str) -> int:
    rebuilt_map = build(repo, out_dir=out_dir)
    try:
        planned = propose_docs(repo, rebuilt_map, apply=(mode == "write"))
    except OSError as exc:
        return _write_error(exc, repo)
    if not planned:
        print("nothing to add: every directory already explains itself")
        return 0
    verb = "wrote" if mode == "write" else "would write"
    for rel, content, why in planned:
        print(f"{verb} {rel} ({len(content.splitlines())} lines) — {why}")
    if mode != "write":
        print(f"\n{len(planned)} files. Run with --docs write to create them; "
              "existing files are never touched.")
    return 0


def _watch_command(arguments: Arguments, repo: str, out_dir: str) -> NoReturn:
    last, last_root = "", None
    print(f"watching {repo}, every {arguments.watch}s — Ctrl-C to stop")
    while True:
        try:
            now_fp = fingerprint(repo)
            now_root = last_root
            if now_fp == last:
                if os.path.isdir(out_dir):
                    _load_parse_cache(out_dir)
                state.HASH_MARK = state.HASH_COUNT
                now_root = content_root(repo)
            if now_fp != last or now_root != last_root:
                last = now_fp
                os.makedirs(out_dir, exist_ok=True)
                rebuilt_map = redact_document(build(repo, out_dir=out_dir, force=arguments.force))
                rebuilt_map["fingerprint"] = now_fp
                last_root = rebuilt_map.get("content_root")
                _write_artifacts(out_dir, rebuilt_map, arguments)
                new_counts = rebuilt_map["counts"]
                print(f"rebuilt: {new_counts['steps']} steps, {new_counts['scenarios']} scenarios")
        except SURVIVABLE_FAILURES as exc:
            print(f"rebuild failed, still watching: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)
            last, last_root = "", None
        time.sleep(arguments.watch)


def _install_hook_command(arguments: Arguments, repo: str) -> int:
    msg = install_hook(repo, arguments.install_hook, arguments.product, arguments.out_dir,
                       arguments.agent_file)
    print(msg)
    if "does not exist" in msg or "nothing was written" in msg:
        return 2
    return 0


def _alternate_mode(arguments: Arguments, repo: str, out_dir: str) -> int | None:
    if arguments.docs:
        return _docs_command(repo, out_dir, arguments.docs)
    if arguments.watch:
        _watch_command(arguments, repo, out_dir)
    if arguments.install_hook:
        return _install_hook_command(arguments, repo)
    return None


def _unchanged_exit(arguments: Arguments, repo: str, out_dir: str,
                    stamp_now: str) -> int | None:
    existing = os.path.join(out_dir, "framework_map.json")
    if arguments.force or arguments.init or not os.path.exists(existing):
        return None
    previous: JsonObject = {}
    try:
        with open(existing, encoding="utf-8") as handle:
            loaded = load_json(handle)
    except (OSError, ValueError):
        loaded = {}
    if isinstance(loaded, dict):
        previous = loaded
    if previous.get("fingerprint") != stamp_now:
        return None
    _load_parse_cache(out_dir)
    state.HASH_MARK = state.HASH_COUNT
    prev_root = previous.get("content_root")
    if prev_root is not None and prev_root != content_root(repo):
        return None
    if not arguments.quiet:
        candidate = previous.get("counts") or {}
        if not isinstance(candidate, dict):
            candidate = {}
        print(f"framework map: unchanged since it was built "
              f"({candidate.get('steps', 0)} steps, {candidate.get('scenarios', 0)} scenarios) "
              f"-> {out_dir}/framework_map.md")
    return 0


def _changed_lines(previous: JsonObject, now: JsonObject) -> list[str]:
    changed: list[str] = []
    for label, names in (("files whose content moved", state.HASHES_MOVED),
                         ("files added", state.HASHES_ADDED),
                         ("files gone", state.HASHES_GONE)):
        if not names:
            continue
        shown = names[:20]
        more_files = len(names) - len(shown)
        changed.append(f"{label}: " + ", ".join(shown)
                       + (f", and {more_files} more" if more_files > 0 else ""))
    for lookup_key in sorted((set(previous) | set(now)) - {"fingerprint", "repo"}):
        first_item, block = previous.get(lookup_key), now.get(lookup_key)
        if first_item == block:
            continue
        if isinstance(first_item, dict) and isinstance(block, dict):
            added = sorted(set(block) - set(first_item))[:8]
            gone = sorted(set(first_item) - set(block))[:8]
            bits: list[str] = []
            if added:
                bits.append("+ " + ", ".join(str(member) for member in added))
            if gone:
                bits.append("- " + ", ".join(str(entry_item) for entry_item in gone))
            changed.append(f"{lookup_key}: " + ("; ".join(bits) if bits else "contents changed"))
        elif isinstance(first_item, list) and isinstance(block, list):
            changed.append(f"{lookup_key}: {len(first_item)} → {len(block)}")
        else:
            changed.append(f"{lookup_key}: {str(first_item)[:40]} → {str(block)[:40]}")
    return changed


def _diff_command(repo: str, out_dir: str) -> int:
    existing = os.path.join(out_dir, "framework_map.json")
    try:
        with open(existing, encoding="utf-8") as handle:
            previous = load_json(handle)
    except (OSError, ValueError):
        print("no previous map in " + out_dir)
        return 1
    if not isinstance(previous, dict):
        print("no previous map in " + out_dir)
        return 1
    state.PARSE_CACHE_WRITES = False
    rebuilt = parse_json(json.dumps(build(repo, out_dir=out_dir)))
    if not isinstance(rebuilt, dict):
        return 1
    print("\n".join(_changed_lines(previous, rebuilt)[:60]) or "nothing changed")
    return 0


def _map_with_also(arguments: Arguments, repo: str, out_dir: str) -> MapDocument:
    repos = [repo] + [os.path.abspath(element) for element in
                      (arguments.also.split(",") if arguments.also else []) if element]
    map_doc = build(repo, out_dir=None if arguments.init else out_dir, force=arguments.force)
    if len(repos) > 1:
        map_doc["also"] = {}
        for extra in repos[1:]:
            if not os.path.isdir(extra):
                continue
            os.environ["AGENT_REPO"] = extra
            map_doc["also"][os.path.basename(extra)] = build(
                extra, out_dir=out_dir, keep_indexes=True, force=arguments.force)
        os.environ["AGENT_REPO"] = repo
        map_doc["definitions"] = dict(sorted(DEFINITIONS.items()))
        map_doc["spans"] = spans_index()
        map_doc["xrefs"] = sort_xrefs(
            [outcome for outcome in (map_doc.get("xrefs") or []) if outcome["edge"] != "declares"]
            + declares_rows(map_doc["spans"]))
        map_doc["indexed"] = dict(sorted(INDEXED.items()))
    return map_doc


def _semantic_line(arguments: Arguments, out_dir: str) -> str:
    if arguments.no_semantic:
        return ""
    corpora = [("map", os.path.join(out_dir, "framework_map.md"))]
    spec_md = os.path.join(out_dir, "spec_map.md")
    if os.path.exists(spec_md):
        corpora.append(("specs", spec_md))
    for spec in arguments.corpus:
        symbol_name, _eq, path = spec.partition("=")
        if not _eq:
            symbol_name, path = os.path.basename(spec.rstrip("/")), spec
        corpora.append((symbol_name, path))
    return _sem.build_index(out_dir, corpora)


def _build_command(arguments: Arguments, repo: str, out_dir: str,
                   stamp_now: str) -> int:
    if not arguments.init:
        try:
            os.makedirs(out_dir, exist_ok=True)
        except OSError as exc:
            return _write_error(exc, out_dir)
    map_doc = redact_document(_map_with_also(arguments, repo, out_dir))
    map_doc["fingerprint"] = stamp_now
    if arguments.init:
        try:
            print(init_manifest(repo, map_doc))
        except OSError as exc:
            return _write_error(exc, os.path.join(repo, ".framework-map.json"))
        return 0
    try:
        _write_artifacts(out_dir, map_doc, arguments)
    except OSError as exc:
        return _write_error(exc, out_dir)
    sem_line = _semantic_line(arguments, out_dir)
    if arguments.quiet:
        return 0
    candidate = map_doc["counts"]
    print(f"framework map: {candidate['step_modules']} step modules, {candidate['steps']} steps, "
          f"{candidate['features']} features, {candidate['scenarios']} scenarios "
          f"-> {out_dir}/framework_map.md")
    if sem_line:
        print(sem_line)
    return 0


def _run_build(arguments: Arguments) -> int:
    os.environ["AGENT_REPO"] = repo = os.path.abspath(arguments.repo_root)
    _apply_config(arguments, repo)
    out_dir = arguments.out_dir

    if not os.path.isdir(repo):
        print(f"framework_map: {repo} is not a directory", file=sys.stderr)
        return 2

    if arguments.dry_run:
        return _dry_run(arguments, repo)

    alternate = _alternate_mode(arguments, repo, out_dir)
    if alternate is not None:
        return alternate

    stamp_now = fingerprint(repo)
    unchanged = _unchanged_exit(arguments, repo, out_dir, stamp_now)
    if unchanged is not None:
        return unchanged
    if arguments.diff:
        return _diff_command(repo, out_dir)
    return _build_command(arguments, repo, out_dir, stamp_now)


def _dispatch(arguments: Arguments) -> int:
    problem = _checked_arguments(arguments)
    if problem is not None:
        return problem
    if arguments.dry_run and (arguments.mcp or arguments.lsp or arguments.specs
                              or _asks_a_question(arguments)):
        return _dry_run_answer(arguments)
    served = _serve_or_fetch(arguments)
    if served is not None:
        return served
    if _asks_a_question(arguments):
        return _answer_question(arguments)
    return _run_build(arguments)


def main() -> int:
    _reconfigure_streams()
    arg_parser = build_parser()
    argv = sys.argv[1:]
    if "--effects" in effects.flags_in(argv, effects.option_strings(arg_parser)):
        return _effects_command(arg_parser, argv)
    arguments = arg_parser.parse_args(namespace=Arguments())
    arguments.repo_root = _resolve_repo(arguments.repo, arguments.out_dir)
    return _dispatch(arguments)
