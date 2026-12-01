"""Serve the map over MCP, so asking it does not cost a shell transcript.

The command line works and is the wrong shape for an agent. Asked through a
shell, the question and the whole answer land in the conversation and are re-read
on every turn after — and the agent has to remember what the command is called,
which one of them did not: it spent a turn on `which where-are-us where-are-we`.

Through MCP the question is an argument and the answer is a tool result. Same
index, same regexes, same JSON file underneath. This module holds no model and
makes no network call; it reads what the mapper already wrote and hands back what
matches.

    where-are-we --mcp --out /runs/APF-1934

Speaks JSON-RPC over stdin and stdout, which is all MCP is on a pipe. No
dependencies, like the rest of this project.
"""

from __future__ import annotations

import json
import os
import sys

# Top level, both ways round: `mapper` is the layer below this one and does
# not import back. This and the `map_heads` above used to be imports inside
# functions, because the facade re-exported the command line and the command
# line imported this module.
from where_are_we import __version__, graph, mapper
from where_are_we.ask import (
    AFFECTED_BUDGET,
    AT_BUDGET,
    CONTEXT_BUDGET,
    GRAPH_BUDGET,
    IMPACT_MAX_DEPTH,
    MCP_SELECTORS,
    RANK_LIMIT,
    REACHES_BUDGET,
    UNREACHED_BUDGET,
    affected_tool_answer,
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
    unreached_answer,
)
from where_are_we.graph import UNREACHED_LIMIT

PROTOCOL = "2024-11-05"

