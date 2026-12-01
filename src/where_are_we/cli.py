"""The command line: `where-are-we`, and the two things it can write into a
repository (a starter manifest, and the READMEs it is missing).

`main()` is the only place that reads argv, prints to stdout, or decides what
goes where; every other module in the package is a library it calls.

It lives here, beside the public modules, and not in `_mapper/`, because it is
the outermost layer: it depends on `build`, `render`, `ask`, `mcp`, `lsp`,
`hooks`, `readmes`, `semantic` and `specs`, and nothing depends on it except
the console script. While it sat inside the private package, the facade had to
re-export `main` from it, which made `mapper` depend on the layer above it and
put every module in the package on a cycle: eleven imports were written inside
functions for no reason other than to dodge one. They are ordinary top-level
imports now.
"""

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
from typing import NamedTuple, NoReturn

# Two-way imports, as everywhere else in this package: relative when there is a
# package around this file, plain when `mapper.py` is being run by path and
# `src/where_are_we` is itself the import root.
from where_are_we import ask as _ask
from where_are_we import effects, graph, hooks, lsp, mcp, specs
from where_are_we import readmes as _readmes
from where_are_we import semantic as _sem
from where_are_we._mapper import state
from where_are_we._mapper.build import build, declares_rows, sort_xrefs
from where_are_we._mapper.declare import spans_index
from where_are_we._mapper.render import (
    CTAGS_NAME,
    _as_dict,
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
    content_root,
    fingerprint,
    redact,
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

EDGE_ENDS = 2


def _write_error(exc: OSError, fallback: str = "") -> int:
    """One line naming the file that could not be written, and exit 1.

    Every write path here used to let a PermissionError out of main(): an
    unwritable --out, an --agent-file in a read-only directory, --init on a
    repository checked out read-only. This tool runs from a SessionStart hook,
    where a traceback is thirty lines of noise in a session transcript instead
    of the one line that says which path to fix.

    The atomic writer stages into `<path>.<pid>.tmp`, so the suffix is trimmed
    off before the name is printed: the caller cares about the file it asked
    for, not the temporary beside it.
    """
    path = getattr(exc, "filename", None) or fallback
    path = re.sub(r"\.\d+\.tmp$", "", str(path))
    print(f"framework_map: cannot write {path}: {exc.strerror or exc}",
          file=sys.stderr)
    return 1


# The three map files, in the order they are renamed into place once all three
# have been written to their temporaries.
#
# `framework_map.md` is renamed last on purpose. It is the file every read path
# opens first: `--ask`, `--sections`, `--pointer`, the MCP server, the language
# server, and `hooks._ensure_map`, which treats its presence as "this directory
# has a map". Renaming it last means a reader that has the new Markdown always
# has the new JSON behind it, so a name `ask` has just shown can always be
# located by `defines`. The other order gives the opposite, and worse, window:
# `ask` naming something that `defines` then says is not in the map.
# The sections a harness reads to route work, without the stores it does not.
# `lines`, `xrefs`, `spans` and a nested `also` are the map's own database -
# what makes a phrase search a lookup - and they are most of its bytes: on one
# checkout indexed beside its product repo, framework_map.json came to 87 MB,
# of which `also` was 35, `lines` 20 and `xrefs` 10.
#
# A reader that wants to know which feature files mention a word wants none of
# that. The agentic-v-model runner wanted `features` and `steps` - 0.36 MB of
# the 87 - and paid for the whole file twice per fan-out branch, fifty-two
# json.load calls over 87 MB in one run to read four tenths of a percent.
#
# So the same build leaves a small door beside the big one. The map is
# unchanged: splitting `lines` out of it would change what every `--ask`,
# the MCP server and the language server open first, and the stores are there
# on purpose.
INDEX_SECTIONS = ("schema", "repo", "content_root", "fingerprint",
                  "features", "steps", "feature_links", "testids", "helpers")
INDEX_NAME = "framework_map_index.json"


def map_index(map_doc: dict) -> dict:
    """The small sections of a map, for a reader that wants no store."""
    return {entry_key: map_doc[entry_key] for entry_key in INDEX_SECTIONS if entry_key in map_doc}


def _write_map_files(out_dir: str, json_text: str, md_text: str,
                     brief_text: str, index_text: str = "") -> None:
    _write_atomic_group([
        (os.path.join(out_dir, "framework_map.json"), json_text),
        (os.path.join(out_dir, "framework_map_brief.md"), brief_text),
        (os.path.join(out_dir, "framework_map.md"), md_text),
    ] + ([(os.path.join(out_dir, INDEX_NAME), index_text)] if index_text else []))


def _write_artifacts(out_dir: str, map_doc: dict, arguments) -> None:
    """Everything a build leaves behind, from one map dict and the flags.

    A helper rather than a block inside `main()` because `--watch` has to
    write exactly the same set. It used to write `framework_map.json` and
    `framework_map_brief.md` and nothing else, so a watched repository never
    got `framework_map.md` at all - the file `--ask`, `--sections`,
    `--pointer`, the MCP server and the language server all open first - and
    a session pointed at a watcher's output directory was told there was no
    map. Its brief also skipped `--for`, `--only`, `--skip` and `--max-lines`,
    and it redacted the JSON but not the Markdown.
    """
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
    # All three at once, and only now: the brief is trimmed by --only/--skip
    # and --max-lines above, so the set is not complete until here.
    _write_map_files(out_dir, map_json, map_md, content,
                     json.dumps(map_index(map_doc), indent=2))
    if arguments.html:
        # Deliberately one file with no assets: it gets opened from a terminal,
        # not served.
        #
        # Every interpolated line is repository content: a manifest's purpose,
        # a docstring, a README fence, a file name. It used to go into the
        # element verbatim, so a cloned repository could put <script> in the
        # page, and the page is opened as file://, where script in it can read
        # other local files. html.escape() on each line is the whole defence;
        # the brief is plain text, so nothing here wanted markup anyway.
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
        # Atomically like every other artefact: an editor reads `tags` while
        # a build is running exactly as often as the MCP server reads the
        # JSON, and a half-written tags file is a binary search over garbage.
        _write_atomic(os.path.join(out_dir, CTAGS_NAME), ctags(map_doc, out_dir))
    if arguments.agent_file:
        # Between markers, because these files are shared: whatever a human or
        # another tool put there is not this tool's to delete.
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


def init_manifest(repo: str, map_doc: dict) -> str:
    """Write a starter `.framework-map.json` from what was detected.

    The manifest is where a repository states what autodetection cannot know —
    its own vocabulary and its own rules — so it has to exist before anyone can
    fill it in. This writes the skeleton with the detected layers already in
    place and the sentences left for a human; it never overwrites one that is
    already there."""
    path = os.path.join(repo, ".framework-map.json")
    if os.path.exists(path):
        return f"{path} exists, left alone"
    skeleton = {
        "name": os.path.basename(os.path.abspath(repo)),
        "purpose": "TODO: one sentence on what this suite tests.",
        "layers": dict(_as_dict(map_doc.get("layers"))),
        "product_src": _product_roots(),
        "entry_points": dict.fromkeys(list(_as_dict(map_doc.get("entry_points")).keys())[:6], "TODO: what this runs"),
        "conventions": ["TODO: the rules a newcomer must not break."],
        "notes": "",
    }
    _write_atomic(path, json.dumps(skeleton, indent=2, ensure_ascii=False))
    return f"wrote {path}"


def propose_docs(repo: str, map_doc: dict, *, apply: bool = False) -> list:
    """Offer the repository the documentation it is missing.

    A map handed to an agent is a good turn; a repository that explains itself
    is a better one, because the explanation survives the run and a person can
    correct it. So: a README in every content directory that has none, a
    manifest stating the vocabulary autodetection had to guess, an agent file
    carrying the brief, and an architecture page assembled from what was found.

    Nothing is invented — every line comes from the tree — and nothing is
    overwritten. Without `apply` this only says what it would write, because a
    tool that edits a repository it was asked to read is a tool nobody runs
    twice.
    """

    planned = []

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
        planned.append((".framework-map.json",
                        json.dumps({
                            "name": os.path.basename(os.path.abspath(repo)),
                            "purpose": "TODO: one sentence on what this repository is.",
                            "layers": dict(map_doc.get("layers") or {}),
                            "product_src": _product_roots(),
                            "conventions": ["TODO: the rules a newcomer must not break."],
                        }, indent=2, ensure_ascii=False) + "\n",
                        ("lets this repository state its own vocabulary, which then "
                        "wins over anything guessed")))

    agent_file = os.path.join(repo, "AGENTS.md")
    if not os.path.exists(agent_file):
        # A pointer, not the brief. Whatever goes in this file goes in the
        # prompt of every session in this repository, on every turn of it.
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
    """Wire the map into something that already runs, so nobody has to remember it.

    The implementation lives in hooks.py, where cursor, codex and gemini were
    added alongside the original git and Claude Code kinds; this name stays
    because scripts and the CLI already call it.
    """
    return hooks.install(repo, kind, product, collected, agent_file)



def _impact_depth(content: str) -> int:
    """`--impact-depth`, refused at the parser rather than answered.

    A depth of 0, 7 or -1 used to reach `impact()`, which printed its
    complaint on stdout and exited 0, with the complaint logged as though it
    were an answer. A caller checking $? believed it, the same way `--callers`
    on a directory with no map used to report an empty result for a search
    that never happened. argparse's own failure is exit 2 and stderr.
    """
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
    """`--affected-depth`, refused at the parser the way `--impact-depth` is.

    The MCP tool refuses a depth outside its range with -32602, so the flag
    refuses it with exit 2 rather than clamping it quietly: two spellings of
    one tool have to mean the same thing by the same number.
    """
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
    """`--limit`, refused at the parser the way `--impact-depth` is.

    A limit is a ceiling, and a ceiling below one is not a smaller answer.
    `--limit -3` used to reach a list slice, so it printed every definition in
    the map but the last three, and `--limit 0` printed the default two
    hundred; the MCP `rank` tool refused both with -32602. Two spellings of
    one tool disagreeing about what the input means is worse than either
    answer.
    """
    try:
        entry_value = int(content)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{content!r} is not a whole number") from None
    if entry_value < 1:
        raise argparse.ArgumentTypeError(
            f"must be a positive integer, not {entry_value}")
    return entry_value


def _say_unknown(map_path: str, files) -> None:
    """One line on stderr for a named path nothing in the map matches.

    stdout is untouched, so `--rank` and the MCP `rank` tool still print the
    same bytes; what changes is that a typo is visible instead of answering
    the question the reader did not ask.
    """
    missing = _ask.unknown_files(map_path, files)
    if missing:
        print("nothing indexed under " + ", ".join(repr(map_doc) for map_doc in missing),
              file=sys.stderr)


def _resolve_repo(given, collected):
    """The repository a run is about, when --repo was not spelled out.

    The read paths (--mcp, --ask, --pointer, --callers) used to fall back to
    $AGENT_REPO or /work like the build path does, so a server started by a
    hook as `where-are-we --out .wawe --mcp` read another tree's .wawe.toml,
    or none, and a project's own [synonyms] never reached its answers. A
    .wawe directory sits inside the repository it maps, so its parent is the
    repository; /work stays as the container default; the current directory
    is the last resort.
    """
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
    """Never let the terminal's encoding turn an answer into a traceback.

    A harness that exports PYTHONIOENCODING=ascii, or an interpreter whose
    stdout landed on a codec narrower than the map's text, used to make
    `--pointer` fail on every repository (pointer() writes an em dash
    unconditionally) and `--ask` fail on any repository with an accent in a
    name. Both are hook-facing commands, so the failure arrived as thirty
    lines of traceback in a session transcript. Replacing the characters the
    codec cannot carry loses a glyph and keeps the answer, which is the right
    trade for a stream nobody chose.
    """
    for stream in (sys.stdout, sys.stderr):
        # Not a TextIOWrapper (a test capturing into StringIO, a closed
        # stream): nothing to reconfigure and nothing to report.
        with contextlib.suppress(AttributeError, ValueError, OSError):
            stream.reconfigure(errors="replace")


def build_parser() -> argparse.ArgumentParser:
    """The whole command line, in one place.

    `main()` parses argv with it and `--effects` classifies a command line
    with it, so what a guard is told about this tool is what this tool
    accepts; a CI step compares the flags this parser knows against the
    effects table and fails on either half of the difference.
    """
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
    arg_parser.add_argument("--out", default=os.getenv("RUN_DIR", "."),
                    help="where to write framework_map.{json,md} and the brief "
                         "(default: $RUN_DIR or the current directory)")
    arg_parser.add_argument("--product", default=os.getenv("PRODUCT_SRC", ""),
                    help="source roots of the application under test, comma separated; "
                         "without it, a test suite tries its sibling directories; a plain code repository does not; 'none' switches the guess off")
    arg_parser.add_argument("--rules", default=os.getenv("RULES_REPO", ""),
                    help="a corpus of rules to list by name")
    # The two flags that leave the machine take their value from the
    # environment only when they are on the line. A variable alone used to
    # start the fetch, so `where-are-we --repo .` could reach a tracker with
    # nothing in the command line to say so - and a command line is all a
    # reviewer such as HOL Guard has to go on.
    arg_parser.add_argument("--runs-api", nargs="?", const=os.getenv("RUNS_API_READ", ""),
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
                    choices=["git", "agent", "claude", "cursor", "codex", "gemini"],
                    default="",
                    help="wire the map into something that already runs: git "
                         "hooks (post-checkout, post-merge, post-commit); claude "
                         "(agent is the same thing) for a SessionStart hook in "
                         "Claude Code; cursor, codex or gemini to point that "
                         "CLI's own conventions and MCP config at this repository")
    arg_parser.add_argument("--for", dest="audience", default="",
                    choices=["author", "coder"],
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
    arg_parser.add_argument("--docs", nargs="?", const="plan", choices=["plan", "write"],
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
                    choices=["behave", "pytest"],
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
    arg_parser.add_argument("--specs", nargs="?", const=os.getenv("SPEC_ROOTS", ""),
                    default=None,
                    help="ticket keys to map, comma separated: the tracker walked "
                         "once into spec_map.{json,md} so no session has to ask it "
                         "again. Bare, it takes $SPEC_ROOTS")
    arg_parser.add_argument("--spec-cmd", default=os.getenv("SPEC_FETCH_CMD", ""),
                    help="how to fetch one ticket as JSON; {key} is substituted. "
                         "This tool knows no tracker — the caller supplies the "
                         "source, as with everything else here. Ignored when "
                         "--spec-source is github or linear, which fill it in")
    arg_parser.add_argument("--spec-source", choices=["cmd", "github", "linear"],
                    default=os.getenv("SPEC_SOURCE", "cmd"),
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
    arg_parser.add_argument("--corpus", action="append", default=[], metavar="NAME=PATH",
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


def _effects_command(arg_parser: argparse.ArgumentParser, argv: list) -> int:
    """`--effects`: what this tool does to the disk, before it does it.

    Without arguments it prints the table `effects.py` holds; with `--json`
    the manifest that also ships as `effects.json`; with `-- <argv...>` the
    class of that command line and the flag that gave it each class.

    A command line is classified by the parser above, in the one mode that
    runs nothing: `parse_known_args` fills a namespace and stops, so no
    repository is walked and no file is opened. argparse's own complaint
    about a line it cannot parse is caught rather than printed, because a
    command line a guard asks about is one it has not run.
    """
    cut = argv.index("--") if "--" in argv else len(argv)
    heading, remainder = argv[:cut], argv[cut + 1:]
    if not remainder:
        print(effects.as_json() if "--json" in heading else effects.as_text(), end="")
        return 0
    cls, reasons = effects.classify(remainder, effects.option_strings(arg_parser))
    refused = False
    # Both streams, not just stderr: `--help` is an argparse action that
    # prints the whole help to stdout and then raises SystemExit, and the
    # first line of this command's output is the class.
    with contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        try:
            arg_parser.parse_known_args(remainder)
        except SystemExit:
            refused = True
    if any(flag in ("-h", "--help") for flag, _why in reasons):
        # A line asking for help parses; argparse simply answers it and
        # leaves by the same door a bad line does.
        refused = False
    print(cls)
    for symbol_name, why in reasons:
        print(f"{symbol_name} {why}")
    if refused:
        # Said last, so the first line is still the class: this command line
        # would not run as written, and its class is what its flags carry.
        print("this command line does not parse")
    return 0


def _would(path: str) -> str:
    """One preview line for one path: `would write` when nothing is there,
    `would replace` when a file is."""
    return f"would {'replace' if os.path.exists(path) else 'write'} {path}"


# What `--export` says when it is given a path that is not one. An empty
# string used to be indistinguishable from the flag not being there at all,
# so `--export ""` fell through every read branch and built the map, which is
# the opposite of what the line asked for.
EXPORT_EMPTY = ("--export needs a path, or `-` for stdout; "
                "an empty one names no file")


def _missing_parents(path: str) -> list:
    """The directories a write to `path` would have to create, outermost
    first, and nothing when every one of them is already there.

    A preview that names the file and not the two directories under it is
    describing half of what the run does.
    """
    missing, base = [], os.path.dirname(os.path.abspath(path))
    while base and not os.path.exists(base):
        missing.append(base)
        parent = os.path.dirname(base)
        if parent == base:
            break
        base = parent
    return list(reversed(missing))


def _dry_run_answer(arguments) -> int:
    """`--dry-run` on the command lines that answer instead of building.

    Reached before the branches that serve, fetch and answer, so none of them
    runs: a preview of `--specs` that fetched the tickets first would be the
    write it was asked to describe, and `--spec-cmd` is a command of the
    caller's that this tool is not going to run to find out what it writes.
    A line that only reads has no paths to name, so it says so and prints no
    answer: an answer is not a preview.
    """
    out_dir = os.path.abspath(arguments.out)
    if arguments.specs:
        for symbol_name in ("spec_map.json", "spec_map.md"):
            print(_would(os.path.join(out_dir, symbol_name)))
        return 0
    if arguments.affected_out:
        # The other read that writes, and the same rule as `--export`: the
        # path is the caller's, so it is named rather than described, and so
        # are the directories that would have to exist first.
        target = os.path.abspath(arguments.affected_out)
        for missing in _missing_parents(target):
            print(f"would create {missing}")
        print(_would(target))
        return 0
    if arguments.export is not None:
        # The one read that writes. The path is the caller's, so it is named
        # rather than described, and so are the directories that would have
        # to exist first: `--export docs/pack/map.md` creates them, and a
        # preview that named only the file would be describing half the
        # write. `-` creates nothing and writes nothing: it is stdout.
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


def _dry_run(arguments, repo: str) -> int:
    """`--dry-run`: every path this command line can write, and none of them
    written.

    One line per path. The paths come from the same expressions the writers
    use -- `hooks.paths` for the hook kinds, `propose_docs` for `--docs
    write` -- so a preview names what the real run names. Whether a listed
    file is then written depends on what is already in it: a target that
    already says what this tool would say is left as it is.

    The branches are in the order `main()` takes them, so a command line
    naming two of them is previewed as the one that would run.
    """
    out_dir = os.path.abspath(arguments.out)
    if arguments.docs:
        if arguments.docs != "write":
            print("nothing to write: --docs without `write` already only says "
                  "what it would write")
            return 0
        # The plan comes from a map built for this preview alone:
        # `out_dir=None` is build()'s "no cache", so previewing `--docs
        # write` leaves nothing behind either. `propose_docs` without
        # `apply` writes nothing and never plans a file that exists.
        planned = propose_docs(repo, build(repo, out_dir=None), apply=False)
        if not planned:
            print("nothing to write: every directory already explains itself")
            return 0
        targets = [os.path.join(repo, rel) for rel, _text, _why in planned]
    elif arguments.install_hook:
        # The kinds that write under ~ refuse a home they only found in the
        # passwd entry, and so does their preview: no path is better than an
        # invented one.
        refusal = hooks.home_refusal(arguments.install_hook)
        if refusal:
            print(refusal)
            return 2
        targets = hooks.paths(repo, arguments.install_hook)
    elif arguments.init:
        targets = [os.path.join(repo, ".framework-map.json")]
    else:
        # A build, whether it was asked for by itself, by --agent-file or by
        # --watch: the parse cache, the three map files, and the two optional
        # ones. The semantic index adds semantic_index.json and .npy to the
        # same directory when the optional extra is installed.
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
    arguments: argparse.Namespace
    out_dir: str
    map_path: str


_QuestionHandler = Callable[[_Question], int]


def _answer_printed(out_dir: str, tool: str, words: str, answer: str, room: int) -> int:
    log_answer(out_dir, tool, words, answer, room)
    print(answer)
    return 0


def _pointer_command(question: _Question) -> int:
    changed = changed_since(os.path.abspath(question.arguments.repo), question.out_dir)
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
    # `--cost` with no number is `--cost 0`: every section, nothing
    # hidden. A threshold of 0 is a real answer, so the flag is read
    # as "was it given at all" rather than as a truth value.
    answer = cost(question.map_path, question.arguments.cost, as_json=question.arguments.json)
    log_answer(question.out_dir, "cost", str(question.arguments.cost), answer, len(answer))
    print(answer, end="")
    return 0


def _export_command(question: _Question) -> int:
    content = export(question.map_path)
    if question.arguments.export == "-":
        # `-` is stdout, the way every tool that writes a file spells
        # it. The destination for this flag is a PR comment or a
        # paste, so the pipe is the common case and a file literally
        # named `-` in the current directory is never what was meant.
        print(content, end="")
        return 0
    if not question.arguments.export.strip():
        print(EXPORT_EMPTY, file=sys.stderr)
        return 2
    target = os.path.abspath(question.arguments.export)
    try:
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        _write_atomic(target, content)
    except OSError as exc:
        return _write_error(exc, target)
    print(f"wrote {target}")
    return 0


def _more_command(question: _Question) -> int:
    # `--more` is the same call the MCP `more` tool makes, at the same budget
    # `--ask` prints at, so a handle read off a CLI answer and a handle read
    # off a tool result resolve to the same text.
    answer = _ask.more(question.map_path, question.arguments.more_handle, 12000)
    return _answer_printed(question.out_dir, "more", question.arguments.more_handle, answer, 12000)


def _defines_command(question: _Question) -> int:
    # The same call the MCP `defines` tool makes, through the same
    # function, so a name asked here and asked there comes back byte
    # for byte the same.
    hits = spans_for(question.map_path, [question.arguments.defines.lower()])
    answer = ("\n".join(hits) if hits
              else f"no declaration of {question.arguments.defines!r} in the map")
    return _answer_printed(question.out_dir, "defines", question.arguments.defines, answer, len(answer))


def _at_command(question: _Question) -> int:
    answer = definition_at(question.map_path, question.arguments.at_place)
    return _answer_printed(question.out_dir, "at", question.arguments.at_place, answer, _ask.AT_BUDGET)


def _context_command(question: _Question) -> int:
    # The same call the MCP `context` tool makes, at the same budget,
    # so a name asked here and asked there comes back byte for byte
    # the same.
    answer = context(question.map_path, question.arguments.context_name)
    return _answer_printed(question.out_dir, "context", question.arguments.context_name, answer,
                           _ask.CONTEXT_BUDGET)


def _nothing_changed_command(arguments: argparse.Namespace) -> int:
    # Not an error: a pipeline asking what to re-run after a
    # commit that changed nothing has its answer, and exit 0
    # is what says so. The file says it too, by being empty:
    # left as it was, it would hold the previous run's
    # selection and the next `xargs behave` would run the
    # last commit's scenarios and report them as this one's.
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
    # The same call the MCP `affected` tool makes, at the same
    # budget, so a change asked here and asked there comes back byte
    # for byte the same. `--changed` adds what git says moved to
    # whatever `--affected` already named, in that order and without
    # repeating a file both of them name.
    chosen = file_list(question.arguments.affected, sys.stdin.read)
    if question.arguments.changed is not None:
        repo = graph.load(question.out_dir).get("repo") or ""
        moved, problem = graph.changed_files(repo, question.arguments.changed)
        if problem:
            print(problem, file=sys.stderr)
            return 2
        chosen = list(dict.fromkeys(chosen + moved))
        if not chosen:
            return _nothing_changed_command(question.arguments)
    if question.arguments.affected_out:
        # The selection to the file, the answer a person reads to
        # stdout. A pipeline then parses a file it asked for rather
        # than an answer it has to cut a head off, and the two cannot
        # disagree: both come from one walk of the same map.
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
    # The same call the MCP `reaches` tool makes, at the same budget,
    # so a name asked here and asked there comes back byte for byte
    # the same.
    answer = reaches_answer(question.map_path, question.arguments.reaches)
    return _answer_printed(question.out_dir, "reaches", question.arguments.reaches, answer,
                           _ask.REACHES_BUDGET)


def _unreached_command(question: _Question) -> int:
    # `--limit` is how many definitions are ranked, not a character
    # budget: the two ceilings answer different questions, and the
    # MCP tool takes the same one under the same name.
    answer = unreached_answer(question.map_path, question.arguments.limit or UNREACHED_LIMIT)
    return _answer_printed(question.out_dir, "unreached",
                           str(question.arguments.limit or UNREACHED_LIMIT), answer,
                           _ask.UNREACHED_BUDGET)


def _path_command(question: _Question) -> int:
    # The same call the MCP `path` tool makes, at the same budget, so
    # a chain asked here and asked there comes back byte for byte the
    # same. Two names, comma separated, because a path has two ends
    # and a flag that took one of them would need a second flag to
    # say where to.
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
    # The same call the MCP `rank` tool makes, through the same
    # function. `--ask` alongside it is the tool's `words`: the names
    # in the question count ten times, which is aider's first
    # multiplier and the only one a question can move.
    # `--files` reads as "the files I am working in", which is what
    # `--rank`'s own argument is, so the two are one list rather than
    # one flag quietly answering the other's question.
    chosen = file_list(question.arguments.rank_files) + file_list(question.arguments.files,
                                                         sys.stdin.read)
    chosen = list(dict.fromkeys(chosen))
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
    # The same call the MCP `callees` tool makes, formatted by the
    # same function, so a name asked here and asked there comes back
    # byte for byte the same.
    json_path = os.path.join(question.out_dir, "framework_map.json")
    answer = callees_line(json_path, question.arguments.callees)
    return _answer_printed(question.out_dir, "callees", question.arguments.callees, answer, len(answer))


def _impact_command(question: _Question) -> int:
    json_path = os.path.join(question.out_dir, "framework_map.json")
    answer = impact(json_path, question.arguments.impact, question.arguments.impact_depth)
    return _answer_printed(question.out_dir, "impact", question.arguments.impact, answer, len(answer))


def _ask_command(question: _Question) -> int:
    # `--ask` answers from a map already on disk and never builds one, so
    # this is the one path that skips `conf = _config(repo)` below; a
    # project's `[synonyms]` still has to reach `ask()` from here.
    syn = _config(os.path.abspath(question.arguments.repo)).get("synonyms")
    _ask.set_synonyms(syn if isinstance(syn, dict) else {})
    spec_path = os.path.join(question.out_dir, "spec_map.md")
    scope = file_list(question.arguments.files, sys.stdin.read)
    _say_unknown(question.map_path, scope)
    pieces = []
    if os.path.exists(question.map_path):
        pieces.append(ask(question.map_path, question.arguments.ask, files=scope))
    if os.path.exists(spec_path):
        pieces.append(ask(spec_path, question.arguments.ask, files=scope))
    answer = "\n\n".join(pieces)
    answer += meaning_tail(question.out_dir, question.arguments.ask, answer)
    return _answer_printed(question.out_dir, "ask", question.arguments.ask, answer, 12000)


# In the order the first one given wins. Each flag names the code map and
# only the code map, except `--ask`, which is the fallback after them all.
_QUESTION_HANDLERS: tuple[tuple[Callable[[argparse.Namespace], bool], _QuestionHandler], ...] = (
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


def _reads_code_map_only(arguments: argparse.Namespace) -> bool:
    return any(asked(arguments) for asked, _handler in _QUESTION_HANDLERS)


def _asks_a_question(arguments: argparse.Namespace) -> bool:
    return bool(arguments.ask) or _reads_code_map_only(arguments)


def _answer_question(arguments: argparse.Namespace) -> int:
    out_dir = os.path.abspath(arguments.out)
    map_path = os.path.join(out_dir, "framework_map.md")
    # Both maps answer, because a question about this work is as likely to be
    # about what was asked for as about where the code is.
    spec_path = os.path.join(out_dir, "spec_map.md")
    # No map is not an answer. --sections said so and returned 1; --ask
    # printed the same complaint and returned 0; --callers said "nothing
    # in the map calls X" and returned 0, which is worse than a bad exit
    # code because it reports an empty result for a search that never
    # happened. A CI step or a hook that checks $? believed all three.
    #
    # "No map" means neither map. A `--specs` run writes spec_map.md
    # without a framework_map.md beside it, and `--ask` has always read
    # both, so a question about a ticket in a directory that holds only
    # the specification map is still a question this can answer.
    have_map = os.path.exists(map_path)
    if not have_map and not os.path.exists(spec_path):
        print(f"no map at {map_path}: build one with "
              f"`where-are-we --repo . --out {arguments.out}`", file=sys.stderr)
        return 1
    # Per flag, not per invocation. These are separate branches and
    # the first one given wins, so the question is what the branch that
    # will actually run needs, not what the command line also mentions.
    # `--ask x --callers foo` runs --callers, and gating on "did anyone
    # say --ask" let it answer "nothing in the map calls foo" from a
    # directory with no code map in it at all.
    if not have_map and _reads_code_map_only(arguments):
        # These read the code map and only the code map, so for
        # them the spec map beside it is not an answer. Say which file is
        # missing and which one is there.
        print(f"no map at {map_path}: {spec_path} is there, and only "
              f"--ask reads it", file=sys.stderr)
        return 1
    for asked, handler in _QUESTION_HANDLERS:
        if asked(arguments):
            return handler(_Question(arguments, out_dir, map_path))
    return _ask_command(_Question(arguments, out_dir, map_path))


def _fetch_specs(arguments: argparse.Namespace) -> int:
    key_re = specs.KEY
    spec_stdin = None
    if arguments.spec_source != "cmd":
        try:
            arguments.spec_cmd, key_re = specs.command_for(
                arguments.spec_source, os.path.abspath(arguments.repo))
        except ValueError as exc:
            print(f"--spec-source {arguments.spec_source}: {exc}", file=sys.stderr)
            return 2
        if arguments.spec_source == "linear":
            spec_stdin = specs.linear_query
    if not arguments.spec_cmd:
        print("--specs needs --spec-cmd: this tool does not know your tracker",
              file=sys.stderr)
        return 2
    out_dir = os.path.abspath(arguments.out)
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as exc:
        return _write_error(exc, out_dir)
    roots = [entry_key.strip() for entry_key in arguments.specs.split(",") if entry_key.strip()]
    say = None if arguments.quiet else (lambda text_line: print(text_line, flush=True))
    spec = specs.walk(arguments.spec_cmd, roots,
                      depth=arguments.spec_depth or specs.DEFAULT_DEPTH,
                      limit=arguments.spec_limit or specs.DEFAULT_LIMIT, say=say,
                      key_re=key_re, stdin=spec_stdin)
    # Both replaced only once both are written, so nothing reads a new
    # spec_map.json beside the previous spec_map.md.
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


def _serve_or_fetch(arguments: argparse.Namespace) -> int | None:
    if arguments.mcp:
        syn = _config(os.path.abspath(arguments.repo)).get("synonyms")
        _ask.set_synonyms(syn if isinstance(syn, dict) else {})
        return mcp.serve(os.path.abspath(arguments.out))
    if arguments.lsp:
        return lsp.serve(os.path.abspath(arguments.out), os.path.abspath(arguments.repo))
    if arguments.specs:
        return _fetch_specs(arguments)
    return None


def _checked_arguments(arguments: argparse.Namespace) -> int | None:
    # A bare flag with its variable unset names nothing to fetch, and saying
    # so beats a build that quietly skipped what was asked for.
    if arguments.specs == "":
        print("--specs needs ticket keys: name them, or set SPEC_ROOTS",
              file=sys.stderr)
        return 2
    if arguments.runs_api == "":
        print("--runs-api needs an endpoint: name it, or set RUNS_API_READ",
              file=sys.stderr)
        return 2
    # build() reads the endpoint from the environment, so a variable the
    # caller exported would fetch without the flag. This process's copy is
    # what the flag says and nothing else.
    if arguments.runs_api:
        os.environ["RUNS_API_READ"] = arguments.runs_api
    else:
        os.environ.pop("RUNS_API_READ", None)

    # Said before anything is previewed or answered, because both branches
    # would otherwise take a line that cannot mean what it says: a file to
    # write a selection into, and no selection asked for and no format to
    # write it in.
    if arguments.affected_out and not (arguments.affected or arguments.changed is not None):
        print("--affected-out needs --affected or --changed: it writes the "
              "selection they produce", file=sys.stderr)
        return 2
    if arguments.affected_out and not arguments.affected_format:
        print("--affected-out needs --affected-format behave or pytest: a "
              "selection is a runner's own list", file=sys.stderr)
        return 2
    return None


def _list_config_values(entry_value: str | list[str]) -> str:
    return ",".join(entry_value) if isinstance(entry_value, list) else entry_value


def _apply_config(arguments: argparse.Namespace, repo: str) -> None:
    # A project states its own invocation once, in .wawe.toml; the flags win.
    conf = _config(repo)
    if not arguments.product and conf.get("product"):
        arguments.product = _list_config_values(conf["product"])
    if arguments.out in (".", os.getenv("RUN_DIR", ".")) and conf.get("out"):
        arguments.out = conf["out"]
    if not arguments.agent_file and conf.get("agent_file"):
        arguments.agent_file = conf["agent_file"]
    if not arguments.only and conf.get("only"):
        arguments.only = _list_config_values(conf["only"])
    if not arguments.skip and conf.get("skip"):
        arguments.skip = _list_config_values(conf["skip"])
    if not arguments.max_lines and conf.get("max_lines"):
        arguments.max_lines = int(conf["max_lines"])
    if arguments.product:
        os.environ["PRODUCT_SRC"] = arguments.product
    if arguments.rules:
        os.environ["RULES_REPO"] = arguments.rules


def _docs_command(repo: str, out_dir: str, mode: str) -> int:
    rebuilt_map = build(repo, out_dir=out_dir)
    try:
        planned = propose_docs(repo, rebuilt_map, apply=(mode == "write"))
    except OSError as exc:
        # --docs write into a read-only checkout: name the file, do not
        # unwind through main() with a traceback.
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


def _watch_command(arguments: argparse.Namespace, repo: str, out_dir: str) -> NoReturn:
    last, last_root = "", None
    print(f"watching {repo}, every {arguments.watch}s — Ctrl-C to stop")
    while True:
        try:
            now_fp = fingerprint(repo)
            # The same two questions the one-shot path asks, in the same
            # order and for the same reason. The fingerprint is the cheap
            # one; when it says nothing has moved, the content root is
            # what catches a rewrite that put its timestamp back. A
            # watcher that asked only the first went on serving the old
            # parse for as long as it ran, which is worse than the
            # one-shot case it was fixed for: nothing else was ever going
            # to look.
            now_root = last_root
            if now_fp == last:
                if os.path.isdir(out_dir):
                    _load_parse_cache(out_dir)
                state.HASH_MARK = state.HASH_COUNT
                now_root = content_root(repo)
            if now_fp != last or now_root != last_root:
                last = now_fp
                # Before the build, same reasoning as the primary path:
                # build() only saves the parse cache into a directory that
                # already exists.
                os.makedirs(out_dir, exist_ok=True)
                # A whole rebuild, and the whole set of files, exactly as
                # the primary path writes them. build() clears the walk
                # and file caches itself, so an iteration sees files added
                # since the last one and forgets names deleted since.
                rebuilt_map = redact(build(repo, out_dir=out_dir, force=arguments.force))
                rebuilt_map["fingerprint"] = now_fp
                last_root = rebuilt_map.get("content_root")
                _write_artifacts(out_dir, rebuilt_map, arguments)
                new_counts = rebuilt_map["counts"]
                print(f"rebuilt: {new_counts['steps']} steps, {new_counts['scenarios']} scenarios")
        except Exception as exc:  # noqa: BLE001 - a watcher outlives the tree
            # A watcher is meant to outlive whatever the tree does to it.
            # One raised iteration used to end the loop for good, and the
            # map then quietly stopped following the repository: a file
            # deleted mid-walk, a full disk, an output directory replaced
            # underneath it. Say what happened, forget the fingerprint so
            # the next tick tries again even if nothing has moved since,
            # and keep watching. Ctrl-C is a BaseException and still stops.
            print(f"rebuild failed, still watching: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)
            last, last_root = "", None
        time.sleep(arguments.watch)


def _install_hook_command(arguments: argparse.Namespace, repo: str) -> int:
    msg = install_hook(repo, arguments.install_hook, arguments.product, arguments.out,
                       arguments.agent_file)
    print(msg)
    # Both messages say a write was refused rather than attempted: no
    # git hooks directory, or an existing file this tool will not guess
    # the shape of and overwrite.
    if "does not exist" in msg or "nothing was written" in msg:
        return 2
    return 0


def _alternate_mode(arguments: argparse.Namespace, repo: str, out_dir: str) -> int | None:
    if arguments.docs:
        return _docs_command(repo, out_dir, arguments.docs)
    if arguments.watch:
        _watch_command(arguments, repo, out_dir)
    if arguments.install_hook:
        return _install_hook_command(arguments, repo)
    return None


def _unchanged_exit(arguments: argparse.Namespace, repo: str, out_dir: str,
                    stamp_now: str) -> int | None:
    existing = os.path.join(out_dir, "framework_map.json")
    if arguments.force or arguments.init or not os.path.exists(existing):
        return None
    try:
        with open(existing, encoding="utf-8") as handle:
            previous = json.load(handle)
    except (OSError, ValueError):
        previous = {}
    # Both, in that order. The fingerprint is the cheap question -- has
    # anything been written here since -- and it answers no for the one
    # case that matters: a rewrite of the same byte count with the
    # timestamp put back. So when it says nothing moved, the content root
    # is asked, and it reads the stored hashes first and hashes only the
    # files whose stat block moved, which on a tree nobody touched is no
    # files at all. A map written before this key existed has no root to
    # compare against and is trusted on the fingerprint alone.
    if previous.get("fingerprint") != stamp_now:
        return None
    _load_parse_cache(out_dir)
    # What is hashed answering this question belongs to the build it
    # decides on, so `hashed N files` covers the whole invocation and
    # not only the half of it that happened after this line.
    state.HASH_MARK = state.HASH_COUNT
    prev_root = previous.get("content_root")
    if prev_root is not None and prev_root != content_root(repo):
        return None
    if not arguments.quiet:
        candidate = (previous.get("counts") or {})
        print(f"framework map: unchanged since it was built "
              f"({candidate.get('steps', 0)} steps, {candidate.get('scenarios', 0)} scenarios) "
              f"-> {out_dir}/framework_map.md")
    return 0


def _changed_lines(previous: dict[str, object], now: dict[str, object]) -> list[str]:
    changed = []
    # Which files moved, before which keys did. The map's `content_root`
    # says the tree is not the tree it was; these are the files that made
    # that true, and they are what a reader actually wants named.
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
            bits = []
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
            previous = json.load(handle)
    except (OSError, ValueError):
        print("no previous map in " + out_dir)
        return 1
    # Every line this prints is measured against the map already in
    # --out, and the hashes beside that map in the parse cache are the
    # record of what it was built from. So this build reads that record
    # and does not write over it: a --diff that rewrote the cache moved
    # its own baseline, and the same command over the same tree named the
    # files that moved the first time and nothing the second, while the
    # `content_root:` row went on saying the root had moved. The build
    # after this one writes the cache as usual.
    state.PARSE_CACHE_WRITES = False
    now = build(repo, out_dir=out_dir)
    print("\n".join(_changed_lines(previous, now)[:60]) or "nothing changed")
    return 0


def _map_with_also(arguments: argparse.Namespace, repo: str, out_dir: str) -> dict:
    # More than one repository, one map: a service and its client, or a monorepo
    # split across checkouts, are one system to whoever has to work on them.
    repos = [repo] + [os.path.abspath(element) for element in
                      (arguments.also.split(",") if arguments.also else []) if element]
    map_doc = build(repo, out_dir=None if arguments.init else out_dir, force=arguments.force)
    if len(repos) > 1:
        map_doc["also"] = {}
        for extra in repos[1:]:
            if not os.path.isdir(extra):
                continue
            os.environ["AGENT_REPO"] = extra
            # keep_indexes: --also is the one place where a second root's
            # names belong in the first root's map. The walk and file caches
            # are cleared by the reset either way, which is what the two
            # .clear() calls that used to be here did by hand.
            map_doc["also"][os.path.basename(extra)] = build(
                extra, out_dir=out_dir, keep_indexes=True, force=arguments.force)
        os.environ["AGENT_REPO"] = repo
        # The name index is a copy taken when the first root finished; the line
        # index is the live dict. So a second root's lines were searchable and
        # its names were not, and a question about a name defined in it came
        # back "nothing in the map defines this" — the one answer that sends a
        # reader off to grep with confidence.
        map_doc["definitions"] = dict(sorted(DEFINITIONS.items()))
        # And every home of every one of them, for the same reason: the spans
        # index is a copy taken when the first root finished.
        map_doc["spans"] = spans_index()
        # `xrefs` holds one row per span, so those rows are a copy of a copy:
        # rebuilt here from the merged index, or a merged map would carry a
        # table that names fewer files than the `spans` key beside it. The
        # `calls` and `imports` rows are the first root's, as
        # `call_graph_files` and `import_graph` are: a second root's call
        # graph is under `also`, and SCHEMA.md says so.
        # No root is passed: every site in the merged index carries the
        # absolute path of the root it was walked under, so a page object of
        # the second root names that root's file without anything here having
        # to work out which root it came from.
        map_doc["xrefs"] = sort_xrefs(
            [outcome for outcome in (map_doc.get("xrefs") or []) if outcome["edge"] != "declares"]
            + declares_rows(map_doc["spans"]))
        map_doc["indexed"] = dict(sorted(INDEXED.items()))
    return map_doc


def _semantic_line(arguments: argparse.Namespace, out_dir: str) -> str:
    # The semantic index, built from the map just written plus whatever
    # corpora the caller named. Free when nothing changed (content hash),
    # absent without complaint when the [semantic] extra is not installed -
    # the keyword ask stands alone then, exactly as it always did.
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


def _build_command(arguments: argparse.Namespace, repo: str, out_dir: str,
                   stamp_now: str) -> int:
    # Created before the build, not after: build() saves the parse cache into
    # out_dir itself, and only when out_dir already exists (a --docs preview,
    # a few lines up, never creates it and so never gets a cache file either).
    # --init writes into the repository, not out_dir, so it is excluded here
    # the same way. build() itself takes out_dir=None as "no cache", which
    # --init also needs: --out defaults to ".", so without this it would
    # write .wawe-cache.json into whatever directory --init ran from.
    if not arguments.init:
        try:
            os.makedirs(out_dir, exist_ok=True)
        except OSError as exc:
            return _write_error(exc, out_dir)
    map_doc = redact(_map_with_also(arguments, repo, out_dir))
    map_doc["fingerprint"] = stamp_now
    if arguments.init:
        try:
            print(init_manifest(repo, map_doc))
        except OSError as exc:
            return _write_error(exc, os.path.join(repo, ".framework-map.json"))
        return 0
    try:
        # The map files, the optional --html page and the --agent-file block
        # are one write step: an unwritable --out and an unwritable
        # --agent-file are the same complaint with a different path in it,
        # and the OSError carries which.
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


def _run_build(arguments: argparse.Namespace) -> int:
    # The rest of the module reads these through the environment, which is also
    # how the pipeline passes them; the flags simply set them first, so the
    # script is usable by hand on any repository without knowing that.
    os.environ["AGENT_REPO"] = repo = os.path.abspath(arguments.repo)
    _apply_config(arguments, repo)
    out_dir = arguments.out

    if not os.path.isdir(repo):
        print(f"framework_map: {repo} is not a directory", file=sys.stderr)
        return 2

    # Before the first write of any path below, and after the manifest has
    # had its say about --out and --agent-file, so the preview names the
    # paths this same command line would write.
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


def _dispatch(arguments: argparse.Namespace) -> int:
    problem = _checked_arguments(arguments)
    if problem is not None:
        return problem
    # The preview comes before the branches that serve, fetch or answer, so
    # asking what a command line writes never runs it. What each of them
    # would write is `_dry_run_answer`'s to say.
    if arguments.dry_run and (arguments.mcp or arguments.lsp or arguments.specs
                              or _asks_a_question(arguments)):
        return _dry_run_answer(arguments)
    # Answering from a map that already exists needs none of what follows: no
    # repository walk, no product roots, no config. It is a read.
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
    # Read off argv rather than parsed: `--effects -- <command line>` carries
    # a command line of its own, which is not this parser's to consume, and
    # the answer is about the tool rather than about any repository.
    #
    # Resolved through `flags_in`, not matched as a literal. argparse accepts
    # any unambiguous prefix, so `--effect` and `--eff` are `--effects`, and
    # the classifier resolves them the same way: matching the string alone
    # let `--effect` fall through to a build while `--effects -- ... --effect`
    # called that same line a read.
    if "--effects" in effects.flags_in(argv, effects.option_strings(arg_parser)):
        return _effects_command(arg_parser, argv)
    arguments = arg_parser.parse_args()
    arguments.repo = _resolve_repo(arguments.repo, arguments.out)
    return _dispatch(arguments)