TOOLS = [
    {
        "name": "ask",
        "description": (
            "Search this codebase's map for words or a name. Returns the exact "
            "file and line where a name is declared, then the sections of the "
            "map that mention the words — step phrases, page objects, features, "
            "and the ticket with everything it links to. Use this instead of "
            "grepping the repository: the map was built from the same files and "
            "is one lookup rather than a search. Ask everything you want to "
            "know at once: `words` takes a list, and a list is one turn where "
            "seven separate calls were seven."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "words": {
                    "type": ["string", "array"],
                    "items": {"type": "string"},
                    "description": ("a name, a phrase, or several words — or a "
                                    "list of them, answered in one call"),
                },
                "files": {
                    "type": ["string", "array"],
                    "items": {"type": "string"},
                    "description": ("the files you are working in: rows "
                                    "naming one of them are printed first "
                                    "inside every section, the rest follow. "
                                    "A path or a directory prefix, relative "
                                    "to the repository root"),
                },
            },
            "required": ["words"],
        },
    },
    {
        "name": "find",
        "description": (
            "Find a phrase anywhere in the indexed files, with the file and line "
            "of every hit. This is what a grep across the repository was for: the "
            "same files were already walked to build the map, so the answer is a "
            "lookup rather than a search. Use it for text — a step phrase, a "
            "scenario title, a label — and `defines` for a name. `phrase` takes "
            "a list: ask for every phrase you need in one call rather than one "
            "per turn."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "phrase": {"type": ["string", "array"],
                           "items": {"type": "string"},
                           "description": ("text to find, or a list of texts; "
                                           "case is ignored")},
                "limit": {"type": "integer",
                          "description": "how many hits to return (default 40)"},
            },
            "required": ["phrase"],
        },
    },
    {
        "name": "more",
        "description": (
            "Fetch what an answer left out, by the handle it printed. Every "
            "place `ask` and `find` cut a list short they end with one, in "
            "parentheses: `… 37 more matching rows (more:rows:step-phrases:"
            "invoice:12)`. Pass that string here and the rest of that same "
            "list comes back, continuing where the answer stopped, with the "
            "next handle when there is still more after it. Use it instead of "
            "asking the same question again at a bigger budget: this returns "
            "the part you have not seen rather than the part you have. "
            "`handle` takes a list."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "handle": {"type": ["string", "array"],
                           "items": {"type": "string"},
                           "description": ("a handle an answer printed, or a "
                                           "list of them")},
            },
            "required": ["handle"],
        },
    },
    {
        "name": "sections",
        "description": "List what the map contains, by section heading.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "callers",
        "description": (
            "Who calls a function or step, by name: every `<file>:<func>` "
            "whose call graph mentions it. Reads the same call graphs `ask` "
            "draws its 'Called by' block from, across Python, TypeScript, "
            "JavaScript and Go, and behave step functions. Cross-file only: "
            "a call from within the same file it is defined in is not "
            "counted. Matching is case-sensitive and exact, like the "
            "identifier itself. `name` takes a list; ask for several "
            "callees in one call."),
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": ["string", "array"],
                                    "items": {"type": "string"}}},
            "required": ["name"],
        },
    },
    {
        "name": "callees",
        "description": (
            "What a function calls, the other direction of `callers`: every "
            "callee of the functions named this, each with the file it is "
            "defined in. Same graphs, same languages, cross-file only: a "
            "call to a function defined in the same file is not in them. "
            "Matching is case-sensitive and exact. `name` takes a list."),
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": ["string", "array"],
                                    "items": {"type": "string"}}},
            "required": ["name"],
        },
    },
    {
        "name": "impact",
        "description": (
            "The blast radius of a name: every `<file>:<func>` that reaches "
            "it through the call graph, grouped by how many calls away it "
            "is. Depth 1 is what `callers` returns, depth 2 is who calls "
            "those, and so on to `depth` (1 to 6, 3 by default). Cycles are "
            "walked once. Ask this before changing a function, instead of "
            "chasing call sites outward by hand. Capped at 200 entries: "
            "there is no handle for the rest, because narrowing the depth "
            "is the better answer than paging."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": ["string", "array"],
                         "items": {"type": "string"}},
                "depth": {"type": "integer", "minimum": 1, "maximum": 6,
                          "description": "how many hops back to follow "
                                         "(default 3)"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "defines",
        "description": (
            "Where a name is declared, exactly, and everywhere it is declared: "
            "one line per name, each home as `file:start-end (kind)` in path "
            "order, so a name two files declare says both. Functions, classes, "
            "constants, types, step phrases and scenario names, from the code "
            "under test as well as the suite. An end of `?` means the language "
            "was read by the pattern table, which knows where a declaration "
            "starts and not where it stops. `name` takes a list; ask for all "
            "of them at once."),
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": ["string", "array"],
                                    "items": {"type": "string"}}},
            "required": ["name"],
        },
    },
    {
        "name": "at",
        "description": (
            "The whole definition that encloses a line: hand it the "
            "`file:line` a stack trace or a review comment names and get back "
            "the function or class it is inside, from its first line to its "
            "last. Use this instead of reading a file at a guessed offset. "
            "The innermost definition, whole lines, cut to a budget with a "
            "`more:` handle for the rest. When nothing encloses the line the "
            "answer says so and names the nearest declarations. `place` takes "
            "a list."),
        "inputSchema": {
            "type": "object",
            "properties": {"place": {"type": ["string", "array"],
                                     "items": {"type": "string"},
                                     "description": ("FILE:LINE, or a list of "
                                                     "them")}},
            "required": ["place"],
        },
    },
    {
        "name": "context",
        "description": (
            "Everything the map holds about one name, in one call: where it "
            "is declared and how far each declaration runs, the rows of the "
            "map that mention it, who calls it, what it calls, and its blast "
            "radius one hop out. This is `defines`, `ask`, `callers`, "
            "`callees` and `impact` fused, so landing on a name costs one "
            "round trip rather than five. Each block gets a fixed share of "
            "the budget and ends with a `more:` handle when it was cut; pass "
            "that handle to `more` for the rest of that block. `name` takes "
            "a list, and `limit` sets the budget in characters."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": ["string", "array"],
                         "items": {"type": "string"},
                         "description": ("a declared name, or a list of them")},
                "limit": {"type": "integer",
                          "description": ("characters one answer may take "
                                          "(default 12000)")},
            },
            "required": ["name"],
        },
    },
    {
        "name": "affected",
        "description": (
            "Which tests a change reaches: hand it the files a change "
            "touched and get back the scenarios whose steps call into them, "
            "the feature files those scenarios are in, the routes and page "
            "objects reached, and the files the graph holds no row for, so "
            "you know what the answer does not cover. Walks the map's own "
            "`xrefs` call rows upward, callee to caller, to `depth` hops (1 "
            "to 12, 6 by default). Ask it before running a suite: it is the "
            "selection, not a search. `format` returns a runner's own list "
            "instead of the blocks, `behave` arguments (one --name per "
            "affected scenario) or `pytest` node ids. A selection that fits "
            "this reply comes back whole; one that does not comes back as "
            f"its count, its first {MCP_SELECTORS} selectors and the "
            "`--affected-out FILE` command that writes all of it, because a "
            "selection cut in half is a test run that misses tests. `files` "
            "takes a list, relative to the repository root, and a directory "
            "prefix counts."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "files": {"type": ["string", "array"],
                          "items": {"type": "string"},
                          "description": ("the files a change touched, or a "
                                          "directory prefix, relative to the "
                                          "repository root")},
                "depth": {"type": "integer", "minimum": 1, "maximum": 12,
                          "description": ("how many call hops to follow "
                                          "upward (default 6)")},
                "format": {"type": "string", "enum": ["behave", "pytest"],
                           "description": ("a runner's own selection instead "
                                           "of the blocks")},
            },
            "required": ["files"],
        },
    },
    {
        "name": "reaches",
        "description": (
            "Which tests reach one name: hand it a product function or "
            "class and get back the scenarios whose steps call into it, "
            "grouped by feature file with the chain of calls for the first "
            "scenario of each, the pytest cases that reach it, and the "
            "routes reached. The other direction of `affected`, over the "
            "same `xrefs` call rows and with no depth cap, because the "
            "question is whether anything reaches this at all. A class is "
            "answered by what is declared inside its span, so a page object "
            "is reached through its methods; where the parser did not find "
            "where the class stops the first line says the counts are a "
            "floor. Ask it before changing a function, and before deleting "
            "one."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string",
                         "description": ("a declared function or class name")},
            },
            "required": ["name"],
        },
    },
    {
        "name": "unreached",
        "description": (
            "What no test reaches: every product function and class with no "
            "call path up to a behave step function, a pytest case, or a "
            "declaration in the files another runner holds its cases in, "
            "grouped by file and ranked by the map's own `rank`, best "
            "first. Product is every file that declares something and that "
            "the map does not name as suite; the files set aside that way "
            "are listed in the answer, because a file the map miscalls a "
            "page object drops out of this count entirely. The first line "
            "states how much of the call graph resolved, which is how much "
            "of the list is untested rather than unknown, so read it before "
            "treating the list as coverage; where the product is checked "
            "out under a root of its own it also says that no call edge "
            "crosses into it. `limit` is how many definitions are ranked "
            "and printed (default 200)."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1,
                          "description": ("how many definitions to rank and "
                                          "print (default 200)")},
            },
        },
    },
    {
        "name": "path",
        "description": (
            "How one function reaches another: the shortest call chain from "
            "`a` to `b` over the map's own `xrefs` call rows, one hop per "
            "line with the rule that placed each edge and the line the call "
            "is on. Ask it instead of running `callers` or `callees` outward "
            "hop after hop and joining the answers by hand. Each end is a "
            "name, or `FILE:NAME` where several files declare it. A cycle is "
            "walked once, and a hop through an ambiguous edge names every "
            "file that declares the callee. Only cross-file calls are in the "
            "graph, so a hop inside one file is not one this can walk; where "
            "there is no chain within `depth` hops (1 to 12, 6 by default) "
            "the answer says how far the walk got."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "a": {"type": "string",
                      "description": "the name the chain starts at, or "
                                     "FILE:NAME"},
                "b": {"type": "string",
                      "description": "the name it has to reach, or FILE:NAME"},
                "depth": {"type": "integer", "minimum": 1, "maximum": 12,
                          "description": ("how many call hops to follow "
                                          "forward (default 6)")},
            },
            "required": ["a", "b"],
        },
    },
    {
        "name": "range",
        "description": (
            "The lines an edit needs: every home of one name as "
            "`file:start-end kind`, the text of the shortest one, and the "
            "three numbers an editor anchors on, the first line, the last, "
            "and the one after the last, each with the text of that line. "
            "Call this before an `Edit` instead of reading the file at a "
            "guessed offset: an insertion after the last line lands outside "
            "the definition rather than inside it. One caveat, and the first "
            "line repeats it whenever it applies: a line holding `[redacted]` "
            "had a value that looked like a secret written over on the way "
            "into the map, so it is not the line on disk and an edit anchored "
            "on it will not match. An end of `?` is a declaration this map "
            "could not measure, and the row says why. How the sites were "
            "chosen is a `## How this was counted` block under the answer. "
            "Reads only; it writes nothing."),
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string",
                                    "description": "a declared name"}},
            "required": ["name"],
        },
    },
    {
        "name": "dead",
        "description": (
            "The definitions no `xrefs` call row lands on, grouped by file. "
            "Read it as questions, not as dead code: only cross-file calls "
            "are in the graph, so a function called from the file that "
            "declares it is on the list, and so is one whose callers the "
            "resolver could not place, which is what a call through an "
            "imported module looks like. On a library most rows are "
            "unplaceable calls rather than dead definitions; on a test suite, "
            "where a page object is called from step modules, it is sharp. A "
            "route handler, a step function, an entry point, a dunder and a "
            "test case are left out. The first line carries the counts and "
            "that one caveat; the whole exclusion list, the file kinds "
            "counted and the rest of the rules are rows of a "
            "`## How this was counted` block under the answer. Never delete "
            "from this list without checking the callers yourself. `limit` is "
            "how many files come back (40 by default)."),
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1,
                                     "description": ("how many files "
                                                     "(default 40)")}},
        },
    },
    {
        "name": "hot",
        "description": (
            "Where to look first in a review: the definitions with the most "
            "of the codebase behind them that also change the most, ranked "
            "by the map's own `rank` score times the commits its "
            "most-changed-files section counted, with both numbers shown so "
            "you can see which of the two put a row where it is. Two bounds: "
            "that section is the forty busiest files of the last ninety days, "
            "so a file outside it counts 1 however often it changed, and a "
            "map built before the `git_commits` key can only count the five "
            "commit lines kept per file, where every count reads `5+` and "
            "means five or more. `limit` is how many "
            "definitions come back (40 by default). The first line carries "
            "the counts and the forty-file bound; the rest, including the "
            "older-map cap, is a `## How this was counted` block under the "
            "answer."),
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1,
                                     "description": ("how many definitions "
                                                     "(default 40)")}},
        },
    },
    {
        "name": "rank",
        "description": (
            "What this repository is built around, best first: the "
            "definitions with the most of the codebase behind them, by "
            "PageRank over the graph of which file references which file's "
            "names. Ask it before reading anything in an unfamiliar tree, "
            "and give `files` to ask the better question: what should I "
            "read given that I am editing these. A definition ten files "
            "reach outranks one nothing calls, which is not something "
            "counting word matches can tell you. `words` weighs the names "
            "in your question ten times. Not a search: `ask` answers what "
            "mentions a word, this answers what matters."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "files": {"type": ["string", "array"],
                          "items": {"type": "string"},
                          "description": ("the files you are working in, or "
                                          "a directory prefix; the ranking "
                                          "is personalised on them. Omit for "
                                          "the repository's own order")},
                "words": {"type": ["string", "array"],
                          "items": {"type": "string"},
                          "description": ("names you are asking about, worth "
                                          "ten times an identifier you did "
                                          "not mention")},
                "limit": {"type": "integer",
                          "description": "how many definitions (default 200)"},
            },
        },
    },
]


class _BadParams(Exception):
    """A request's shape was wrong: reply -32602, do not touch the map."""


def _reply(outcome: dict, ident) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": ident,
                                 "result": outcome}) + "\n")
    sys.stdout.flush()


def _reply_error(code: int, message: str, ident) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": ident,
                                 "error": {"code": code,
                                           "message": message}}) + "\n")
    sys.stdout.flush()


def _is_str_or_str_list(entry_value) -> bool:
    """`words`/`name`/`phrase` accept a bare string or a list of strings."""
    if isinstance(entry_value, str):
        return True
    if isinstance(entry_value, (list, tuple)):
        return all(isinstance(element, str) for element in entry_value)
    return False


def each_of(entry_value) -> list:
    """One argument or several. A list is one turn where seven calls were seven.

    Watched on APF-1934: a branch asked the map seven times in a row, then twice
    more, then twice more — thirty-four lookups in one session, each a round
    trip through the model at a hundred and fifty thousand tokens of context.
    Nothing about the questions needed the previous answer; they were simply the
    only shape the tool had.
    """
    if isinstance(entry_value, (list, tuple)):
        return [str(element) for element in entry_value if str(element).strip()]
    content = str(entry_value or "").strip()
    return [content] if content else []


# What one call may put into the conversation, in characters. It is a budget for
# the call, not for each question in it: batching without one turns a saving into
# a multiplier — five phrases at the old per-question size would have been thirty
# thousand tokens arriving in a single answer, and every turn after that one pays
# for them again. Measured on APF-1934, `ask` alone was adding 9,808 tokens per
# call at two maps of twelve thousand characters each.
_ANSWER_BUDGET = 12000
# Hits, not characters, and the same reasoning: forty per phrase across a list of
# six is two hundred and forty lines nobody asked for as a block.
_HIT_BUDGET = 40


def batch_share(budget: int, number: int, floor: int) -> int:
    """A batch splits the budget it would have spent on one question."""
    return max(floor, budget // max(1, number))


def batch_joined(pairs) -> str:
    """Answers labelled by their question, so a batch stays readable.

    A single question keeps its bare answer: labelling one thing is noise.
    """
    pairs = list(pairs)
    if len(pairs) == 1:
        return pairs[0][1]
    return "\n\n".join(f"### {query_text}\n{first_item}" for query_text, first_item in pairs)


# Paths this session must not be shown, as prefixes relative to the repository
# root, colon-separated. Read once: a server serves one session.
#
# The map indexes a whole checkout, and a checkout can hold work that belongs to
# somebody else. A pipeline that fans a ticket out into a directory per branch
# is the case this was written for: every branch shares the tree, none of them
# shares the other's registry, and a branch shown its neighbour's files reads
# them as a clash with its own. One did, on 2026-09-14: it found its own step
# phrase in a sibling's directory, renamed its work to avoid a collision that
# could not happen in its own run, and spent twenty-nine of its forty-five
# minutes on it.
#
# Hidden, not filtered silently: every answer that loses lines says how many and
# why, because an answer that quietly omits what the map holds is the one way
# this tool can be wrong rather than short.
_HIDE_RAW = os.getenv("WAWE_HIDE") or ""
_HIDE = tuple(path_item.strip().strip("/") for path_item in _HIDE_RAW.split(":") if path_item.strip())


def _hide(body_text: str) -> str:
    """BODY without the lines that name a hidden path, and a word about it."""
    if not _HIDE or not body_text:
        return body_text
    kept, dropped = [], 0
    for text_line in body_text.splitlines():
        if any(heading in text_line for heading in _HIDE):
            dropped += 1
            continue
        kept.append(text_line)
    if not dropped:
        return body_text
    what = ", ".join(_HIDE)
    kept.append(f"\n({dropped} row(s) under {what} are another branch's work "
                f"and are not shown: they share this checkout and nothing else, "
                f"and a phrase you find there is not a collision with yours.)")
    return "\n".join(kept)


def text_reply(body_text: str) -> dict:
    return {"content": [{"type": "text", "text": _hide(body_text)}]}


def _dispatch(mapper, out_dir: str, map_path: str, method, ident, *, request_params) -> None:
    """One request, fully validated before anything is read or written.

    Raises `_BadParams` for a malformed request (the caller replies -32602)
    and lets any other exception through (the caller replies -32603); a
    request that dispatches cleanly always replies for itself.
    """
    if method == "initialize":
        _reply({"protocolVersion": PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "where-are-we",
                               "version": __version__}}, ident)
        return
    if method == "tools/list":
        _reply({"tools": TOOLS}, ident)
        return
    if method != "tools/call":
        if ident is not None:
            _reply({}, ident)
        return

    if not isinstance(request_params, dict):
        raise _BadParams("params must be an object")
    name_section = request_params.get("name")
    arguments = request_params.get("arguments")
    if arguments is None:
        arguments = {}
    elif not isinstance(arguments, dict):
        raise _BadParams("arguments must be an object")

    if name_section == "ask":
        words_field = arguments.get("words")
        if words_field is not None and not _is_str_or_str_list(words_field):
            raise _BadParams("words must be a string or a list of strings")
        files_field = arguments.get("files")
        if files_field is not None and not _is_str_or_str_list(files_field):
            raise _BadParams("files must be a string or a list of strings")
        # `-` is the command line's "read the list on stdin", and stdin here
        # is the JSON-RPC pipe: an argument that named it would take the
        # session's next request for a file list. A client that wants a list
        # sends a list.
        scope = [file_path for file_path in file_list(files_field) if file_path != "-"]
        spec = os.path.join(out_dir, "spec_map.md")
        has_spec = os.path.exists(spec)

        def _ask_one(words: str, room: int) -> str:
            # Two maps, so the room is split between them rather than
            # spent twice: the framework map and the spec map each used
            # to return a full allowance, doubling every answer.
            each = room // 2 if has_spec else room
            answer = mapper.ask(map_path, words, each, scope)
            if has_spec:
                answer += "\n\n" + mapper.ask(spec, words, each, scope)
            # The MCP is how sessions actually ask; leaving the
            # semantic tail on the CLI alone gave meaning to the one
            # caller nobody uses.
            # The tail shares the answer's room rather than adding to it:
            # a third of the room at most, and never more than is left.
            # meaning_tail(room=0) is not safe — its header line is
            # written before the room check, so it can come back
            # non-empty even at room=0; guarded here instead.
            left = max(room - len(answer), 0)
            if left:
                answer += mapper.meaning_tail(out_dir, words, answer,
                                              room=min(room // 3, left))
            return answer

        asked = each_of(words_field) or [""]
        room = batch_share(_ANSWER_BUDGET, len(asked), 1500)
        pairs = []
        for word in asked:
            first_item = _ask_one(word, room)
            log_answer(out_dir, "ask", word, first_item, room)
            pairs.append((word, first_item))
        _reply(text_reply(batch_joined(pairs)), ident)
    elif name_section == "defines":
        name_field = arguments.get("name")
        if name_field is not None and not _is_str_or_str_list(name_field):
            raise _BadParams("name must be a string or a list of strings")
        wanted = each_of(name_field)
        # One pass over the map for the whole list: spans_for
        # already takes several names, and reading the map once per name
        # is the cost this batching exists to remove.
        hits = mapper.spans_for(map_path, [word.lower() for word in wanted])
        answer = ("\n".join(hits) if hits
                  else "no declaration of "
                       + ", ".join(repr(word) for word in wanted)
                       + " in the map")
        log_answer(out_dir, "defines", ", ".join(wanted), answer,
                   len(answer))
        _reply(text_reply(answer), ident)
    elif name_section == "at":
        place_field = arguments.get("place")
        if place_field is not None and not _is_str_or_str_list(place_field):
            raise _BadParams("place must be a string or a list of strings")
        wanted = each_of(place_field)
        room = batch_share(AT_BUDGET, len(wanted), 1500)
        pairs = []
        for place in wanted:
            answer = definition_at(map_path, place, room)
            log_answer(out_dir, "at", place, answer, room)
            pairs.append((place, answer))
        _reply(text_reply(batch_joined(pairs) if pairs
                     else "give me a place: FILE:LINE"), ident)
    elif name_section == "context":
        name_field = arguments.get("name")
        if name_field is not None and not _is_str_or_str_list(name_field):
            raise _BadParams("name must be a string or a list of strings")
        limit_field = arguments.get("limit")
        if limit_field is not None and not isinstance(limit_field, int):
            raise _BadParams("limit must be an integer")
        wanted = each_of(name_field)
        # The same split every other batching tool here makes, off the budget
        # `--context` prints at, so one name through the tool and one name
        # through the flag are the same answer byte for byte.
        limit = int(limit_field or CONTEXT_BUDGET)
        room = batch_share(limit, len(wanted), 1500)
        pairs = []
        for word in wanted:
            answer = context(map_path, word, room)
            log_answer(out_dir, "context", word, answer, room)
            pairs.append((word, answer))
        _reply(text_reply(batch_joined(pairs) if pairs else "give me a name"), ident)
    elif name_section == "affected":
        files_field = arguments.get("files")
        if files_field is not None and not _is_str_or_str_list(files_field):
            raise _BadParams("files must be a string or a list of strings")
        depth_field = arguments.get("depth")
        if depth_field is not None and (not isinstance(depth_field, int)
                                        or isinstance(depth_field, bool)
                                        or depth_field < 1
                                        or depth_field > graph.MAX_DEPTH):
            raise _BadParams("depth must be an integer from 1 to "
                             f"{graph.MAX_DEPTH}")
        fmt_field = arguments.get("format")
        if fmt_field is not None and (not isinstance(fmt_field, str)
                                      or fmt_field not in graph.FORMATS):
            raise _BadParams("format must be one of "
                             + ", ".join(graph.FORMATS))
        # `-` is the command line's "read the list on stdin", and stdin here
        # is the JSON-RPC pipe, as it is for `ask`.
        chosen = [file_entry for file_entry in file_list(files_field) if file_entry != "-"]
        depth = graph.DEFAULT_DEPTH if depth_field is None else int(depth_field)
        # One question, so the whole budget: the files are one change rather
        # than a list of separate questions, and the flag prints at the same
        # ceiling, which is what makes the two byte for byte identical.
        answer = affected_tool_answer(map_path, chosen, depth,
                                      fmt_field or "", AFFECTED_BUDGET)
        log_answer(out_dir, "affected", ",".join(chosen), answer,
                   AFFECTED_BUDGET)
        _reply(text_reply(answer), ident)
    elif name_section == "reaches":
        name_field = arguments.get("name")
        if name_field is not None and not isinstance(name_field, str):
            raise _BadParams("name must be a string")
        # One question, so the whole budget, and the flag prints at the same
        # ceiling, which is what makes the two byte for byte identical.
        answer = reaches_answer(map_path, name_field or "", REACHES_BUDGET)
        log_answer(out_dir, "reaches", name_field or "", answer,
                   REACHES_BUDGET)
        _reply(text_reply(answer), ident)
    elif name_section == "unreached":
        limit_field = arguments.get("limit")
        if limit_field is not None and (not isinstance(limit_field, int)
                                        or isinstance(limit_field, bool)
                                        or limit_field < 1):
            raise _BadParams("limit must be a positive integer")
        map_rows = int(limit_field or UNREACHED_LIMIT)
        answer = unreached_answer(map_path, map_rows, UNREACHED_BUDGET)
        log_answer(out_dir, "unreached", str(map_rows), answer, UNREACHED_BUDGET)
        _reply(text_reply(answer), ident)
    elif name_section == "path":
        ends = []
        for field in ("a", "b"):
            entry_value = arguments.get(field)
            if not isinstance(entry_value, str) or not entry_value.strip():
                raise _BadParams(f"{field} must be a name, or FILE:NAME")
            ends.append(entry_value.strip())
        depth_field = arguments.get("depth")
        if depth_field is not None and (not isinstance(depth_field, int)
                                        or isinstance(depth_field, bool)
                                        or depth_field < 1
                                        or depth_field > graph.MAX_DEPTH):
            raise _BadParams("depth must be an integer from 1 to "
                             f"{graph.MAX_DEPTH}")
        depth = graph.DEFAULT_DEPTH if depth_field is None else int(depth_field)
        # One question, so the whole budget, and the same ceiling the flag
        # prints at, which is what makes the two byte for byte identical.
        answer = path_answer(map_path, ends[0], ends[1], depth, GRAPH_BUDGET)
        log_answer(out_dir, "path", ",".join(ends), answer, GRAPH_BUDGET)
        _reply(text_reply(answer), ident)
    elif name_section == "range":
        name_field = arguments.get("name")
        if not isinstance(name_field, str) or not name_field.strip():
            raise _BadParams("name must be a declared name")
        answer = range_answer(map_path, name_field.strip(), GRAPH_BUDGET)
        log_answer(out_dir, "range", name_field.strip(), answer, GRAPH_BUDGET)
        _reply(text_reply(answer), ident)
    elif name_section in ("dead", "hot"):
        limit_field = arguments.get("limit")
        if limit_field is not None and (not isinstance(limit_field, int)
                                        or isinstance(limit_field, bool)
                                        or limit_field < 1):
            raise _BadParams("limit must be a positive integer")
        default = graph.DEAD_LIMIT if name_section == "dead" else graph.HOT_LIMIT
        map_rows = int(limit_field or default)
        answer = (dead_answer if name_section == "dead" else hot_answer)(
            map_path, map_rows, GRAPH_BUDGET)
        log_answer(out_dir, name_section, str(map_rows), answer, GRAPH_BUDGET)
        _reply(text_reply(answer), ident)
    elif name_section == "rank":
        files_field = arguments.get("files")
        if files_field is not None and not _is_str_or_str_list(files_field):
            raise _BadParams("files must be a string or a list of strings")
        words_field = arguments.get("words")
        if words_field is not None and not _is_str_or_str_list(words_field):
            raise _BadParams("words must be a string or a list of strings")
        limit_field = arguments.get("limit")
        if limit_field is not None and (not isinstance(limit_field, int)
                                        or isinstance(limit_field, bool)
                                        or limit_field < 1):
            raise _BadParams("limit must be a positive integer")
        chosen = [path_entry for path_entry in file_list(files_field) if path_entry != "-"]
        answer = rank_lines(map_path, chosen, each_of(words_field),
                            int(limit_field or RANK_LIMIT))
        log_answer(out_dir, "rank", ",".join(chosen), answer, len(answer))
        _reply(text_reply(answer), ident)
    elif name_section == "callers":
        name_field = arguments.get("name")
        if name_field is not None and not _is_str_or_str_list(name_field):
            raise _BadParams("name must be a string or a list of strings")
        json_path = os.path.join(out_dir, "framework_map.json")
        wanted = each_of(name_field)
        lines = []
        for word in wanted:
            hits = callers(json_path, word)
            lines.append(f"{word}: " + ", ".join(hits) if hits
                         else f"nothing in the map calls {word}")
        answer = "\n".join(lines)
        log_answer(out_dir, "callers", ", ".join(wanted), answer,
                   len(answer))
        _reply(text_reply(answer), ident)
    elif name_section == "callees":
        name_field = arguments.get("name")
        if name_field is not None and not _is_str_or_str_list(name_field):
            raise _BadParams("name must be a string or a list of strings")
        json_path = os.path.join(out_dir, "framework_map.json")
        wanted = each_of(name_field)
        lines = []
        for word in wanted:
            first_item = callees_line(json_path, word)
            # One log line per name, as `impact` does: a batch of five names
            # is five answers, and one row holding all of them says nothing
            # about what any of them cost.
            log_answer(out_dir, "callees", word, first_item, len(first_item))
            lines.append(first_item)
        _reply(text_reply("\n".join(lines)), ident)
    elif name_section == "impact":
        name_field = arguments.get("name")
        if name_field is not None and not _is_str_or_str_list(name_field):
            raise _BadParams("name must be a string or a list of strings")
        depth_field = arguments.get("depth")
        # The schema says 1 to 6, and a request outside it is a malformed
        # request, not a question to answer: it used to come back as a
        # result whose text complained, which a client reads as an answer.
        if depth_field is not None and (not isinstance(depth_field, int)
                                        or isinstance(depth_field, bool)
                                        or depth_field < 1
                                        or depth_field > IMPACT_MAX_DEPTH):
            raise _BadParams("depth must be an integer from 1 to "
                             f"{IMPACT_MAX_DEPTH}")
        json_path = os.path.join(out_dir, "framework_map.json")
        depth = 3 if depth_field is None else int(depth_field)
        wanted = each_of(name_field)
        pairs = []
        for word in wanted:
            first_item = impact(json_path, word, depth)
            log_answer(out_dir, "impact", word, first_item, len(first_item))
            pairs.append((word, first_item))
        _reply(text_reply(batch_joined(pairs) if pairs else ""), ident)
    elif name_section == "find":
        phrase_field = arguments.get("phrase")
        if phrase_field is not None and not _is_str_or_str_list(phrase_field):
            raise _BadParams("phrase must be a string or a list of strings")
        limit_field = arguments.get("limit")
        if limit_field is not None and not isinstance(limit_field, int):
            raise _BadParams("limit must be an integer")
        phrases = each_of(phrase_field) or [""]
        limit = int(limit_field or _HIT_BUDGET)
        room = batch_share(limit, len(phrases), 5)
        pairs = []
        for path_item in phrases:
            first_item = mapper.find_text(out_dir, path_item, room)
            log_answer(out_dir, "find", path_item, first_item, room)
            pairs.append((path_item, first_item))
        _reply(text_reply(batch_joined(pairs)), ident)
    elif name_section == "more":
        handle_field = arguments.get("handle")
        if handle_field is not None and not _is_str_or_str_list(handle_field):
            raise _BadParams("handle must be a string or a list of strings")
        handles = each_of(handle_field) or [""]
        # The same budget `ask` gets, split the same way across a list: what
        # a handle fetches lands in the conversation exactly like the answer
        # that printed it, and costs the same on every turn after.
        room = batch_share(_ANSWER_BUDGET, len(handles), 1500)
        pairs = []
        for heading in handles:
            first_item = mapper.more(map_path, heading, room)
            log_answer(out_dir, "more", heading, first_item, room)
            pairs.append((heading, first_item))
        _reply(text_reply(batch_joined(pairs)), ident)
    elif name_section == "sections":
        try:
            answer = "\n".join(map_heads(map_path))
            log_answer(out_dir, "sections", "", answer, len(answer))
            _reply(text_reply(answer), ident)
        except OSError as exc:
            _reply(text_reply(f"no map at {map_path}: {exc}"), ident)
    else:
        _reply(text_reply(f"no tool named {name_section!r}"), ident)


def serve(out_dir: str) -> int:
    """Read requests until stdin closes. One request, one answer, no state.

    A malformed request never takes the server down with it: its dispatch is
    wrapped so a bad shape gets a JSON-RPC -32602 and anything else gets a
    -32603, and the loop reads the next line either way. The client that
    closes its end of the pipe mid-answer (`| head`, a killed editor) gets a
    quiet exit instead of a BrokenPipeError traceback.
    """
    map_path = os.path.join(out_dir, "framework_map.md")

    try:
        for raw_line in sys.stdin:
            text_line = raw_line.strip()
            if not text_line:
                continue
            try:
                request = json.loads(text_line)
            except ValueError:
                continue
            if not isinstance(request, dict):
                continue  # not a JSON-RPC object; nothing sane to reply to
            method, ident = request.get("method"), request.get("id")
            params_section = request.get("params")
            if params_section is None:
                params_section = {}
            try:
                _dispatch(mapper, out_dir, map_path, method, ident=ident, request_params=params_section)
            except _BadParams as exc:
                _reply_error(-32602, str(exc), ident)
            except BrokenPipeError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep serving the pipe
                _reply_error(-32603, str(exc), ident)
    except BrokenPipeError:
        # The reader went away (`| head`, a killed editor). Redirect our
        # stdout to devnull first so the interpreter's own shutdown flush
        # does not raise the same error a second time on the way out.
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)
    return 0
