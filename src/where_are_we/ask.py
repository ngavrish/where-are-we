"""`ask()`: the part of the map that mentions these words, and nothing else.

Moved out of `mapper.py` because three places there trimmed a list to a
budget, each with its own copy of "keep whole items in order while they fit,
count what didn't" — the definitions block, a section's matching rows, and
`_cap_sections`'s per-section share. `fit_lines` is that one loop; everything
below it is naming what goes in and out.
"""

import collections
import hashlib
import json
import math
import os
import re
from datetime import UTC, datetime
from itertools import accumulate

from where_are_we import source

# Named imports rather than `from . import graph`: that spelling names the
# package as well as the module, and this module is one the package's own
# `__init__` can reach, so it would put `ask` on a cycle with the facade.
# `tests/golden/import_graph.py` is what says so.
from where_are_we._mapper import rank as _rank_graph
from where_are_we.graph import BLOCKS as AFFECTED_BLOCKS
from where_are_we.graph import (
    DEAD_BLOCKS,
    DEAD_LIMIT,
    DEAD_NAMES,
    DEFAULT_DEPTH,
    HOT_BLOCKS,
    HOT_LIMIT,
    HOT_NAMES,
    PATH_BLOCKS,
    PATH_NAMES,
    RANGE_BLOCKS,
    RANGE_NAMES,
    REACHES_BLOCKS,
    REACHES_HEADS,
    REACHES_NAMES,
    UNREACHED_BLOCKS,
    UNREACHED_HEADS,
    UNREACHED_LIMIT,
    UNREACHED_NAMES,
    affected,
    block_lines,
    dead,
    dead_head,
    dead_lines,
    dead_summary,
    format_head,
    hot,
    hot_head,
    hot_lines,
    hot_summary,
    path,
    path_head,
    path_lines,
    path_summary,
    range_head,
    range_lines,
    range_summary,
    reaches,
    reaches_lines,
    reaches_summary,
    selectors,
    summary,
    symbol_range,
    unreached,
    unreached_lines,
    unreached_summary,
)
from where_are_we.graph import FORMATS as AFFECTED_FORMATS
from where_are_we.graph import HEADS as AFFECTED_HEADS
from where_are_we.graph import NAMES as AFFECTED_NAMES
from where_are_we.graph import load as load_map

# The default `--rank` and the MCP `rank` tool print, and the length of the
# map's own `rank` key. The same number in both, so `--rank` with no files is
# the stored ranking rather than a prefix of it.
RANK_LIMIT = _rank_graph.TOP

RESERVE_TAIL = 96  # the prose of a section's tail line ("… 37 more matching
# rows; 210 rows in this section do not mention these words"), paid for up
# front so the tail never pushes an answer past its limit. Longer than any
# tail the two counts can produce.
RESERVE_DEFINED = 32  # the "… N more definitions" line in `## Defined here`,
# paid for up front the same way.
RESERVE_CONTEXT = 48  # the "… N more lines" tail under one `context` block,
# paid for up front the same way. Longer than that line can be without its
# handle, which is the longer of its two forms: "… 123456 more lines; no room
# for a handle" is 41 characters, and the count is a line number, so no block
# gets near six digits of them.
# What a tail's `(more:...)` handles cost is not a constant and is not
# reserved up front. Reserving a fixed amount from every section's row budget
# would have cost a row in 26 of the 150 golden answers, including sections
# that print no tail at all and so carry no handle; the room a tail actually
# leaves over already covers the handle in 74 of the 76 places the golden
# suite prints one. So `_rows_chunk` and `_defined_here` fit their rows first,
# build the finished block, measure it, and hand room back to the tail only
# when the handle does not fit beside the rows, and then exactly the handle's
# own length. A row nobody can ask for again is worse than a row this answer
# does not print, so the handle wins that trade and the rows go.
#
# The give-back was capped at a constant, which was the same mistake one step
# down: a handle carries the question itself, percent-encoded, so a
# 200-character question is a 290-character handle and a 200-character one in
# a script that needs three bytes a character is 794, and past the cap those
# sections printed a tail with no handle and their rows were unreachable. The
# cap is now the section's own row budget: a tail may give up every row it
# had, and no more. A question longer than the whole budget still cannot
# carry a per-section handle; then the tail keeps its counts, and the
# `sections` handle points back at the section so a wider call can reach it.

# Handles: `more:<kind>:<payload>`, a string an answer prints and `more()`
# resolves. Nothing is stored between the two calls. The payload names the
# section, the words and how far into the list this answer got, and `more()`
# recomputes the same ranking from the same map on disk and continues from
# there. A map rebuilt in between may no longer hold that section, or may
# hold fewer rows in it, and then the handle is stale and says so.
HANDLE_PREFIX = "more:"
_SLUG_BAD = re.compile(r"[^a-z0-9_]+")

# Whether an answer is logged. Read here, once, rather than inside
# `log_answer()`, where a caller had no way to see that the function read the
# environment at all. Set it to "0" to stop the log.
LOG_ANSWERS = os.environ.get("WAWE_ASK_LOG") != "0"

_ROW_PATH = re.compile(r"^- `([^`]*/)([^`/]+)`(.*)$")
_DEF_ROW = re.compile(r"^- `([^`]+)`")  # a "## Defined here" row: the name in backticks


# Synonyms and stemming: the map says "signin()", the question says "login",
# and neither side is wrong. Groups are the words a reader means the same
# thing by; the stem catches the plural or the "-ing" the question happened
# to type. Both feed `_expand`, which is what `ask()` actually searches with.
SYNONYMS: dict = {
    "login": ["login", "signin", "sign_in", "sign-in", "auth", "authenticate", "authentication"],
    "logout": ["logout", "signout", "sign_out"],
    "invoice": ["invoice", "bill", "billing"],
    "payment": ["payment", "pay", "charge", "checkout"],
    "user": ["user", "account", "customer", "member"],
    "config": ["config", "configuration", "settings", "setup"],
    "error": ["error", "exception", "failure", "fault"],
    "endpoint": ["endpoint", "route", "handler", "api"],
    "test": ["test", "spec", "scenario", "case"],
    "db": ["db", "database", "table", "model", "schema"],
    "delete": ["delete", "remove", "destroy", "drop"],
    "create": ["create", "add", "insert", "new"],
    "update": ["update", "edit", "modify", "patch", "change"],
    "fetch": ["fetch", "get", "load", "read", "retrieve"],
    "queue": ["queue", "topic", "subject", "message", "event"],
    "deploy": ["deploy", "release", "ship", "rollout"],
    "cache": ["cache", "memo", "memoize"],
    "cron": ["cron", "schedule", "job", "task"],
    "permission": ["permission", "role", "scope", "guard", "acl"],
    "secret": ["secret", "credential", "token", "key", "password"],
}

_user_synonyms: dict = {}


MIN_FIELD_TAIL = 3
MIN_RUN_LENGTH = 2
MIN_STEMMED_LENGTH = 5
MIN_STEM_LENGTH = 3


def set_synonyms(mapping: dict) -> None:
    """Replace the extra groups read from `.wawe.toml`'s `[synonyms]` table.

    Called once by `mapper.main()` before `ask()` runs, with whatever that
    file names; an empty mapping goes back to only the built-in groups above.
    A module setter rather than a parameter on `ask()`, because `--ask` and
    the MCP tool both call `ask()` the same way, and neither should have to
    thread a project's config through every call to reach this one.
    """
    _user_synonyms.clear()
    _user_synonyms.update(mapping or {})


def _groups() -> list:
    """Every synonym group: the built-in ones above, plus `.wawe.toml`'s
    `[synonyms]` merged in, one project's word added to the group its key
    already belongs to, or as a new group of its own when no group has it."""
    groups = [list(group) for group in SYNONYMS.values()]
    for raw_key, raw_extra in _user_synonyms.items():
        lookup_key = str(raw_key).lower()
        extra = [str(error).lower() for error in raw_extra]
        for group in groups:
            if lookup_key in group:
                group.extend(element for element in extra if element not in group)
                break
        else:
            groups.append([lookup_key, *extra])
    return groups


def _stem(word: str) -> str:
    """A search stem, not a linguistic one: lowercase, one suffix off, never
    down to fewer than 3 letters, and left alone under 5.

    Plurals in "-ies" become "-y" ("categories" becomes "category"). "-es" is
    stripped only after a sibilant ("boxes" becomes "box"), because English
    spells a plain "-s" plural the same way when the word already ends in a
    silent "e" ("invoices" becomes "invoice", not "invoic"). Then "-ing",
    "-ed", a bare "-s", in that order, first one that fits.
    """
    word_text = word.lower()
    if len(word_text) < MIN_STEMMED_LENGTH:
        return word_text
    if word_text.endswith("ies") and len(word_text) - 2 >= MIN_STEM_LENGTH:
        return word_text[:-3] + "y"
    if (word_text.endswith("es") and len(word_text) - 2 >= MIN_STEM_LENGTH
            and (word_text[-3] in "sxz" or word_text[-4:-2] in ("ch", "sh"))):
        return word_text[:-2]
    for suf in ("ing", "ed", "s"):
        if word_text.endswith(suf) and len(word_text) - len(suf) >= MIN_STEM_LENGTH:
            return word_text[:-len(suf)]
    return word_text


def _expand(terms: list) -> list:
    """`terms`, in order, plus each term's stem and every member of a group
    that contains the term or its stem, each word added once.

    The literal terms stay first and unchanged, so a caller can still tell
    what was asked from what this turned up besides it, by set difference.
    """
    groups = _groups()
    collected = list(terms)
    visited = set(collected)

    def add(word):
        if word not in visited:
            collected.append(word)
            visited.add(word)

    for token_text in terms:
        stem = _stem(token_text)
        if stem != token_text:
            add(stem)
        for group in groups:
            if token_text in group or stem in group:
                for member in group:
                    add(member)
    return collected


def _slug(content: str) -> str:
    """`text` as a handle field: lower case, `[a-z0-9_]` kept, every other run
    of characters one `-`.

    Lossy on purpose, and the loss is the price of a handle a reader can read:
    `## Step phrases that overlap` is `step-phrases-that-overlap`, and asking
    for it again finds the section by that same slug rather than by an opaque
    id. `:` cannot survive this, which is what lets the payload use it as its
    field separator.
    """
    return _SLUG_BAD.sub("-", (content or "").lower()).strip("-") or "-"


SLUG_HEAD_MAX = 24  # how long a section slug may be before its hash suffix. A
# handle is a tail line's whole cost, and a tail line is paid for out of the
# section's own rows: `## Biggest feature files (scenario line numbers are in
# the full map)` slugs to 63 characters, and left whole it cost four sections
# of the 12,000-character answer for this suite. Cut on whole pieces, never
# mid-word, so the short slug is still a name a reader can read, and `more()`
# matches it by recomputing the same cut from the same heading.


def _cut_slug(slug: str, cap: int) -> str:
    """`slug` at `cap` characters, dropping whole `-` pieces from the end.

    Never a half word: the piece that would straddle the cap goes, unless it
    is the first one, which is truncated because something has to be left.
    """
    if len(slug) <= cap:
        return slug
    pieces = slug.split("-")
    collected = pieces[0][:cap]
    for piece in pieces[1:]:
        if len(collected) + 1 + len(piece) > cap:
            break
        collected += "-" + piece
    return collected


def _head_slug(heading: str) -> str:
    """A section heading as a handle field: its slug, cut, then four hex
    digits of the whole heading.

    The cut alone is not an identifier. `## What you can already write with
    (85)` and `## What you can already write with (40)` both cut to
    `what-you-can-already`, and `more()` resolves a slug by taking the first
    ranked section that matches, so one of them was unreachable. The suffix is
    of the heading before the cut, so two headings that differ anywhere differ
    here; blake2s rather than `hash()` because it has to be the same number in
    the next process.
    """
    content = heading.lstrip("#").strip()
    digest = hashlib.blake2s(content.encode("utf-8"), digest_size=2).hexdigest()
    return f"{_cut_slug(_slug(content), SLUG_HEAD_MAX)}-{digest}"


# Everything a handle field may carry as itself. Everything else is
# percent-encoded, so the field holds no space, no parenthesis and no `:`, and
# the parser regex a reader is given still finds the whole handle.
_FIELD_SAFE = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")


def _encode(content: str) -> str:
    """The question, exactly, as one handle field.

    Percent-encoded UTF-8, like a URL: `pre-commit` is `pre%2Dcommit` and
    `支払い処理` is its bytes. Lossless on purpose, and the reason is not
    tidiness. A slug of the words dropped their punctuation, so the handle on
    `ask("pre-commit")`'s tail re-asked the map about `pre` and `commit`, two
    different words with two different rankings, and handed back rows that
    were not the rows that answer left out. A word in a script this cannot
    spell in ASCII slugged to nothing at all.
    """
    collected = []
    for byte in (content or "").encode("utf-8"):
        char = chr(byte)
        collected.append(char if char in _FIELD_SAFE else f"%{byte:02X}")
    return "".join(collected) or "%20"


def _decode(field: str) -> str:
    """A handle field back into the question that made it.

    Raises `ValueError` on a field this did not write: a truncated escape, or
    bytes that are not UTF-8. `more()` turns that into a stale handle rather
    than asking the map a question nobody typed.
    """
    raw_text, index = bytearray(), 0
    while index < len(field):
        if field[index] == "%":
            if len(field) - index < MIN_FIELD_TAIL:
                raise ValueError(f"{field!r} ends in a half escape")
            raw_text.append(int(field[index + 1:index + 3], 16))
            index += 3
        else:
            raw_text.append(ord(field[index]))
            index += 1
    return raw_text.decode("utf-8")


def fit_indices(lines: list, budget: int, cost=len, sep: int = 1) -> list:
    """The indices of the whole lines that fit, in order, while
    `used + cost(line) + sep <= budget`.

    Best-fit, not a prefix: a line that does not fit is skipped, and a later,
    shorter line may still fit. Split out of `fit_lines` because a handle has
    to say where in the list this answer stopped, and the lines alone cannot
    say that when two of them read the same.
    """
    kept, used = [], 0
    for index, text_line in enumerate(lines):
        candidate = cost(text_line)
        if used + candidate + sep > budget:
            continue
        kept.append(index)
        used += candidate + sep
    return kept


def fit_lines(lines: list, budget: int, cost=len, sep: int = 1) -> tuple:
    """Whole lines, in order, while `used + cost(line) + sep <= budget`.

    Best-fit, not a prefix: a line that does not fit is skipped and counted,
    and a later, shorter line may still fit. Returns the kept lines and how
    many were dropped.
    """
    kept = fit_indices(lines, budget, cost, sep)
    return [lines[index] for index in kept], len(lines) - len(kept)


def _first_gap(total: int, kept: list) -> int:
    """The first index in `range(total)` that `kept` does not hold; `total`
    when it holds every one.

    This is what a handle's offset is: the first item the answer did not
    print. Where the fit skipped one long item and kept a shorter one after
    it, `more()` starting here repeats that shorter item rather than lose the
    one in between, because a repeated row is a smaller fault than a row no
    handle can ever reach.
    """
    have = set(kept)
    for index in range(total):
        if index not in have:
            return index
    return total


def _group_dirs(map_rows: list) -> list:
    """Consecutive rows under one directory, printed under it once.

    `features/checkout/payment.feature`, `features/checkout/refund.feature`
    is the directory twice; an answer that lists forty rows of one package
    spends a third of its room on the same prefix. Rendering only — the map on
    disk keeps full paths, and so does everything that parses it.
    """
    collected, index = [], 0
    while index < len(map_rows):
        match = _ROW_PATH.match(map_rows[index])
        if not match:
            collected.append(map_rows[index])
            index += 1
            continue
        dir_name = match.group(1)
        run = [match]
        inner_index = index + 1
        while inner_index < len(map_rows):
            number = _ROW_PATH.match(map_rows[inner_index])
            if not number or number.group(1) != dir_name:
                break
            run.append(number)
            inner_index += 1
        if len(run) < MIN_RUN_LENGTH:
            collected.append(map_rows[index])
            index += 1
            continue
        collected.append(f"- `{dir_name}`")
        collected += [f"  - `{outcome.group(2)}`{outcome.group(3)}" for outcome in run]
        index = inner_index
    return collected


# A rendered row's path tokens. Rows are written several ways: a backticked
# relative path with a note after it, a definition row whose name comes first
# and whose absolute path and line come last, a call graph key of
# `file.py:func`, a prose line naming a file. All of them agree on what a path
# may hold, so the row is split on everything a path may not and the pieces
# that look like a path are tried.
_ROW_SPLIT = re.compile(r"[^A-Za-z0-9_@.+/:~-]+")
_LINE_SUFFIX = re.compile(r":\d+(?:-(?:\d+|\?))?$")


def _row_paths(map_row: str) -> list:
    """Every path-shaped token in one rendered row, without what follows it.

    A row names a file three ways: on its own, as a backticked relative path;
    with the line it is on, which is the shape a definition row ends in; and
    with the function inside it, `a.py:charge`, which is how both call graphs
    write a key. The part before the colon is the file in all three, so it is
    what comes back.
    """
    collected = []
    for piece in _ROW_SPLIT.split(map_row):
        token = _LINE_SUFFIX.sub("", piece).rstrip(".,;:")
        for form in (token, token.split(":", 1)[0]):
            if form and form not in collected and ("/" in form or "." in form):
                collected.append(form)
    return collected


def _scope(map_path: str, files) -> dict | None:
    """What `--files` needs to decide whether a row is about one of them.

    The repository root, because a definition row carries the absolute path a
    name was declared at and every other row carries a relative one; and every
    indexed file by basename, because the call graph's rows name a file the
    way a stack trace does. `refund.py:refund` is `billing/refund.py:refund`
    to a reader who asked for `billing/`, and the map already knows which file
    of that name it walked.

    `None` when no files were named, which is the case that reads no second
    file and takes exactly the path this took before `--files` existed.
    """
    if not files:
        return None
    path = os.path.join(os.path.dirname(map_path) or ".", "framework_map.json")
    root, homes = "", {}
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle) or {}
        root = payload.get("repo") or ""
        for full in source.paths(payload):
            rel = _rank_graph.relative(full, root)
            homes.setdefault(rel.rsplit("/", 1)[-1], []).append(rel)
    except (OSError, ValueError):
        pass
    # The same list as one handle field, percent-encoded like the question
    # beside it. A tail printed under a scoped answer carries it, and `more()`
    # rebuilds this dict from it, so the continuation reorders the section the
    # way the answer that printed the handle did. Without it the offset counts
    # into one order and the slice comes out of another, and a row `--files`
    # pushed past the cut is unreachable through the handle that promised it.
    return {"root": root, "homes": homes, "files": list(files),
            "field": _encode(",".join(files))}


def _scope_field(scope) -> str:
    """One scope's handle field, or `""` when there is no scope.

    Empty for an unscoped answer, and every handle builder appends the field
    only when it is non-empty, so an answer asked without `--files` prints the
    handles it printed before this existed. The golden suite is the proof:
    156 expected files, none of them moved.
    """
    return (scope or {}).get("field") or ""


def _scope_from_field(map_path: str, field: str) -> dict | None:
    """The scope a handle's own field names, rebuilt from the map on disk.

    Nothing is stored between the two calls. The file list is in the handle,
    the map is on disk, and `_scope` resolves the one against the other the
    same way it did for the answer that printed it.
    """
    files = [piece for piece in _decode(field).split(",") if piece]
    return _scope(map_path, files)


def _in_scope(map_row: str, scope: dict) -> bool:
    """Whether one rendered row is about a file the reader named."""
    root, homes, wanted = scope["root"], scope["homes"], scope["files"]
    for token in _row_paths(map_row):
        if _rank_graph.matches(token, root, wanted):
            return True
        if "/" in token:
            continue
        # A bare basename, which is what the call graph and several other
        # sections print. Every file of that name the walk indexed counts:
        # naming one of them would make the answer depend on walk order, and
        # a repository with two `refund.py` has two answers to this question.
        for candidate in homes.get(token, ()):
            if _rank_graph.matches(candidate, root, wanted):
                return True
    return False


def _files_first(map_rows: list, scope: dict | None) -> list:
    """`rows` with the ones naming a file the reader asked for in front.

    A stable partition, not a sort: inside each half the order is the order
    the section already had, so `--files` moves rows and changes nothing else
    about them. The tail under the section still counts what did not fit and
    still hands back the same handle, because the handle names the section and
    the words rather than this ordering, and `more()` continues the list the
    section itself holds.
    """
    if not scope:
        return map_rows
    first, remainder = [], []
    for map_row in map_rows:
        (first if _in_scope(map_row, scope) else remainder).append(map_row)
    return first + remainder


def _defined_here(exact: list, room: int, words: str = "",
                  base: int = 0, sfield: str = "") -> tuple:
    """The definitions block, whole lines up to `room`, with a count of what
    did not fit and, when `words` is given, the handle that fetches it.

    Returns `(block, reached)`: the text, and how far into `exact` this got,
    counted from `base`. `more()` needs the second one to know whether it made
    any progress at all, and refuses to print a handle that would send a
    caller back to the same place.

    The section loop bounds itself against `limit`; this block runs first, so
    30 short definitions used to come back 1186 characters at every limit
    from 50 to 1000 — a ceiling that only held after the block that runs
    first.
    """
    heading = "## Defined here\n"
    slug = _encode(words) if words else ""

    def tail_for(dropped: int, received: int, *, handles: bool) -> str:
        if not dropped:
            return ""
        scoped = f":{sfield}" if sfield else ""
        suffix = f" (more:defs:{slug}:{received}{scoped})" if handles and slug else ""
        return f"… {dropped} more definitions{suffix}"

    block, reached, body_lines, tail = _fit_chunk(
        heading, exact, room, RESERVE_DEFINED, tail_for, base=base)
    # A head with nothing under it is not a block. The two callers of
    # `_fit_chunk` that print sections keep theirs, because a section head is
    # itself an answer; this block's head says only that definitions exist,
    # and printing it alone would spend the room on saying nothing.
    if body_lines <= 1 and not tail:
        return "", reached
    return block, reached


# Ranking, with the two things counting words leaves out.
#
# The old score was `sum(hay.count(t) for t in terms)`, and on a map of a
# product called InventoryForecasting the word "forecast" is in nearly every
# section: it separates nothing and counted as much as the rare word that
# separates everything. A long section also won for being long, since more
# text holds more of any word. Measured on this repository's own map, three
# real questions:
#
#   "persistence across reload"  the right module was 2nd, now 1st
#   "cross tab sync"                                  5th, now 1st
#   "export forecast to csv"           not in the top five at all, now 1st
#
# First place is what matters, because every answer here is cut to a budget
# and the cut takes the tail. On the third question a branch asking about
# export was handed the 132 KB general module and never shown the export
# module, which exists, is indexed, and did not fit.
#
# BM25: a rare term outweighs a common one (idf), the tenth occurrence adds
# almost nothing (k1), and a long section is discounted for its length (b).
# The constants are the standard ones and are not tuned to anything here.
_BM25_K1 = 1.5
_BM25_B = 0.75


def _rank(blocks, terms, half=None):
    """Sections that mention these words, best first.

    `half`, when given, is the terms `_expand` added that were not asked for
    literally: a synonym or a stem earns a section a place, but at half the
    weight of a word the reader actually typed, so a section that only
    matches through an expansion never outranks one that matches the words
    themselves.
    """
    half = half or ()
    docs = []
    for heading, body_text in blocks:
        words = re.findall(r"[a-z][a-z_]{1,}",
                           (heading + "\n" + "\n".join(body_text)).lower())
        docs.append((heading, body_text, collections.Counter(words), len(words)))
    number = len(docs)
    if not number:
        return []
    visited = collections.Counter()
    for _, _, term_freq, _ in docs:
        visited.update(term_freq.keys())
    avgdl = sum(doc_length for _, _, _, doc_length in docs) / number or 1.0
    collected = []
    for heading, body_text, term_freq, doc_length in docs:
        score = 0.0
        for token_text in terms:
            file_path = term_freq.get(token_text, 0)
            if not file_path:
                # Still counted when it is only a substring — "forecast"
                # inside "forecasting" is a hit a reader means, and tokenising
                # alone would lose it. Given the weight of one occurrence, no
                # more.
                if token_text in heading.lower() or any(token_text in line_number.lower() for line_number in body_text):
                    file_path = 1
                else:
                    continue
            idf = math.log(1 + (number - visited[token_text] + 0.5) / (visited[token_text] + 0.5))
            weight = 0.5 if token_text in half else 1.0
            score += weight * idf * (file_path * (_BM25_K1 + 1)) / (
                file_path + _BM25_K1 * (1 - _BM25_B + _BM25_B * doc_length / avgdl))
        if score <= 0:
            continue
        # A heading that matches still says the section is about this rather
        # than that the word passed through it. Kept, as a multiplier now
        # rather than a flat five, so it cannot outweigh the ranking itself.
        if any(token_text in heading.lower() for token_text in terms):
            score *= 1.6
        collected.append((score, heading, body_text))
    # Rounded for the sort only, not for the score itself: two sections whose
    # difference is noise rather than signal (found live on "invoice
    # checkout" - a summary line naming this run's own build path tokenises
    # to a different word count call to call, nudging every score's length
    # normalisation by a few parts in ten thousand) would otherwise change
    # places from one run to the next on the same tree. Sort is stable, so a
    # real tie falls back to `docs`' own order, itself fixed by the map text.
    collected.sort(key=lambda element: -round(element[0], 2))
    return collected


def _blocks(content: str) -> list:
    """The map's `#`/`##` sections as `(head, body_lines)` pairs."""
    blocks, heading, body_text = [], "", []
    for text_line in content.splitlines():
        if text_line.startswith("#") and text_line.lstrip("#").startswith(" "):
            if heading or body_text:
                blocks.append((heading, body_text))
            heading, body_text = text_line, []
        else:
            body_text.append(text_line)
    blocks.append((heading, body_text))
    return blocks

BRIEF_NAME = "framework_map_brief.md"


def map_text(map_path: str) -> str:
    """The map as one text: `framework_map.md` plus every section of the brief
    beside it whose heading the map does not already have.

    For a behave suite the map carries the step and feature sections and the
    brief summarises them. For a plain code repository the map is a 1 KB
    skeleton of three empty suite sections while the brief holds the seventy
    that matter - entry points, routes, data model, public surface - and an
    `ask` that read only the map answered nothing about the code. Reading both
    costs nothing: the brief is a few dozen KB on disk, read once per question.
    """
    with open(map_path, encoding="utf-8") as handle:
        content = handle.read()
    brief = os.path.join(os.path.dirname(map_path) or ".", BRIEF_NAME)
    try:
        with open(brief, encoding="utf-8") as handle:
            extra = handle.read()
    except OSError:
        return content
    have = {heading_text.strip() for heading_text, _ in _blocks(content) if heading_text.startswith("## ")}
    keep = []
    for heading, body_text in _blocks(extra):
        if heading.startswith("## ") and heading.strip() not in have:
            keep.append("\n".join([heading, *body_text]))
    return content if not keep else content.rstrip("\n") + "\n\n" + "\n\n".join(keep) + "\n"


def map_heads(map_path: str) -> list:
    """The `## ` headings of the map and its brief, in order, without repeats."""
    return [heading.strip() for heading, _ in _blocks(map_text(map_path)) if heading.startswith("## ")]



def _split_rows(body_text: list, terms: list) -> tuple:
    """This section's rows that mention a term, and how many did not. A bare
    bold subhead — structure, not a row — is neither shown nor counted."""
    matching, other = _rows_by_match(body_text, terms)
    return matching, len(other)


def is_row(text_line: str) -> bool:
    """Whether one line under a heading is a row a reader asked for.

    A blank line is spacing and a bold line is a subhead, so neither counts.
    Public and used from two places: this module says "N rows do not mention
    these words" and `render.cost` says how many rows a section costs, and
    the two have to mean the same thing by a row or the second is describing
    a file nobody reads.
    """
    return bool(text_line.strip()) and not text_line.startswith("**")


def _rows_by_match(body_text: list, terms: list) -> tuple:
    """The same split as `_split_rows`, with the rows that did not match kept
    rather than counted: `more:unmatched:` has to print them."""
    matching, other = [], []
    for text_line in body_text:
        if not is_row(text_line):
            continue
        if any(token_text in text_line.lower() for token_text in terms):
            matching.append(text_line)
        else:
            other.append(text_line)
    return matching, other


def _definitions_block(map_path: str, terms: list, room: int,
                       extra: list | None = None, words: str = "",
                       *, scope: dict | None = None) -> str:
    """`## Defined here`, bounded to `room`; empty when nothing was defined
    under these terms.

    `terms` keeps `definitions_for`'s AND semantics: a name counts when it
    holds every literal word, or is exactly one of them. `extra`, when
    given, is synonym and stem words from `_expand`; any one of them is
    enough on its own, and a name that only matches through `extra` is
    listed after every name that matches `terms`.
    """
    exact = definitions_for(map_path, terms, extra)
    if not exact:
        return ""
    return _defined_here(_files_first(exact, scope), room, words, 0,
                         _scope_field(scope))[0]


def _tail_line(dropped: int, unmatched: int, sec: str, words: str,
               offset: int, *, kind: str = "rows", sfield: str = "") -> str:
    """The one line under a section that says what was left out, with the
    handle that fetches it when `sec` and `words` are given.

    Two clauses, joined by `; `, exactly as before handles: what did not fit
    ("… 37 more matching rows") and what never matched ("210 rows in this
    section do not mention these words"). They are two different lists and
    either can be asked for, but only one handle goes on a line: two of them
    cost about 110 characters, which is a section's worth of rows at the
    budgets these answers are actually cut to. The rows are the ones the
    question was about, so on a line that has both they get the handle, and
    the other list is reachable by hand from the same two slugs with the kind
    changed and the offset at zero.

    `sfield` is the scope `--files` was given, already encoded, appended as a
    fifth field. Empty without `--files`, and then the handle is character for
    character the one this printed before scopes existed.
    """
    tail = f":{sfield}" if sfield else ""
    pieces = []
    if dropped:
        noun = ("more matching rows" if kind == "rows"
                else "more rows that do not mention these words")
        heading = f" (more:{kind}:{sec}:{words}:{offset}{tail})" if sec and words else ""
        pieces.append(f"… {dropped} {noun}{heading}")
    if unmatched:
        heading = (f" (more:unmatched:{sec}:{words}:0{tail})"
             if sec and words and not dropped else "")
        pieces.append(f"{unmatched} rows in this section do not mention "
                     f"these words{heading}")
    if not pieces:
        return ""
    return "; ".join(pieces) if dropped else "… " + pieces[0]


def _rows_chunk(heading: str, map_rows: list, unmatched: int, room: int,
                sec: str = "", *, words: str = "", base: int = 0,
                kind: str = "rows", sfield: str = "") -> tuple:
    """`head` plus as many of `rows` as fit in `room`, grouped by directory,
    with the tail that says what was left and how to ask for it.

    Returns `(chunk, attempted, reached, handed)`: the two `_section_answer`
    has always handed back, how far into `rows` this got counted from `base`,
    and whether every row it did not print is reachable from the handle it
    did print. Shared with `more()`, which continues one of these lists from
    an offset and has to cut it under exactly the same rules, or the answer a
    handle gives would not be the answer the handle promised.

    `handed` is false when the room left was enough for the tail's prose but
    not for its handle: the rows are then unreachable from this tail, the
    `sections` handle above is pointed back at this section instead, and the
    walk in `more()` stops rather than step past it.

    A handle carries the question, so a long question makes a long handle, and
    below about two and a half times its length there is no budget in which a
    section can print both rows and a handle for the rest of them. Measured on
    the suite fixture with a 200-character question: 304 characters of handle
    needs 800 characters of budget before nothing is out of reach, and 584
    needs 1,500. Under that, the answer is honest rather than complete: the
    tail keeps its counts, the note above carries the `sections` handle, and
    the same question at a wider budget reaches the rest.

    `reached` counts rows, not printed lines. `_group_dirs` runs after the
    fit and prints a directory head (``- `steps/` ``) that is not a row, so a
    handle counting output lines would skip one row per link of a chain.
    """
    def tail_for(dropped: int, received: int, *, handles: bool) -> str:
        # `sfield` rides in the closure, not through `_fit_chunk`: the fitter
        # is shared with `context`, which has no scope, and a tail builder is
        # exactly where the two callers are allowed to differ.
        return _tail_line(dropped, unmatched, sec if handles else "",
                          words if handles else "", received, kind=kind,
                          sfield=sfield if handles else "")

    chunk, reached, lines, tail = _fit_chunk(heading, map_rows, room, RESERVE_TAIL,
                                             tail_for, render=_group_dirs, base=base)
    if not lines:
        # This section's head alone would overrun; skip it, not every section
        # after it.
        return "", False, base, True
    handed = reached >= base + len(map_rows) or f"more:{kind}:" in tail
    if lines == 1 and not tail:
        return "", True, reached, handed
    return chunk, True, reached, handed


def _fit_chunk(heading: str, map_rows: list, room: int, reserve: int, tail_for,
               *, render=None, base: int = 0) -> tuple:
    """`head` plus as many of `rows` as fit in `room`, and the tail that says
    what was left out.

    Returns `(chunk, reached, body_lines, tail)`: the text, how far into
    `rows` this got counted from `base`, how many lines of it are head and
    rows rather than tail, and the tail itself. `body_lines` is zero, and
    `chunk` empty, when the head alone would overrun.

    `room` is a ceiling, not a target. The tail line is paid for up front out
    of `reserve`, the head is included only if it fits, and no row is forced
    in: a first row longer than the room is a dropped row, not an exception.
    Measured at review: a 3 KB head with limit=50 came back 68 times over
    budget when the head and first row were forced.

    `tail_for(dropped, reached, handles)` builds the tail, and is where the
    two callers differ: `_rows_chunk` writes a section's two counts and a
    `more:rows:` handle, `_context_chunk` a line count and a `more:ctx:` one.
    `render`, when given, is applied to the rows that fit before they are
    printed, which is how `_rows_chunk` groups them by directory after the
    cut rather than before it.

    Both callers used to hold their own copy of the loop below, which is the
    give-back trade and nothing else: it is the one part of a cut that is not
    obvious, and a fix to it landing in one copy and not the other is the
    defect that shape invites.
    """
    budget = room - reserve
    if budget <= len(heading):
        return "", base, 0, ""

    def build(give: int, *, handles: bool) -> tuple:
        idx = fit_indices(map_rows, budget - len(heading) - give)
        received = base + _first_gap(len(map_rows), idx)
        kept = [map_rows[index] for index in idx]
        body_text = [heading] + (render(kept) if render else kept)
        text_line = tail_for(len(map_rows) - len(idx), received, handles=handles)
        return "\n".join(body_text + ([text_line] if text_line else [])), received, len(body_text), text_line

    give, most = 0, budget - len(heading)
    chunk, reached, lines, tail = build(0, handles=True)
    for _ in range(4):
        if len(chunk) <= room:
            return chunk, reached, lines, tail
        if give >= most:
            break  # every row is already given up and it still does not fit
        # Give the tail exactly what its handles cost, not the overflow: the
        # overflow is smaller than one row, so paying it back a few characters
        # at a time frees no row at all and the four goes run out with the
        # handles still unaffordable. Measured on `## How a feature file is
        # written here` at 262 characters, where the chain lost the section.
        plain = build(give, handles=False)[3]
        give = min(most, max(give + len(chunk) - room,
                             len(tail) - len(plain)))
        chunk, reached, lines, tail = build(give, handles=True)
    if len(chunk) > room:
        # The handles still overrun the ceiling. Print the tail without them:
        # that is what this line said before handles existed, and the reserve
        # is the room already set aside for it.
        chunk, reached, lines, tail = build(0, handles=False)
    return chunk, reached, lines, tail


def _section_answer(heading: str, body_text: list, terms: list, room: int,
                    words: str = "", *, scope: dict | None = None) -> tuple:
    """One section's answer: matching rows, grouped by directory, with a tail
    saying what didn't fit or didn't match.

    Returns `(chunk, attempted, handed)`. `chunk` is empty when the section
    has nothing to show. `attempted` is true whenever the section's head alone
    fit in `room` — independent of whether a chunk came out of it — and feeds
    `seen`, for the "more sections match" note. `handed` says whether the rows
    it left out can be asked for; when they cannot, the "more sections match"
    handle is pointed back at this section instead of past it.

    `words` is the question as it was asked, unexpanded: the handle carries
    it so `more()` can expand it the same way and rank the same sections.
    Without it the tail is the plain one this printed before handles.

    `files`, when given, are the paths the reader said they are working in,
    and the rows naming one of them are printed first. Which rows the section
    shows at a budget can change with it; which rows the section has does not,
    and neither does the tail's arithmetic.
    """
    matching, unmatched = _split_rows(body_text, terms)
    matching = _files_first(matching, scope)
    chunk, attempted, _reached, handed = _rows_chunk(
        heading, matching, unmatched, room,
        _head_slug(heading) if words else "", words=_encode(words) if words else "",
        kind="rows", sfield=_scope_field(scope))
    return chunk, attempted, handed


def callers(map_json_path: str, symbol_name: str) -> list:
    """Every `<file>:<func>` whose call graph entry mentions `name`.

    Reads the two call graphs already written to the map: `call_graph_files`
    (cross-file, values shaped `"<callee> (<basename>)"`, or
    `"<callee> (<a>|<b>)?"` where several files declare the callee and the map
    names all of them) and `call_graph` (behave step functions, values bare
    names). Matching is case-sensitive and exact, because these are
    identifiers as written, not prose, and it is on the name alone: the file
    half of an edge, and the `?` that says the map is choosing between the
    files it lists, are not part of the identifier. A trailing `(` on `name`
    is stripped first, so `callers(m, "charge(")` reads the same as
    `callers(m, "charge")`.
    """
    map_doc = _call_graphs(map_json_path)
    return sorted(_calling_keys(map_doc, _bare(symbol_name)))


def _bare(symbol_name: str) -> str:
    """A name as the call graphs spell it: `charge(` and `charge` are one."""
    symbol_name = (symbol_name or "").strip()
    return symbol_name.removesuffix("(")


def _call_graphs(map_json_path: str) -> dict:
    """The map's JSON, or an empty dict when there is none to read.

    Three functions here walk the same two graphs, and each of them used to
    open and parse the file for itself.
    """
    try:
        with open(map_json_path, encoding="utf-8") as handle:
            return json.load(handle) or {}
    except (OSError, ValueError):
        return {}


def _calling_keys(map_doc: dict, target: str) -> set:
    """Every `<file>:<func>` key whose call graph entry names `target`.

    Both graphs, matched the way each stores its callees: `call_graph_files`
    holds `"<callee> (<file>)"`, and `"<callee> (<a>|<b>)?"` where two or more
    files declare the callee, in which case the edge names every one of them
    and carries the mark; `call_graph` (behave steps) holds bare names. The
    split at `" ("` takes the name off the front of all three spellings, so a
    marked edge matches exactly as an unmarked one does, however many files it
    lists. Case-sensitive and exact, because these are identifiers as written,
    not prose.
    """
    collected = set()
    for lookup_key, calls in (map_doc.get("call_graph_files") or {}).items():
        for candidate in calls:
            if candidate.split(" (", 1)[0] == target:
                collected.add(lookup_key)
                break
    for lookup_key, calls in (map_doc.get("call_graph") or {}).items():
        if target in calls:
            collected.add(lookup_key)
    return collected


def _keys_named(map_doc: dict, target: str) -> list:
    """The graph keys that define `target`: `<file>:<func>` with that func.

    A caller graph is walked by name, because a callee is recorded by name.
    Several files may define one name, and then a hop through it reaches the
    callers of all of them; these keys are what `impact` names when it says
    so.
    """
    collected = set()
    for graph in ("call_graph_files", "call_graph"):
        for lookup_key in (map_doc.get(graph) or {}):
            if lookup_key.rsplit(":", 1)[-1] == target:
                collected.add(lookup_key)
    return sorted(collected)


def callees(map_json_path: str, symbol_name: str) -> list:
    """What the functions named `name` call: the other direction of `callers`.

    Reads the same two graphs. `call_graph_files` already carries the file a
    callee is declared in (`"charge (a.ts)"`, or `"charge (a.ts|c.ts)?"`,
    every file that declares it, where more than one does) and that is
    returned whole, mark included: the caller asked what this function calls,
    and how sure the map is about the answer is part of the answer;
    `call_graph` (behave steps) records bare names and those come back bare,
    because the map has no file to attach to them. Cross-file only, like the
    graphs themselves: a call to a function defined in the same file is not
    in them.
    """
    map_doc = _call_graphs(map_json_path)
    target = _bare(symbol_name)
    collected = set()
    for graph in ("call_graph_files", "call_graph"):
        for lookup_key, calls in (map_doc.get(graph) or {}).items():
            if lookup_key.rsplit(":", 1)[-1] == target:
                collected.update(calls)
    # A behave step function is in both graphs, so one callee could come back
    # twice: `click_1` from the step graph and `click_1 (checkout.py)` from
    # the cross-file one. The bare spelling is the same fact with the file
    # missing, so it goes when the qualified one is there.
    qualified = {candidate.split(" (", 1)[0] for candidate in collected if " (" in candidate}
    return sorted(char_item for char_item in collected if " (" in char_item or char_item not in qualified)


def callees_line(map_json_path: str, symbol_name: str) -> str:
    """`callees` as one line, so the CLI and the MCP tool answer the same."""
    hits = callees(map_json_path, symbol_name)
    if not hits:
        return f"{symbol_name} calls nothing in the map"
    return f"{symbol_name}: " + ", ".join(hits)


IMPACT_CAP = 200  # entries one `impact` answer prints, counting the keys a
# `note:` line names. Past it the answer says how many are left and where,
# and stops. There is no handle to fetch the rest with, on purpose: this tool
# already takes a `depth`, and a blast radius that overflows at depth 5 is
# not read by paging through it, it is read by asking again at depth 2.
# Narrowing is the reader's move.
IMPACT_MAX_DEPTH = 6
NOTE_KEYS = 5  # keys a `note:` line names before it says how many more there
# are. Unbounded, a name three hundred files define wrote a four-kilobyte
# footnote under a two-hundred-entry answer: the cap the reply advertises,
# defeated by its own aside.

# What the map itself keeps of each graph, set in `_mapper/build.py` (the
# `[:60]` on `func_calls` and the `[:120]` on `call_graph`). Named here
# because the caveat tells the reader that a radius from a large repository
# is a floor rather than the whole of it, and a number nobody can see is not
# telling them anything. `ask` cannot import them: `_mapper.build` imports
# `_mapper.declare`, which imports this module. A CI step asserts the two
# spellings still agree.
MAP_CALL_GRAPH_KEYS = 60
MAP_STEP_GRAPH_KEYS = 120


def _impact_caveat(target: str, depth: int, *, how: bool = False) -> str:
    """The first line of every `impact` reply: how to read the rest of it.

    Unconditional, and not only when the key data happens to show an
    ambiguity. A second definition that calls nothing across files has no key
    in the graph at all, so its callers are unioned into the answer with
    nothing to notice it by; a rule stated every time is the only honest way
    to say that.

    The `?` clause reads the mark the map writes on an edge whose callee two
    or more files declare, and which therefore names all of them. `impact`
    prints keys rather than edges, so nothing below carries the mark; the
    reader meets it in `callees` and in the map itself, and this is where it
    is explained.

    `how` adds the last clause, and only a map that holds `xrefs` gets it: a
    map built before 1.5.0 has no rule to name for any edge, and a line
    promising a `how:` under each hop that never comes is worse than the
    silence 1.4.x kept.
    """
    return (f"Impact of `{target}` to depth {depth}. How to read it: hops are "
            "followed by name, so where several files define one name their "
            "callers are unioned here; only cross-file calls are in the "
            "graph, a call inside the file a name is defined in is not; "
            f"the map keeps at most {MAP_CALL_GRAPH_KEYS} cross-file call "
            f"graph keys and {MAP_STEP_GRAPH_KEYS} step ones, so on a large "
            "repository this radius is a floor; and an edge ending in ? "
            "names every file that declares the callee, because more than one "
            "does."
            + (" Under each hop, a how: line names, in the same order, the "
               "rule that placed each of its edges." if how else ""))


def _resolutions(map_doc: dict) -> dict:
    """`{(graph key, callee name): {resolution}}` from the map's `xrefs`.

    The graph keys `impact` walks are `<basename>:<func>` and an `xrefs`
    subject is the same function under the path the walk read it at, so the
    subject is read down to its basename here. Two files of one basename
    share a key in the graph and share it here.

    Empty where the map holds no `xrefs` at all, which is every map built
    before 1.5.0, and empty where it holds only declarations: either way
    there is no call edge here to name a rule for.
    """
    xrefs = map_doc.get("xrefs")
    if not xrefs:
        return {}
    collected: dict = {}
    for map_row in xrefs:
        if map_row.get("edge") != "calls":
            continue
        rel, _, func = str(map_row.get("subject") or "").rpartition(":")
        lookup_key = f"{os.path.basename(rel)}:{func}"
        collected.setdefault((lookup_key, map_row.get("object")), set()).add(
            map_row.get("resolution"))
    return collected


# What a hop through the behave step graph says about itself. That graph
# records a bare callee name and no file, so there is no candidate list, no
# rule that chose between candidates, and no `xrefs` row: the column says
# which graph the edge came from rather than leaving a blank under it.
STEP_GRAPH_HOW = "step_graph"


def impact(map_json_path: str, symbol_name: str, depth: int = 3) -> str:
    """The blast radius of `name`: who reaches it, grouped by hop distance.

    Hop 1 is exactly what `callers` returns. Hop 2 is who calls those, and
    so on to `depth`.

    A hop is walked by name, not by `<file>:<func>` key, even though a value
    in `call_graph_files` carries a file (`"charge (a.ts)"`). That file is
    where the extractor believed the callee lived, which for an imported
    name is a guess: it is read off the import, and re-exports, aliases and
    two modules exporting one name all defeat it. Matching on it would also
    make `impact NAME` at depth 1 disagree with `callers NAME`, which
    matches on the name alone. One rule, stated in the first line of every
    reply, and the key data's own evidence of a clash added as a `note:`
    when there is any.

    A visited set carries across hops, so a cycle (`d` calls `b`, `b`
    reaches `d`) is walked once and terminates rather than looping. The keys
    that define `name` itself are visited before the walk starts: they are
    the change, not its radius.

    The whole reply names at most `IMPACT_CAP` (200) `<file>:<func>`
    entries, the keys inside `note:` lines included, and says in its tail
    what it left out and where. `depth` is validated by the two callers that
    take it from a user (the command line refuses it, the MCP server replies
    -32602); the check here is the library's own.
    """
    target = _bare(symbol_name)
    if not isinstance(depth, int) or isinstance(depth, bool) \
            or depth < 1 or depth > IMPACT_MAX_DEPTH:
        return f"depth must be a whole number from 1 to {IMPACT_MAX_DEPTH}, not {depth!r}"
    if not target:
        return "impact needs a name to walk back from"
    map_doc = _call_graphs(map_json_path)
    # The rule behind each edge, and the hops it explains. A map with no
    # `xrefs` key says nothing about any edge, and this answer then reads
    # exactly as 1.4.x wrote it.
    how_by_edge = _resolutions(map_doc)
    how_by_hop: list = []
    has_rows = bool(map_doc.get("xrefs"))
    caveat = _impact_caveat(target, depth, how=has_rows)

    hops, notes, gave = [], [], {}
    seen_keys = set(_keys_named(map_doc, target))
    seen_names = {target}
    frontier = [target]
    for _hop in range(depth):
        if not frontier:
            break
        matches, by_name = set(), {}
        for number in frontier:
            keys = _keys_named(map_doc, number)
            if len(keys) > 1 and number not in [first_item[0] for first_item in notes]:
                notes.append((number, keys))
            by_name[number] = _calling_keys(map_doc, number)
            matches |= by_name[number]
        fresh = sorted(matches - seen_keys)
        if not fresh:
            break
        for number, keys in by_name.items():
            # What this name actually put into the answer, so a note is
            # printed only about a name whose callers a reader can see.
            gave.setdefault(number, set()).update(keys & set(fresh))
        seen_keys.update(fresh)
        hops.append(fresh)
        # How each of these keys got here: the resolution of the edge from it
        # to the name it was found under, and both of them where one key
        # reaches two names of this hop.
        this_hop: dict = {}
        for number, keys in by_name.items():
            for lookup_key in keys & set(fresh):
                this_hop.setdefault(lookup_key, set()).update(
                    how_by_edge.get((lookup_key, number)) or {STEP_GRAPH_HOW})
        how_by_hop.append(this_hop)
        frontier = []
        for lookup_key in fresh:
            number = lookup_key.rsplit(":", 1)[-1]
            if number not in seen_names:
                seen_names.add(number)
                frontier.append(number)

    if not hops:
        return caveat + f"\nnothing in the map calls {target}"

    lines, left, room, printed = [caveat], [], IMPACT_CAP, set()
    for index, hop in enumerate(hops, 1):
        shown = hop[:room] if room > 0 else []
        room -= len(shown)
        printed.update(shown)
        if shown:
            lines.append(f"depth {index}: " + ", ".join(shown))
            if has_rows:
                how = how_by_hop[index - 1]
                lines.append("how: " + ", ".join(
                    f"{lookup_key} {'/'.join(sorted(how.get(lookup_key) or {STEP_GRAPH_HOW}))}"
                    for lookup_key in shown))
        if len(shown) < len(hop):
            left.append(f"{len(hop) - len(shown)} more at depth {index}")
    unshown_notes = 0
    for number, keys in notes:
        if not (gave.get(number) or set()) & printed:
            continue  # this name contributed nothing the reader can see
        cost = min(len(keys), NOTE_KEYS)
        if cost > room:
            unshown_notes += 1
            continue
        room -= cost
        named = ", ".join(keys[:NOTE_KEYS])
        if len(keys) > NOTE_KEYS:
            named += f", … and {len(keys) - NOTE_KEYS} more"
        lines.append(f"note: {len(keys)} files define `{number}` ({named}); "
                     "callers of any of them are counted.")
    if unshown_notes:
        left.append(f"{unshown_notes} note{'s' if unshown_notes > 1 else ''} "
                    "not shown")
    if left:
        lines.append("… " + ", ".join(left) + ". Ask again with a smaller depth.")
    return "\n".join(lines)


def _callers_block(map_path: str, words: str, room: int) -> str:
    """"## Called by `name`", one per raw term that has a caller, cut to
    `room`. Terms come from `words` unlowered: `ask()` lowercases everything
    else for ranking prose, but a call graph is built from identifiers as
    written, and `Charge` is not `charge`.
    """
    json_path = os.path.join(os.path.dirname(map_path) or ".",
                              "framework_map.json")
    terms, visited = [], set()
    for word in re.split(r"[\s,]+", words):
        if len(word) > 1 and word not in visited:
            visited.add(word)
            terms.append(word)
    collected = []
    for token_text in terms:
        hits = callers(json_path, token_text)
        if not hits:
            continue
        block = f"## Called by `{token_text}`\n" + "\n".join(f"- {heading}" for heading in hits)
        if len(block) + 2 > room:
            continue
        collected.append(block)
        room -= len(block) + 2
    return "\n\n".join(collected)


def _also_matched(def_block: str, section_chunks: list, terms: list, candidates: list) -> str:
    """The "(also matched: signin, auth)" line, with its trailing blank line,
    or an empty string: causal, not incidental.

    A candidate earns a place only for a row (or a defined name) the literal
    words did not already match on their own - riding along in a row the
    literal words earned does not count. `definitions_for`'s AND semantics
    apply to a name; `_split_rows`'s OR semantics apply to a section row, so
    each is checked the way it was matched.
    """
    if not candidates:
        return ""
    extra, visited = [], set()

    def credit(low):
        for candidate in candidates:
            if candidate not in visited and candidate in low:
                extra.append(candidate)
                visited.add(candidate)

    if def_block:
        for text_line in def_block.splitlines()[1:]:
            if text_line.startswith("…"):
                continue
            match = _DEF_ROW.match(text_line)
            if not match:
                continue
            name_low = match.group(1).lower()
            if all(item_text in name_low for item_text in terms) or any(text_item == name_low for text_item in terms):
                continue
            credit(name_low)
    for chunk in section_chunks:
        for text_line in chunk.splitlines()[1:]:
            if text_line.startswith("…"):
                continue
            low = text_line.lower()
            if any(token_text in low for token_text in terms):
                continue
            credit(low)
    return f"(also matched: {', '.join(extra)})\n\n" if extra else ""


def _skipped_line(symbol_name: str, offset: int, limit: int) -> str:
    """The line that says a section was stepped over, in the longest form
    that fits `limit`.

    The section's own name is in it, and a section name can be longer than a
    small budget on its own: at 60 characters `'Documentation pointing at
    things that are not there' does not fit in 60 characters; raise the
    budget to see it` is 113. `limit` is a ceiling here as it is everywhere
    else in this module, so the forms shorten until one fits and the name is
    the first thing given up.
    """
    for form in ((f"… {symbol_name!r} does not fit in {limit} characters; "
                 "raise the budget to see it"),
                 f"… {symbol_name!r} does not fit in {limit} characters",
                 f"… section {offset + 1} does not fit in {limit} characters",
                 f"… section {offset + 1} does not fit"):
        if len(form) <= limit:
            return form
    return ""


def _more_note(room: int, words: str = "", offset: int = 0,
               *, unshown: bool = True, sfield: str = "") -> str:
    """The "more sections match" note, only if it fits: a note that says
    "more" when there is no more, or that pushes the answer past its limit,
    is the defect this guards.

    With `words` it also carries the handle for the sections that went
    unshown. When that longer note does not fit but the plain one does, the
    plain one goes out: half the note is still true.
    """
    for form in _note_forms(words, offset, unshown=unshown, sfield=sfield):
        if len(form) + 2 <= room:
            return form
    return ""


def _note_forms(words: str, offset: int, *, unshown: bool = True,
                sfield: str = "") -> list:
    """The note under an answer that could not finish, longest first.

    The order is what the answer gives up first. The long form is the sentence
    with the handle after it. The short form is the handle with just enough
    words to say what it is: at limit 100 the sentence alone is half the
    answer, and a note that says there is more without saying how to get it is
    a fact with nothing behind it. The bare sentence is last, because it is
    the one that leaves those sections unreachable.

    `unshown` is false in the other case this note answers: every matching
    section was shown, but one of them could not print the handle for the rows
    it cut, because the question is long and a handle carries the question.
    Then "more sections match" would not be true, and only the forms that
    carry the handle are worth printing at all.
    """
    plain = "… more sections match; ask for something narrower"
    if not words:
        return [plain] if unshown else []
    field = _encode(words)
    tail = f":{sfield}" if sfield else ""
    if not unshown:
        return [(f"… more of these sections than fit here; "
                f"more:sections:{field}:{offset}{tail}")]
    return [f"{plain}, or more:sections:{field}:{offset}{tail}",
            f"… more sections: more:sections:{field}:{offset}{tail}",
            plain]


_HANDLE_KIND = re.compile(r"more:([a-z]+):")


# The one kind of handle a `sections` handle cannot stand in for.
#
# Room bought for one part of an answer is paid for by another, and the only
# price never worth paying is a list the reader could have asked for in full,
# traded for one they could not. A `sections` handle re-renders the sections
# from the first one this answer could not finish, and a section that could
# not print its own `rows` handle is exactly what sets that index, so giving
# up `rows` (or `unmatched`, which points at lines no answer to this question
# would have printed) to buy the `sections` handle loses nothing: the wider
# call reaches those rows. `## Defined here` past its cap is a different list,
# reached only through `more:defs:`, and nothing else stands in for it.
_KEPT_KINDS = frozenset(("defs",))


def _handle_kinds(blocks: list) -> set:
    """The handles in an answer whose loss no other handle would make good."""
    return set(_HANDLE_KIND.findall("\n\n".join(blocks))) & _KEPT_KINDS


def _assemble(map_path: str, terms: list, expanded: list, candidates: list,
              words: str, *, scored: list, room: int, hold: int,
              scope: dict | None = None) -> tuple:
    """The answer's blocks, in order, with `hold` characters kept back from
    everything above the "more sections match" note so the note can still be
    printed.

    Returns `(out, def_block, section_chunks, wanted_note, note, unshown)`,
    where `unshown` says whether a matching section went unshown, as against
    one shown without a handle for the rows it cut. `ask()`
    runs this once with `hold` at zero and, only when a note was wanted and
    came out without its handle, once more with room set aside for it: a
    pointer to the sections nobody saw is worth more than the row it costs,
    and the row it costs is one the tail's own handle can fetch back.
    """
    collected, section_chunks = [], []
    start = room
    room -= hold
    def_block = _definitions_block(map_path, terms, room, candidates, words,
                                   scope=scope)
    if def_block:
        collected.append(def_block)
        room -= len(def_block) + 2
    visited = 0
    first_unshown = len(scored)
    for index, (_hits, heading, block_text) in enumerate(scored):
        chunk, attempted, handed = _section_answer(heading, block_text, expanded, room, words,
                                                   scope=scope)
        if attempted:
            visited += 1
        # Where a `more:sections:` handle resumes: the first section this
        # answer could not show, or could not show all of and could not print
        # a handle for. The second kind is printed here as well as pointed at,
        # so a chained walk sees it twice rather than not at all.
        if (not attempted or not handed) and first_unshown == len(scored):
            first_unshown = index
        if chunk:
            collected.append(chunk)
            section_chunks.append(chunk)
            room -= len(chunk) + 2
    # `hold` was set aside for the note and the blank line before it, and
    # every block above has already been charged its own blank line, so the
    # two characters `_more_note` adds again are given back with it. Never
    # past `start`: with nothing printed there is no blank line to pay for.
    room = min(room + hold + 2, start) if hold else room
    note = ""
    if first_unshown < len(scored):
        # Only when a matching section really went unshown, or was shown
        # without the handle for what it cut, and only if the note itself
        # fits: a note that says "more" when there is no more, or that pushes
        # the answer past its limit, is the defect this guards.
        note = _more_note(room, words, first_unshown, unshown=visited < len(scored),
                          sfield=_scope_field(scope))
        if note:
            collected.append(note)
            room -= len(note) + 2
    cblock = _callers_block(map_path, words, room)
    if cblock:
        collected.append(cblock)
    return (collected, def_block, section_chunks, first_unshown < len(scored), note,
            visited < len(scored))


def ask(map_path: str, words: str, limit: int = 12000, files=()) -> str:
    """The part of the map that mentions these words, and nothing else.

    A map is generated so nobody has to search the repository. Then it is 253 KB,
    and searching *it* is the same problem one size down: grep hands back matching
    lines with no idea which section they came from, so the reader either takes
    the lines without their meaning or opens the whole file — and opening the
    whole file puts it into every message that follows.

    So: sections, ranked by how much they mention what was asked, cut to a size
    that answers rather than a size that has to be paid for on every later turn.

    `files` are the paths the reader is working in, from `--files a.py,b.py`
    or the MCP `files` argument. Inside each section the rows naming one of
    them come first and the rest follow with the section's usual tail, so an
    agent editing `billing/` gets the same answer with its own half of the
    repository at the top. Without it nothing about the answer changes, which
    is checked by the golden suite: every expected file was recorded without
    `files` and none of them moved when this was added.
    """
    try:
        content = map_text(map_path)
    except OSError as exc:
        return f"no map at {map_path}: {exc}"

    terms = [word.lower() for word in re.split(r"[\s,]+", words) if len(word) > 1]
    if not terms:
        return "ask what?"
    expanded = _expand(terms)
    half = set(expanded) - set(terms)
    # Every word `_expand` added beyond what was typed, in order, deduped:
    # the largest an "also matched" line could possibly be, reserved from
    # `room` up front so that line never pushes an answer past `limit`.
    # `limit` is a ceiling for everyone who calls `ask()`, this note included.
    candidates = list(dict.fromkeys(token_text for token_text in expanded if token_text not in terms))
    note_room = len(f"(also matched: {', '.join(candidates)})") + 2 if candidates else 0
    # What the named files are, resolved once against the map beside this
    # one. A question asked without `--files` opens no second file and takes
    # exactly the path it took before.
    scope = _scope(map_path, files)

    # `ask()` synthesises its own "## Defined here" below, from
    # `_definitions_block`, so the brief's own section of that name (kept
    # in the map text for the pointer's section list and for a human
    # reading the brief directly) is dropped here before ranking. Left in,
    # a question that matches both would answer with the same rows twice.
    blocks = [(heading, block_text) for heading, block_text in _blocks(content) if heading.strip() != "## Defined here"]
    scored = _rank(blocks, expanded, half)
    if not scored:
        block = _definitions_block(map_path, terms, limit - note_room,
                                   candidates, words, scope=scope)
        if block:
            return _also_matched(block, [], terms, candidates) + block
        cblock = _callers_block(map_path, words, limit)
        if cblock:
            return cblock
        # What was indexed, said out loud. The old wording promised more than
        # it knew — "a real absence rather than a search that missed" — about a
        # constant that was in the product on line 31, in a language the index
        # did not cover. A map that overstates its reach turns "I did not look"
        # into "it is not there", and the reader stops looking too.
        looked = ""
        try:
            with open(os.path.join(os.path.dirname(map_path) or ".",
                                   "framework_map.json"), encoding="utf-8") as handle:
                counts = (json.load(handle) or {}).get("indexed") or {}
            if counts:
                looked = (" indexed: "
                          + ", ".join(f"{where} {number} files"
                                      for where, number in sorted(counts.items())))
        except (OSError, ValueError):
            pass
        # Facts, not counsel. This is a script — a walk, some patterns, a JSON
        # file — and an answer that reasons about what the reader should
        # conclude is a script pretending to be an opinion. Say what was
        # searched and what was found; the conclusion is the reader's.
        return f"no match for {words!r}.{looked}"

    scored.sort(key=lambda element: -round(element[0], 2))
    room = limit - note_room
    arguments = (map_path, terms, expanded, candidates, words)
    built = _assemble(*arguments, scored=scored, room=room, hold=0, scope=scope)
    if built[3] and "more:sections:" not in built[4]:
        # A section went unshown and the note that says so did not fit, or fit
        # only in the form that cannot say where to look. Buy it back with
        # room from the blocks above, trying the three forms of the note in
        # turn, and keep the first answer that is better than this one.
        #
        # Better is not "has a note". Two rules bound the trade. The room
        # has to come from somewhere, and it must not come out of the
        # definitions handle: at limit 100 an answer with `… 2 more
        # definitions (more:defs:click_7:0)` can reach all 41 of them, and a
        # note pointing at the sections does not reach those definitions,
        # which are a different list. And it must not come out of the whole
        # `## Defined here` block, because where a name was declared is the
        # question this tool is asked most.
        for form in _note_forms(words, len(scored), unshown=built[5],
                                sfield=_scope_field(scope)):
            if built[4] and ("more:sections:" in built[4]
                             or "more:sections:" not in form):
                break
            retry = _assemble(*arguments, scored=scored, room=room, hold=len(form) + 2, scope=scope)
            if not retry[4] or ("more:sections:" in form
                                and "more:sections:" not in retry[4]):
                continue
            if (_handle_kinds(retry[0]) >= _handle_kinds(built[0])
                    and (retry[1] or not built[1])):
                built = retry
                break
    collected, def_block, section_chunks = built[0], built[1], built[2]
    answer = "\n\n".join(collected)
    return _also_matched(def_block, section_chunks, terms, candidates) + answer


def _stale(reason: str) -> str:
    """What `more()` says when a handle no longer names anything.

    One sentence, always the same opening, because a caller that chains
    handles has to be able to tell "there is nothing more" from an answer.
    """
    return f"no such handle in this map: {reason}"


def _handle_words(field: str) -> tuple:
    """`(words, terms, expanded, candidates)` for a handle's words field.

    The same four things `ask()` computes from the question it was given, from
    the same string it was given: the field is the question itself, not a slug
    of it, so `terms` here is the list `ask()` split, character for character,
    and the ranking and the row filter behind a handle are the ones that
    printed it.
    """
    words = _decode(field)
    terms = [word.lower() for word in re.split(r"[\s,]+", words) if len(word) > 1]
    if not terms:
        return words, [], [], []
    expanded = _expand(terms)
    candidates = [token_text for token_text in expanded if token_text not in terms]
    return words, terms, expanded, candidates


def _ranked(map_path: str, expanded: list, terms: list) -> list:
    """The map's sections that mention these words, best first: `ask()`'s own
    ranking, recomputed from the file on disk."""
    content = map_text(map_path)
    blocks = [(heading, block_text) for heading, block_text in _blocks(content) if heading.strip() != "## Defined here"]
    scored = _rank(blocks, expanded, set(expanded) - set(terms))
    scored.sort(key=lambda element: -round(element[0], 2))
    return scored


def more(map_path: str, handle: str, limit: int = 4000) -> str:
    """The rest of a list an answer cut short, from the handle it printed.

    Every place `ask()` and `find` stop early now print where they stopped:
    `more:rows:<section>:<words>:<offset>` and its four siblings. Nothing is
    written down between the two calls. This reads the same map, ranks it the
    same way, filters the same rows, and continues from `offset`, so the only
    state is the handle itself and a map that has not changed underneath it.

    An answer asked with `--files` carries the scope in one more field, and
    the four scoped kinds accept it: `more:rows:<section>:<words>:<offset>:
    <files>`. It has to be there. The offset counts rows in the order the
    scoped answer printed, and without the scope this would slice the
    unscoped order at that number: every row `--files` demoted past the cut
    would be skipped and every row it promoted would come back twice. That is
    the one promise this project makes above all others, and a scoped answer
    used to void it silently.

    When it has changed, the handle is stale rather than wrong: a section the
    rebuild dropped, or a list that is now shorter than the offset, comes back
    as `no such handle in this map: ...` instead of a slice of some other
    list.

    The slice obeys the same rules the first answer did: whole rows, `limit`
    as a ceiling and not a target, and a tail carrying the next handle when
    there is still more after this.
    """
    handle = (handle or "").strip()
    if not handle.startswith(HANDLE_PREFIX):
        return _stale(f"{handle!r} is not a handle; they start with 'more:'")
    pieces = handle[len(HANDLE_PREFIX):].split(":")
    kind = pieces[0] if pieces else ""
    fields = pieces[1:]
    widths = {"rows": 3, "unmatched": 3, "defs": 2, "sections": 2, "find": 2,
              "at": 2, "ctx": 3, "aff": 4}
    # The graph answers say how wide their own handles are, so an answer
    # added there is resolvable here without a second list to keep true.
    widths.update({kind: how[0] for kind, how in _GRAPH_MORE.items()})
    # The four kinds an answer's scope can reach. `find` searches the lines
    # and `at` a definition; neither is ordered by `--files`, so neither
    # carries the field and a handle that puts one there is malformed. `ctx`
    # is out for the same reason from the other side: `context` takes no
    # files, so no answer it prints is ordered by a scope. If it ever gains
    # one, it belongs in this tuple and nowhere else. `aff` carries a file
    # list of its own and is still not scoped: those files are the question
    # it answers rather than an ordering laid over an answer to another one.
    scoped = ("rows", "unmatched", "defs", "sections")
    if kind not in widths:
        return _stale(f"{kind!r} is not one of " + ", ".join(widths))
    sfield = ""
    if kind in scoped and len(fields) == widths[kind] + 1:
        sfield, fields = fields[-1], fields[:-1]
    if len(fields) != widths[kind]:
        want = (f"{widths[kind]} fields after the kind, or {widths[kind] + 1} "
                f"with a scope," if kind in scoped
                else f"{widths[kind]} fields after the kind,")
        return _stale(f"a more:{kind} handle has {want} this one has "
                      f"{len(fields) + (1 if sfield else 0)}")
    try:
        scope = _scope_from_field(map_path, sfield) if sfield else None
    except ValueError as exc:
        return _stale(f"{sfield!r} is not a file list this wrote: {exc}")
    try:
        offset = int(fields[-1])
    except ValueError:
        return _stale(f"{fields[-1]!r} is not an offset")
    if offset < 0:
        return _stale("an offset cannot be negative")

    if kind == "at":
        # The same lookup `at()` did, from the same map, continuing from the
        # line this offset counts to. Nothing is stored between the two calls:
        # the place is in the handle, and the definition it names is whatever
        # the map on disk now says it is.
        try:
            place = _decode(fields[0])
        except ValueError as exc:
            return _stale(f"{fields[0]!r} is not a place this wrote: {exc}")
        return at(map_path, place, limit, offset)

    if kind == "ctx":
        # One block of a `context` answer, from the line this offset counts
        # to. Nothing is stored between the two calls either: the block and
        # the name are in the handle, and the block is composed again from
        # the same functions over the map on disk, at this call's own budget.
        block = fields[0]
        if block not in CONTEXT_NAMES:
            return _stale(f"{block!r} is not a context block; they are "
                          + ", ".join(CONTEXT_NAMES))
        try:
            named = _decode(fields[1])
        except ValueError as exc:
            return _stale(f"{fields[1]!r} is not a name this wrote: {exc}")
        lines = _context_lines(map_path, block, named, limit)
        if offset >= len(lines):
            return _stale(f"the {block} block for {named!r} is {len(lines)} "
                          f"line{'' if len(lines) == 1 else 's'} long, and "
                          f"this handle asks for line {offset + 1} of it")
        def ctx_handle(received: int) -> str:
            return f"more:ctx:{block}:{fields[1]}:{received}"

        chunk, reached = _context_chunk(CONTEXT_HEADS[block], lines[offset:],
                                        limit, block, fields[1], base=offset)
        if reached == offset:
            return _cut_row(CONTEXT_HEADS[block], lines[offset], limit,
                            ctx_handle, offset, total=len(lines)) or chunk
        return chunk

    if kind == "aff":
        # The same walk `affected` did, from the same map, continuing from
        # the line this offset counts to. Nothing is stored between the two
        # calls: the block, the files and the depth are in the handle, and
        # the graph is whatever the map on disk now holds.
        block = fields[0]
        if block not in AFFECTED_NAMES and block not in AFFECTED_FORMATS:
            return _stale(f"{block!r} is not an affected block; they are "
                          + ", ".join(AFFECTED_NAMES + AFFECTED_FORMATS))
        try:
            named = [file_path for file_path in _decode(fields[1]).split(",") if file_path]
        except ValueError as exc:
            return _stale(f"{fields[1]!r} is not a file list this wrote: {exc}")
        try:
            walked = int(fields[2])
        except ValueError:
            return _stale(f"{fields[2]!r} is not a depth")
        outcome = affected(load_map(os.path.dirname(map_path) or "."), named,
                          walked)
        lines = block_lines(outcome, block)
        if offset >= len(lines):
            return _stale(f"the {block} block for {', '.join(named)} is "
                          f"{len(lines)} line{'' if len(lines) == 1 else 's'} "
                          f"long, and this handle asks for line {offset + 1} "
                          "of it")
        heading = (format_head(outcome, block) if block in AFFECTED_FORMATS
                else AFFECTED_HEADS[block])
        def aff_handle(obtained: int) -> str:
            return f"more:aff:{block}:{fields[1]}:{walked}:{obtained}"

        chunk, reached = _block_chunk(heading, lines[offset:], limit, aff_handle,
                                      offset)
        if reached == offset:
            return _cut_row(heading, lines[offset], limit, aff_handle, offset,
                            total=len(lines)) or chunk
        return chunk

    if kind in _GRAPH_MORE:
        return _graph_more(map_path, kind, fields, offset, limit)

    if kind == "find":
        from where_are_we._mapper.declare import find_text
        try:
            phrase = _decode(fields[0])
        except ValueError as exc:
            return _stale(f"{fields[0]!r} is not a phrase this wrote: {exc}")
        # Two ceilings, because `find` counts hits and `more` counts
        # characters: 40 is `find`'s own limit, so `more` never returns more
        # hits than `find` would, and `room` is this call's budget, which
        # `find_text` fills with whole hits and no more.
        return find_text(os.path.dirname(map_path) or ".", phrase, 40,
                         offset, room=limit)

    try:
        words, terms, expanded, candidates = _handle_words(fields[-2])
    except ValueError as exc:
        return _stale(f"{fields[-2]!r} is not a question this wrote: {exc}")
    if not terms:
        return _stale(f"{words!r} holds no word to ask about")

    if kind == "defs":
        map_rows = _files_first(definitions_for(map_path, terms, candidates, cap=0),
                            scope)
        if offset >= len(map_rows):
            return _stale(f"{len(map_rows)} names in this map hold {words!r}, "
                          f"and this handle asks for number {offset + 1}")
        block, reached = _defined_here(map_rows[offset:], limit, words, offset,
                                       sfield)
        if reached == offset:
            scoped = f":{sfield}" if sfield else ""
            return _cut_row(
                "## Defined here", map_rows[offset], limit,
                lambda received: f"more:defs:{_encode(words)}:{received}{scoped}",
                offset, total=len(map_rows)) or block
        return block

    try:
        scored = _ranked(map_path, expanded, terms)
    except OSError as exc:
        return f"no map at {map_path}: {exc}"

    if kind == "sections":
        if offset >= len(scored):
            return _stale(f"{len(scored)} sections mention {words!r}, and this "
                          f"handle asks for number {offset + 1}")
        # Contiguous, unlike `ask()`'s own loop: this is walking a list from
        # an offset, and the handle it prints has to be further along than the
        # one it was given or a caller chaining handles never terminates. So
        # it stops at the first section that does not fit rather than skipping
        # it for a shorter one behind it.
        # The note is held back before anything else is printed, not offered
        # whatever is left at the end. It carries the handle that continues
        # this walk, and a continuation that cannot say where it stopped ends
        # the chain in the middle of the list it was asked to finish.
        hold = len(f"… more sections match; ask for something narrower, or "
                   f"more:sections:{_encode(words)}:{len(scored)}"
                   f"{':' + sfield if sfield else ''}") + 2
        collected, room, reached = [], limit - hold, offset
        for index, (_hits, heading_text, block_text) in enumerate(scored[offset:], offset):
            chunk, attempted, handed = _section_answer(heading_text, block_text, expanded, room,
                                                       words, scope=scope)
            if not attempted:
                break
            if chunk and not handed and index > offset:
                break  # leave this whole section to the next call, with room
            reached = index + 1
            if chunk:
                collected.append(chunk)
                room -= len(chunk) + 2
        if reached == offset:
            # A section whose head alone overruns. The unit this chain
            # carries is a section rather than a row, so there is nothing to
            # cut to fit; what matters is the same, that the chain advances,
            # so this names the section it stepped over and hands on a handle
            # past it. Refusing here put every section after it out of reach.
            symbol_name = scored[offset][1].lstrip("#").strip()
            text_line = _skipped_line(symbol_name, offset, limit)
            if not text_line:
                # Below about thirty characters there is no sentence to say
                # this in. `_block_chunk` returns nothing in the same corner
                # rather than overrunning to explain itself.
                return ""
            # The room the note may take is what this line left, not the
            # whole budget: `limit` is a ceiling here as it is everywhere
            # else in this module, and handing `_more_note` the ceiling
            # defeats both halves of its own job. And a handle only where
            # there is a section after this one to fetch, which is the guard
            # the normal path below has as `reached < len(scored)`; without
            # it the last section printed a handle for an offset one past
            # the end, and following it was refused.
            note = (_more_note(limit - len(text_line) - 1, words, offset + 1, unshown=True,
                               sfield=sfield)
                    if offset + 1 < len(scored) else "")
            return "\n".join([text_line] + ([note.strip()] if note else []))
        room += hold
        if reached < len(scored):
            note = _more_note(room, words, reached, unshown=True, sfield=sfield)
            if note:
                collected.append(note)
        return "\n\n".join(collected) or (
            f"sections {offset + 1} to {reached} of {len(scored)} hold no row "
            f"that mentions {words!r}")

    for _hits, heading_text, block_text in scored:
        if _head_slug(heading_text) != fields[0]:
            continue
        matching, other = _rows_by_match(block_text, expanded)
        map_rows = _files_first(matching if kind == "rows" else other, scope)
        what = "matching rows" if kind == "rows" else "rows that do not mention it"
        if offset >= len(map_rows):
            return _stale(f"{heading_text.lstrip('#').strip()!r} has {len(map_rows)} "
                          f"{what} for {words!r}, and this handle asks for "
                          f"number {offset + 1}")
        chunk, _attempted, reached, _handed = _rows_chunk(
            heading_text, map_rows[offset:], 0, limit, fields[0], words=_encode(words), base=offset, kind=kind,
            sfield=sfield)
        if reached == offset:
            scoped = f":{sfield}" if sfield else ""
            return _cut_row(
                heading_text, map_rows[offset], limit,
                lambda fetched, scoped=scoped: (f"more:{kind}:{fields[0]}:{_encode(words)}:"
                             f"{fetched}{scoped}"),
                offset, total=len(map_rows)) or chunk
        return chunk
    return _stale(f"no section called {fields[0]!r} mentions {words!r}")


LOG_NAME = ".wawe-ask.log"


def log_answer(out_dir: str, tool: str, words: str, answer: str, room: int) -> None:
    """Append one JSON line to `<out_dir>/.wawe-ask.log`: how big this answer
    was, and against what room it was cut.

    Every answer here is trimmed to a budget, and until now nothing recorded
    what that budget actually cost in a real session - `ask`'s own claims about
    tokens saved rested on one production run, not on what every call since
    has spent. Off with `WAWE_ASK_LOG=0`. Never raises: a log is a
    convenience, not a reason to fail the question it is logging.
    """
    if not LOG_ANSWERS:
        return
    map_row = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "tool": tool,
        "words": words,
        "chars": len(answer),
        "tokens": len(answer) // 4,
        "room": room,
    }
    try:
        with open(os.path.join(out_dir, LOG_NAME), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(map_row) + "\n")
    except OSError:
        pass


# Lives here rather than in the renderer it grew up in: it reads a written
# map off disk and hands back rows, which is this module's job, and three
# callers (this module, the MCP server and the language server) reach it
# through the facade. While it sat in `_mapper/render.py`, the renderer
# imported this module for `fit_lines` and this module imported the facade to
# reach back, which is the cycle the fourteen-line comment that used to sit in
# `_defined_block` was apologising for.
DEFINITIONS_CAP = 40  # how many definitions one answer prints; `more()` passes
# `cap=0` to see past it, which is the only way rows 41 and after were ever
# reachable.


def definitions_for(map_path: str, terms: list[str],
                    extra: list[str] | None = None,
                    cap: int = DEFINITIONS_CAP) -> list[str]:
    """Exact places, from the map's own index of what was defined where.

    Answered before any prose, because this is the question actually being
    asked. A scenario author looking for `def ad_product_shows` wants a file and
    a line; told which module it lives in, they grep the module. Over one run
    that was forty hand searches against three questions to the map.

    `terms` keeps its original meaning: a name counts only when it holds
    every one of them, or is exactly one of them - "invoice checkout" is a
    name naming both, not a name naming either. `extra` is `ask()`'s
    synonym and stem words, each of which is enough on its own; asking for
    "login" should not lose `def login` because it does not also mention
    "auth". Literal matches are returned before expansion-only ones so a
    name that answers what was actually typed is never pushed out of the
    40-row cap by one that only answers a synonym.
    """
    path = os.path.join(os.path.dirname(map_path) or ".", "framework_map.json")
    try:
        with open(path, encoding="utf-8") as handle:
            defs = (json.load(handle) or {}).get("definitions") or {}
    except (OSError, ValueError):
        return []
    extra = extra or []
    literal, expansion = [], []
    for symbol_name, where in defs.items():
        map_row = f"- `{symbol_name}` — {where}"
        matches = _name_matches(symbol_name, terms, extra)
        if matches == "literal":
            literal.append(map_row)
        elif matches == "expansion":
            expansion.append(map_row)
    map_rows = sorted(literal) + sorted(expansion)
    return map_rows[:cap] if cap else map_rows


# The name this was called before it was admitted to be public, kept so a
# caller that already imported it does not break. Deprecated: use
# `definitions_for`.
_definitions_for = definitions_for


def _name_matches(symbol_name: str, terms: list, extra: list) -> str:
    """`"literal"`, `"expansion"` or `""` for one name against a question.

    The rule `definitions_for` has always used, named so `spans_for` answers
    the same question about the same names: the two differ in what they print
    about a name, never in which names they print.
    """
    low = symbol_name.lower()
    if terms and (all(item_text in low for item_text in terms) or any(text_item == low for text_item in terms)):
        return "literal"
    if any(token_text in low for token_text in extra):
        return "expansion"
    return ""


def _site(site: dict) -> str:
    """One declaration site: `a.py:10-24 (function)`.

    `?` for an end nothing knew, which is the convention the call graph
    already uses for a callee it could not resolve. A start with a wrong end
    would be worse than no end at all: an agent editing by anchor would cut
    the file at a line this map guessed.
    """
    end = site.get("end")
    return (f"{site.get('file')}:{site.get('start')}-"
            f"{end if end is not None else '?'} ({site.get('kind') or 'name'})")


def file_list(entry_value: "str | list[str] | tuple[str, ...] | None", read_stdin=None) -> list:
    """The files a `--files` value or an MCP `files` argument names.

    A comma or newline separated list, or `-` for a newline list on stdin,
    which is how a caller hands over the output of `git diff --name-only`
    without building a command line out of it. Blank entries are dropped and
    the order is kept: it is a set, and printing it back in the order it was
    given is what makes an error message recognisable.
    """
    if entry_value is None:
        return []
    if isinstance(entry_value, (list, tuple)):
        given = [str(element) for element in entry_value]
    elif entry_value.strip() == "-":
        given = (read_stdin() if read_stdin else "").splitlines()
    else:
        given = [entry_value]
    collected = []
    for chunk in given:
        for raw_part in re.split(r"[,\n]", chunk):
            piece = raw_part.strip()
            if piece and piece not in collected:
                collected.append(piece)
    return collected


def unknown_files(map_path: str, files) -> list:
    """The paths named that no file this map indexed matches.

    A typo used to be silent: `--rank nosuch.py` personalises on nothing and
    returns the global order, which reads exactly like `--rank` with no
    argument. The command line says so on stderr; stdout is untouched, so the
    flag and the MCP tool still print the same bytes.
    """
    scope = _scope(map_path, files)
    if not scope or not scope["homes"]:
        # No files named, or no map beside this one to check them against.
        # Silence is the honest answer to "is this path real" when there is
        # nothing to ask.
        return []
    known = [rel for rels in scope["homes"].values() for rel in rels]
    return [want for want in scope["files"]
            if not any(_rank_graph.matches(rel, "", [want]) for rel in known)]


def rank_lines(map_path: str, files=(), words=(), limit: int = RANK_LIMIT) -> str:
    """The top definitions by PageRank over the file graph, one per line.

        0.044812401 build /repo/src/where_are_we/_mapper/build.py:243

    Score first, so the list reads as a ranking and sorts as one; nine digits,
    which is what the map rounded to before it sorted, so a row printed here
    and a row stored under `rank` are the same characters.

    `files` personalises the walk on the paths the reader named and `words`
    are the identifiers they asked about. Given neither, this recomputes what
    the build stored, from the same two keys of the same file: the CI step
    compares the two lists rather than trusting that they agree.

    `words` is split the way `ask()` splits a question, whether it arrives as
    one string from `--ask` or as a list from the MCP tool, so the flag and
    the tool weigh the same identifiers and print the same bytes.
    """
    if isinstance(words, str):
        words = [words]
    words = [word for piece in (words or ()) for word in re.split(r"[\s,]+", str(piece)) if word]
    path = os.path.join(os.path.dirname(map_path) or ".", "framework_map.json")
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle) or {}
    except (OSError, ValueError) as exc:
        return f"no map at {path}: {exc}"
    map_rows = _rank_graph.rows(payload, files=files, words=words, limit=limit)
    if not map_rows:
        return "nothing to rank: the map declares no name any file references"
    return "\n".join(f"{map_row['score']:.9f} {map_row['name']} "
                     f"{map_row['file']}:{map_row['line']}" for map_row in map_rows)


def spans_for(map_path: str, terms: list[str], extra: list[str] | None = None,
              cap: int = DEFINITIONS_CAP) -> list[str]:
    """Every home of every name these words name, one line per name.

        charge: a.py:10-24 (function), b.py:88-91 (function)

    The same names `definitions_for` returns, and all of their sites rather
    than the first one the walk happened to reach. A name declared in two
    files used to come back as one of the two, chosen by directory order, and
    nothing in the answer said the other existed.

    A map with no `spans` key was built before 1.5.0; then this is
    `definitions_for`, which every such map does hold.
    """
    path = os.path.join(os.path.dirname(map_path) or ".", "framework_map.json")
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle) or {}
    except (OSError, ValueError):
        return []
    spans = document.get("spans")
    if not spans:
        return definitions_for(map_path, terms, extra, cap)
    extra = extra or []
    literal, expansion = [], []
    for symbol_name, sites in spans.items():
        map_row = f"{symbol_name}: " + ", ".join(_site(string_item) for string_item in sites)
        matches = _name_matches(symbol_name, terms, extra)
        if matches == "literal":
            literal.append(map_row)
        elif matches == "expansion":
            expansion.append(map_row)
    map_rows = sorted(literal) + sorted(expansion)
    return map_rows[:cap] if cap else map_rows


# What `--at` and the MCP `at` tool print at, in characters: the same budget
# one `ask` answer gets, because it lands in the same conversation.
AT_BUDGET = 12000


def _at_target(target: str) -> tuple:
    """`(file, line)` from `FILE:LINE`, or `(None, complaint)`."""
    content = (target or "").strip()
    file, sep, number = content.rpartition(":")
    if not sep or not file:
        return None, (f"{content!r} is not a place: give me FILE:LINE, the file "
                      "and line a stack trace names")
    try:
        text_line = int(number)
    except ValueError:
        return None, f"{number!r} is not a line number"
    if text_line < 1:
        return None, "a line number starts at 1"
    return (file, text_line), ""


def _at_files(paths, wanted: str) -> list:
    """The indexed paths `wanted` names, best match first.

    A stack trace says `billing/charge.py`, the map holds whatever path the
    walk saw, and both are the same file. So: the exact path if the map holds
    it, else every path ending in it, else every path with that basename. One
    rung at a time, and never two rungs at once, so a question that names a
    path the map holds is answered about that path and no other.

    The last rung can match several files, because two directories may both
    hold an `m.py` and a bare basename does not say which. This returns all of
    them, sorted; `at` answers about the first in path order and names the
    rest, rather than picking one silently.
    """
    paths = sorted(paths)
    exact = [path_item for path_item in paths if path_item == wanted]
    if exact:
        return exact
    suffix = [piece for piece in paths if piece.endswith(("/" + wanted, os.sep + wanted))]
    if suffix:
        return suffix
    base = os.path.basename(wanted)
    return [path_text for path_text in paths if os.path.basename(path_text) == base]


def at(map_path: str, target: str, limit: int = AT_BUDGET,
       offset: int = 0) -> str:
    """The whole definition enclosing `FILE:LINE`, from the map's own index.

    The move an agent makes after every stack trace, which until now was a
    `Read` with a guessed offset around the line and a second one when the
    guess cut the function in half. The map already knows where that
    definition starts and ends, and already holds the lines.

    The innermost enclosing definition, because a method inside a class is
    what a line inside that method is part of; ask about the class's own line
    to get the class. A definition whose end nothing knew cannot be said to
    enclose anything, so it is offered as a neighbour instead: that is the
    honest answer for a language read by the regex table, and `file:10-?` is
    what it looks like.

    Whole lines, up to `limit`, with a tail carrying the handle that fetches
    the rest. `offset` is how many lines of the definition to skip, which is
    what `more:at:` continues from.
    """
    where, complaint = _at_target(target)
    if where is None:
        return complaint
    wanted, text_line = where
    path = os.path.join(os.path.dirname(map_path) or ".", "framework_map.json")
    try:
        with open(path, encoding="utf-8") as file_handle:
            document = json.load(file_handle) or {}
    except (OSError, ValueError) as exc:
        return f"no map at {path}: {exc}"
    # `"spans" not in doc`, not `not spans`: a 1.5.0 map of a tree that
    # declares nothing holds an empty index, and telling its reader the map is
    # from an older release would send them to rebuild something that is
    # already current.
    if "spans" not in document:
        return ("this map has no spans index: it was built by a version "
                "before 1.5.0, which recorded one line per name and no end. "
                "Rebuild with --force: a build skips a tree that has not "
                "moved, so an upgrade alone does not add the key")
    spans = document.get("spans") or {}
    indexed = source.paths(document)
    files = _at_files(set(indexed) | {text_s["file"] for row_items in spans.values()
                                      for text_s in row_items}, wanted)
    if not files:
        return (f"no file in this map is called {wanted!r}; "
                f"{len(indexed)} files were indexed")
    here = [(site["file"], site["start"], site.get("end"),
             site.get("kind") or "name", symbol_name)
            for symbol_name, map_rows in spans.items()
            for site in map_rows
            if site.get("file") in files]
    if not here:
        return (f"no definition encloses {wanted}:{text_line} "
                f"(nothing in this map is declared in {', '.join(files)})")
    # Innermost first: the deepest declaration that still contains the line,
    # then the tightest of those, then by name, so the answer to one question
    # is one definition and the same one every time.
    holding = sorted((section for section in here
                      if section[2] is not None and section[1] <= text_line <= section[2]),
                     key=lambda string_item: (-string_item[1], string_item[2], string_item[4], string_item[0]))
    if not holding:
        near = sorted(here, key=lambda string_item: (abs(string_item[1] - text_line), string_item[1] > text_line,
                                            string_item[0], string_item[1], string_item[4]))[:3]
        answer = (f"no definition encloses {wanted}:{text_line} (nearest: "
                  + ", ".join(f"{string_item[4]} " + _site({"file": string_item[0], "start": string_item[1],
                                                  "end": string_item[2], "kind": string_item[3]})
                              for string_item in near) + ")")
        # A declaration that starts above the line and ends nobody knows where
        # may well be the one the line is in. Saying only "nothing encloses it"
        # would report a bound of this index as a fact about the code.
        if any(string_item[2] is None and string_item[1] <= text_line for string_item in here):
            answer += ("; an end of ? is a declaration this map could not "
                       "measure, so one of them may be the one you are in")
        return answer
    # One file answers. Where a bare name matched several and more than one of
    # them holds a definition here, the header names them all: an answer that
    # picked one silently would be the map choosing, which is the thing it
    # says out loud everywhere else.
    also = sorted({string_item[0] for string_item in holding})
    file, start, end, kind, symbol_name = next(string_item for string_item in holding if string_item[0] == also[0])
    body_text = source.body_lines(document, file)[start - 1:end]
    if not body_text:
        return (f"{file}:{start}-{end} {symbol_name} ({kind}), and there is no text "
                "to read for that file")
    heading = f"{file}:{start}-{end} {symbol_name} ({kind})"
    if len(also) > 1:
        heading += (f" ({wanted} also matches "
                 + ", ".join(file_path for file_path in also if file_path != file)
                 + "; this is the first in path order)")
    if offset >= len(body_text):
        return _stale(f"{symbol_name} is {len(body_text)} lines long, and this handle asks "
                      f"for line {offset + 1} of it")

    remainder = body_text[offset:]
    most = len(remainder)
    field = _encode(target)

    def tail(count: int, *, handle: bool) -> str:
        left = most - count
        if not left:
            return ""
        with_handle = f" (more:at:{field}:{offset + count})" if handle else ""
        return f"\n… {left} more lines{with_handle}"

    def block(count: int, *, handle: bool) -> str:
        return "\n".join([heading, *remainder[:count]]) + tail(count, handle=handle)

    # How long the block would be, without building it. `at` is asked about a
    # definition, and a definition can be eleven thousand lines: joining the
    # whole list once per candidate count took 1.4 seconds on one, against
    # 0.06 for every other lookup this tool answers. The lengths are a running
    # sum, the count is found by bisection over it, and the text is joined
    # once, at the end.
    grown = list(accumulate((len(map_row) + 1 for map_row in remainder), initial=0))

    def size(count: int, *, handle: bool) -> int:
        return len(heading) + grown[count] + len(tail(count, handle=handle))

    for handle in (True, False):
        # A handle only where at least one line came back: a tail pointing at
        # the offset it was given is a chain that never advances.
        low, high = (1 if handle else 0), most
        if size(low, handle=handle) > limit:
            continue
        while low < high:
            mid = (low + high + 1) // 2
            if size(mid, handle=handle) <= limit:
                low = mid
            else:
                high = mid - 1
        # The bisection is over the lines, which only grow; the tail shrinks by
        # a digit or two as the count rises, so the found count can be one or
        # two long. Walked back, never far.
        while low > (1 if handle else 0) and size(low, handle=handle) > limit:
            low -= 1
        if size(low, handle=handle) <= limit:
            return block(low, handle=handle)
    return heading


# What `--context` and the MCP `context` tool print at, in characters: the
# same budget one `ask` answer gets, because it lands in the same
# conversation and is paid for again on every turn after.
CONTEXT_BUDGET = 12000

# How far `context` walks the blast radius. One hop, because the block is a
# fifth of one answer and depth 3 on a name forty files reach is the whole
# answer; the first line of every reply says so, and `impact` itself takes a
# depth for the reader who wants more.
CONTEXT_DEPTH = 1

# The five blocks `context` composes, in the order it prints them: the tool
# each block is the answer of, the head it prints, and the percentage of the
# budget it is guaranteed.
#
# A floor, not a cap. `_context_rooms` spends the budget in two passes: pass
# one asks every block what printing all of itself would cost, and pass two
# gives every block the smaller of that need and its floor and then hands
# what nobody claimed on, in this order, to the blocks still short. So a
# block never takes room from a block that wanted it, and a block is never
# cut while room the answer was allowed goes unspent.
#
# Strict shares were tried first and are the wrong shape: on the suite
# fixture at a 12000 character budget, `CheckoutPage` printed 6,462 characters
# of it and left 12 of its 41 declarations behind a handle, because its
# declarations wanted more than 15 percent while callers, callees and impact
# between them left thousands unspent. Eleven of the 224 names were cut that
# way with room to spare. What a fixed share buys is being able to say in
# advance what each block costs; the two passes keep the answer to a name
# deterministic, which is the half of that anyone reads.
#
# The order is the printing order, so what is said first is served first.
# The shares are stated in the first line of every answer and in the README
# beside the flag.
CONTEXT_BLOCKS = (
    ("spans", "## Declared in", 15),
    ("ask", "## What the map says", 35),
    ("callers", "## Callers", 15),
    ("callees", "## Callees", 15),
    ("impact", "## Impact", 20),
)
CONTEXT_NAMES = tuple(block for block, _head, _pct in CONTEXT_BLOCKS)
CONTEXT_HEADS = {block: heading for block, heading, _pct in CONTEXT_BLOCKS}

# A directory head `_group_dirs` wrote (``- `steps/` ``) and the rows it owns.
_GROUPED_HEAD = re.compile(r"^- `([^`]*/)`$")
_GROUPED_ROW = re.compile(r"^  - `([^`]+)`(.*)$")


def _ungroup_dirs(lines: list) -> list:
    """`_group_dirs` undone: every row carrying its own whole path again.

    `ask()` prints a run of rows under one directory head to save repeating
    the prefix, which reads well in an answer nobody is going to cut a second
    time. A `context` block is cut a second time, and a row that only means
    something under a head three lines above it is not a whole row: cut
    between the two, ``  - `login_steps.py` `` is a file the reader cannot
    place, and no handle puts the head back, because the handle continues the
    list from below it.

    Measured on the suite fixture at 1500 characters: seventeen names lost a
    row exactly this way, and none of them after this.
    """
    collected, directory = [], None
    for text_line in lines:
        heading = _GROUPED_HEAD.match(text_line)
        if heading:
            directory = heading.group(1)
            continue
        map_row = _GROUPED_ROW.match(text_line) if directory else None
        if map_row:
            collected.append(f"- `{directory}{map_row.group(1)}`{map_row.group(2)}")
            continue
        directory = None
        collected.append(text_line)
    return collected


def _context_lines(map_path: str, block: str, symbol_name: str, limit: int) -> list:
    """One block's whole answer, as lines, before it is cut to its share.

    Each block is what the tool of that name returns for this name, and
    nothing is summarised on the way: an empty block carries the same
    sentence the single call prints, so a `context` answer at a budget that
    fits it holds every row the five calls hold.

    `callers` and `callees` print one row per hit rather than the one comma
    separated line their flags print, and `spans` one row per name, because a
    block is cut by whole rows and a single line cannot be cut at all.

    `limit` is this call's own budget, and the `ask` block is rendered at it
    rather than at its share: the share decides how much of that answer is
    printed here, and the handle under it fetches the rest of the same
    answer, so a reader following the handle never meets a differently
    ranked one.
    """
    json_path = os.path.join(os.path.dirname(map_path) or ".",
                             "framework_map.json")
    if block == "spans":
        map_rows = spans_for(map_path, [symbol_name.lower()], cap=0)
        # A map built before 1.5.0 has no `spans` key, and `spans_for` answers
        # it out of `definitions`, whose rows are bullets already. Prefixing
        # those a second time opened every row of the block with two bullets
        # and a space, which is the first thing a reader sees in the window
        # between installing this release and the first `--force` rebuild.
        return [outcome if outcome.startswith("- ") else f"- {outcome}" for outcome in map_rows] or \
            [f"no declaration of {symbol_name!r} in the map"]
    if block == "ask":
        # Without its blank lines, and with the directory grouping undone. A
        # blank line is not a row, and this block is cut by whole rows: left
        # in, they cost nothing to fit and so always fit, and a block small
        # enough to hold two of them and nothing else came back as two blank
        # lines under a head.
        return _ungroup_dirs([text_line for text_line
                              in ask(map_path, symbol_name, limit).splitlines()
                              if text_line.strip()])
    if block == "callers":
        hits = callers(json_path, symbol_name)
        return [f"- {heading}" for heading in hits] or [f"nothing in the map calls {symbol_name}"]
    if block == "callees":
        hits = callees(json_path, symbol_name)
        return [f"- {heading_text}" for heading_text in hits] or [f"{symbol_name} calls nothing in the map"]
    return impact(json_path, symbol_name, CONTEXT_DEPTH).splitlines()


# What a row too long for the budget is marked with when it is cut, and the
# room that mark costs. The count is the row's whole length, so a reader can
# see how much was taken off and decide whether to ask again at a wider
# budget.
ROW_CUT = "… (row cut to fit; {} of {} characters)"


def _cut_row(heading: str, map_row: str, room: int, handle_at, offset: int,
             *, total: int) -> str:
    """The one row at `offset`, cut to `room`, with the marker and a handle
    past it.

    Every `more:` chain in this project continues a list by offset and stops
    at the first row that will not fit. `fit_indices` skips such a row and
    `_first_gap` puts the handle's offset back on it, so the handle the
    answer printed lands on exactly the row nothing can print, the next call
    refuses, and every row after it in that list is unreachable. Measured on
    this repository's own `--dead` at 900 characters before this existed: one
    row of 1501 characters stranded 25 of 39.

    So when nothing fits, the row itself is the answer, cut, marked, and the
    offset moves past it. A cut row counts as delivered: the reader has its
    beginning, knows exactly what was taken off, and the chain advances,
    which is the property the whole handle contract rests on. Better a row a
    reader can see the front of than a row no budget below its own length can
    ever reach.

    Nothing is forced past `room`: the shapes below are tried in order and
    the first that fits is printed. The tail outranks the head, because the
    tail is what carries the chain on and a head names a block the reader
    already asked for; and where even the handle will not fit, the count of
    what is left is printed without it, which is the line `_block_chunk`
    prints in the same corner. Under about the length of one handle there is
    no chain to have, and then this delivers the row and says so.
    """
    left = total - offset - 1
    plural = "" if left == 1 else "s"
    tails = []
    if left:
        # The handle first, then the count without it, which is the line
        # `_block_chunk` prints in the same corner: a reader told there is
        # more and not told how to get it has been handed a fact with
        # nothing behind it, but the count is still worth more than silence.
        tails.append(f"… {left} more line{plural} ({handle_at(offset + 1)})")
        tails.append(f"… {left} more line{plural}; no room for a handle")
    tails.append("")
    for tail in tails:
        for head_too in (True, False):
            above = f"{heading}\n" if head_too and heading else ""
            below = f"\n{tail}" if tail else ""
            mark = ROW_CUT.format(len(map_row), len(map_row))
            fits = room - len(above) - len(below) - len(mark)
            if fits >= 1:
                cut = map_row[:fits]
                return above + cut + ROW_CUT.format(len(cut), len(map_row)) + below
    return ""


def _context_chunk(heading: str, lines: list, room: int, block: str,
                   field: str, *, base: int) -> tuple:
    """One `context` block, cut to `room`, with its `more:ctx:` handle."""
    return _block_chunk(heading, lines, room,
                        lambda received: f"more:ctx:{block}:{field}:{received}", base)


def _block_chunk(heading: str, lines: list, room: int, handle_at, base: int) -> tuple:
    """`head` plus as many of `lines` as fit in `room`, with the tail that
    says how many are left and the handle that fetches them.

    Returns `(chunk, reached)`: the text, and how far into `lines` this got
    counted from `base`, which is what the handle's offset is and what
    `more()` checks to see whether it made any progress.

    `_fit_chunk` is the cut, shared with `_rows_chunk`; what belongs to this
    block is the tail it writes. A block whose head alone would overrun
    prints nothing, rather than a head with a count under it. A block with no
    line printed still prints its head and its tail: at a small budget the
    impact block is one caveat longer than the room it was given, and a head
    with `… 6 more lines (more:ctx:impact:charge:0)` under it is the
    difference between a block a reader can fetch and a block they cannot see
    exists.

    `handle_at(reached)` writes the handle that fetches the rest, and is
    where the two kinds of block differ: `context` prints a `more:ctx:` one
    and `affected` a `more:aff:`. Everything else about the cut, the tail and
    the floor below is the same for both, so both are the same code.
    """
    def tail_for(left: int, received: int, *, handles: bool) -> str:
        if not left:
            return ""
        plural = "" if left == 1 else "s"
        if handles:
            return f"… {left} more line{plural} ({handle_at(received)})"
        # No room for the handle beside the count. Say that, rather than
        # print a count of lines with nothing that fetches them: a reader
        # told there is more and not told how to get it has been handed a
        # fact with nothing behind it.
        #
        # `context` never gets here: `_block_floor` is the room for a head
        # and a tail with its handle, and a block that cannot be given that
        # much is left out of the answer instead. `more()` can, since it cuts
        # a block at whatever budget it was called with and a caller may ask
        # for two hundred characters. Measured: 0 of 1,666 `context` answers
        # over the three fixtures at seven budgets print this line.
        return f"… {left} more line{plural}; no room for a handle"

    chunk, reached, _lines, _tail = _fit_chunk(heading, lines, room,
                                               RESERVE_CONTEXT, tail_for,
                                               render=None, base=base)
    return chunk, reached


def _context_need(heading: str, lines: list) -> int:
    """The room one block needs to print all of itself.

    Its head, its lines with the newline each one costs, and the tail's
    reserve, which every block pays whether or not it ends up printing a
    tail. Exactly the number `_fit_chunk` has to be given for `fit_indices`
    to keep every line, so a block given this much is never cut and a block
    given less always is.
    """
    return RESERVE_CONTEXT + len(heading) + sum(len(text_line) + 1 for text_line in lines)


def _block_floor(heading: str, lines: list, handle: str) -> int:
    """The smallest room a block can be given and still be worth printing:
    its head, and a tail carrying the handle that fetches the whole of it.

    A head with a count under it and no handle beside the count names a list
    nobody can ask for, and the room it costs is room the block above it
    could have spent on its own handle. So this is a block's floor as much as
    its percentage share is, and below it the block is left out of the answer
    rather than printed as a stub.
    """
    tail = (f"… {len(lines)} more line{'' if len(lines) == 1 else 's'} "
            f"({handle})")
    return max(len(heading) + RESERVE_CONTEXT + 1, len(heading) + 1 + len(tail))


def _context_rooms(room: int, lines: dict, field: str) -> dict:
    """How much of `room` each `context` block gets."""
    return _block_rooms(room, CONTEXT_BLOCKS, lines,
                        lambda block: f"more:ctx:{block}:{field}:0")


def _block_rooms(room: int, blocks: tuple, lines: dict, handle_for) -> dict:
    """How much of `room` each block gets, in two passes.

    Pass one asks every block what printing all of itself would cost
    (`_context_need`). Pass two walks the blocks in the order they are
    printed in and gives each one the smaller of that need and its floor, out
    of what is left; then it walks them again and hands what nobody claimed
    to the blocks still short of their need, each taking up to what it is
    missing. `context` and `affected` are both cut this way, with their own
    block tuples and their own handles.

    So the percentages beside the blocks are floors rather than caps: a
    block is guaranteed its share and may have more when the others do not
    want theirs. The consequence worth stating is the one the whole tool is
    for: when the five answers together fit the budget, every one of them is
    printed whole, and `context` really is the five calls rather than five
    cuts of them.

    Two passes rather than a forward carry, because the block that is short
    is usually the first one. `spans` is printed before `callers`, `callees`
    and `impact`, and it is their unspent share that covers it; a carry could
    only ever help the blocks after the one that saved. Measured on the suite
    fixture at 12000 characters, `CheckoutPage`: `spans` needs 3,411 against a
    floor of 1,777, and the second pass covers the difference out of the 4,000
    or so that `callers` (96 needed against 1,777), `callees` (the same) and
    `impact` (647 against 2,370) never wanted.

    A block's floor is the larger of its percentage share and
    `_block_floor`, and a block that cannot be given that much out of what
    is left is given nothing at all. That happens below about six hundred
    characters, where five heads, five counts and five handles do not fit
    between them: there the blocks are served in order and the ones that fit
    are printed as a head and a handle, so the answer says what it did not
    print and how to fetch it. A block is printed whole only once its share
    covers all of it, which is later still. Measured on the same fixture,
    `click_7`: two blocks at 300 characters, three at 350, all five at 600,
    and the first block printed whole at 800.

    Deterministic: the needs come from the map, the floors from the block
    tuple and the heads, and the order is the order the blocks are printed
    in, so the same question at the same budget is always allocated the same
    way.
    """
    need = {block: _context_need(heading, lines[block])
            for block, heading, _pct in blocks}
    given, spare = {}, room
    for block, heading, pct in blocks:
        want = min(need[block], max((room * pct) // 100,
                                    _block_floor(heading, lines[block],
                                                 handle_for(block))))
        given[block] = want if want <= spare else 0
        spare -= given[block]
    for block, _head, _pct in blocks:
        if spare <= 0:
            break
        if not given[block]:
            continue  # a block there was no room to print stays unprinted
        extra = min(spare, need[block] - given[block])
        given[block] += extra
        spare -= extra
    return given


def context(map_path: str, symbol_name: str, limit: int = CONTEXT_BUDGET) -> str:
    """Everything the map holds about one name, in one answer.

    Five calls: `defines` for every home with its span, `ask` for the
    signature and the rows that mention it, `callers`, `callees`, and
    `impact` at depth 1. An agent that lands on a name made all five, paid
    the tool call overhead five times and read the same map file five times
    to do it. This is those functions, over that map, once.

    The blocks are `CONTEXT_BLOCKS`, and the percentage beside each one is
    the floor of what it gets: `_context_rooms` gives every block the smaller
    of its share and what it needs, then hands the rest on in that order to
    the blocks still short. The first line of every answer says so, so a
    reader who is handed a cut block knows what cut it. Whole rows; a tail
    under every block that could not print all of itself; a `more:ctx:`
    handle on that tail, which the `more` tool resolves like any other.

    The map rows block is `ask()`'s answer whole, its own `## Defined here`
    and `## Called by` included, so a home or a caller can appear twice: once
    in the block that is only about that, and once inside the answer `ask`
    would have given on its own. That is the point rather than an oversight.
    This is the five answers, not a summary of them, and a reader comparing
    it against the single call has to find the single call's own text in it.
    """
    symbol_name = _bare(symbol_name)
    if not symbol_name:
        return "context needs a name"
    field = _encode(symbol_name)
    shares = "/".join(str(pct) for _b, _h, pct in CONTEXT_BLOCKS)
    # Every character of this line is a character no block gets. At 12000 it
    # is one percent of the answer and at the MCP server's 1500 floor it is
    # twelve, so it says what the reader has to act on and nothing else: the
    # five blocks in order, the ceiling, and the shares. That the shares are
    # floors rather than caps is what `floor` says; the README and the skill
    # file explain the pass-on rule, and a reader who wants it there does not
    # need it in every answer.
    heading = (f"Context for `{symbol_name}`: declared, map rows, callers, callees, "
            f"impact to depth {CONTEXT_DEPTH}. {limit} characters, floor "
            f"shares {shares} percent.")
    if len(heading) > limit:
        # `limit` is a ceiling, as it is for `ask()`, and this line is the
        # smallest thing this tool has to say. Under it there is no answer,
        # not a first line that overruns.
        return ""
    # Every block pays for the blank line above it, so what the blocks divide
    # is what is left after the first line and those separators, and the
    # answer is inside `limit` however it divides.
    room = limit - len(heading) - 2 * len(CONTEXT_BLOCKS)
    collected = [heading]
    if room > 0:
        lines = {block: _context_lines(map_path, block, symbol_name, limit)
                 for block in CONTEXT_NAMES}
        rooms = _context_rooms(room, lines, field)
        for block, bhead, _pct in CONTEXT_BLOCKS:
            if not rooms[block]:
                continue
            chunk, _reached = _context_chunk(bhead, lines[block],
                                             rooms[block], block, field, base=0)
            if chunk:
                collected.append(chunk)
    return "\n\n".join(collected)


# How many selectors an oversized tool reply names before it stops and says
# how many there are. Enough to see what the selection looks like and to
# recognise the suite, few enough that the reply stays a sentence rather than
# becoming the list it is declining to print.
MCP_SELECTORS = 20


def affected_tool_answer(map_path: str, files, depth: int = DEFAULT_DEPTH,
                         fmt: str = "", limit: int = 12000) -> str:
    """What the MCP `affected` tool returns: the answer, bounded.

    The command line prints a selection whole however large, because it goes
    to `xargs` or, better, to the file `--affected-out` names. A tool reply
    has nowhere like that to go: it lands in the conversation and is re-read
    on every turn after it, which is why every other tool this server
    declares has a ceiling. So a selection that fits comes back whole and is
    the same bytes the flag prints; one that does not comes back as its count,
    its first `MCP_SELECTORS` selectors and the command that writes the whole
    of it to a file. Never a prefix that reads as the whole list: a selection
    silently cut is a test run that misses tests, which is the one thing this
    answer exists to prevent.
    """
    answer = affected_answer(map_path, files, depth, fmt, limit)
    if not fmt or len(answer) <= limit:
        return answer
    named = [file_path for file_path in files if file_path]
    outcome = affected(load_map(os.path.dirname(map_path) or "."), named, depth)
    map_rows = selectors(outcome, fmt)
    # The first line says the ceiling again, because this reply has one; the
    # whole answer said "printed whole" and this one is not.
    heading, bhead = summary(outcome, limit), format_head(outcome, fmt)
    tail = (f"selection too large for a tool reply: {len(map_rows)} selectors; "
            f"run where-are-we --affected {','.join(named)} "
            f"--affected-format {fmt} --affected-out FILE")
    # A prefix, not a best fit: these are "the first N", and the last line
    # says how many there are in all. One selector of a large suite can be a
    # kilobyte on its own, so the count of them that fit is not fixed.
    room, shown = limit - len(heading) - len(bhead) - len(tail) - 3, []
    for map_row in map_rows[:MCP_SELECTORS]:
        if len(map_row) + 1 > room:
            break
        shown.append(map_row)
        room -= len(map_row) + 1
    return "\n".join([heading, bhead, *shown, tail])


def selection_lines(map_path: str, files, depth: int = DEFAULT_DEPTH,
                    fmt: str = "") -> str:
    """The runner's selection alone: no first line, no head, no ceiling.

    What `--affected-out` writes, so `xargs behave < that file` is the whole
    of a pipeline's parsing. The prose answer goes to stdout for a person to
    read, and nothing has to be cut out of it again by a script.

    Empty, and so a file of zero bytes, when the change reaches nothing. That
    is the contract a pipeline is told to trust: an empty file means run
    nothing. The sentence saying so in words belongs to the answer a person
    reads, and written here it would be an argument behave fails on.
    """
    named = [file_path for file_path in files if file_path]
    if not named or fmt not in AFFECTED_FORMATS:
        return ""
    outcome = affected(load_map(os.path.dirname(map_path) or "."), named, depth)
    map_rows = selectors(outcome, fmt)
    return "\n".join(map_rows) + "\n" if map_rows else ""


# What one `affected` answer may take, in characters. The same ceiling
# `ask()` and `context` print at, so a selection read off the command line
# and a selection read off the MCP tool are the same answer at the same size.
AFFECTED_BUDGET = 12000


def affected_answer(map_path: str, files, depth: int = DEFAULT_DEPTH,
                    fmt: str = "", limit: int = AFFECTED_BUDGET) -> str:
    """Which tests a change to `files` reaches, from the graph in the map.

    `graph.affected` does the walk and this cuts it: the first line states
    the counts, the depth and the ceiling, and each block below gets the
    smaller of what it needs and its floor share, with what nobody claimed
    handed on in printing order, exactly as `context` divides its own budget.
    A block that could not print all of itself ends in a tail carrying a
    `more:aff:` handle, and `more()` continues that block from the line the
    handle names.

    A block with nothing in it is not printed at all: the first line has
    already said the count, and five heads over five empty lists are five
    rows of a budget spent saying nothing twice.

    `fmt` replaces the blocks with the one list a runner takes, `behave` or
    `pytest`, and that answer is not cut: no ceiling, no tail, no handle. The
    budget exists because prose lands in a conversation and is re-read on
    every turn after; a selection is a machine artefact that goes to `xargs`
    or to a file, and a selection cut in half is a test run that quietly
    misses tests. It is printed even when it is empty, because there the
    empty list is the answer. `selection_lines` is the same list without the
    first line or the head, which is what `--affected-out` writes.

    A block there is no room to print at all still gets a line: `… 2 rows in
    pages; raise the budget (more:aff:pages:...)`. `context` drops such a
    block silently, which is bearable when the reader asked about a name and
    can ask again; here the answer is a test selection, and a list of rows
    the reader cannot see and cannot fetch is the shape that makes a
    selection wrong rather than short. The room for those lines is taken out
    of the blocks' own share before they are allocated.
    """
    named = [file_path for file_path in files if file_path]
    if not named:
        return "affected needs the files a change touched"
    if fmt and fmt not in AFFECTED_FORMATS:
        return (f"{fmt!r} is not a format; they are "
                + ", ".join(AFFECTED_FORMATS))
    outcome = affected(load_map(os.path.dirname(map_path) or "."), named, depth)

    if fmt:
        # Before the ceiling, because this answer has none.
        return "\n\n".join([summary(outcome, 0), format_head(outcome, fmt)
                            + "\n" + "\n".join(block_lines(outcome, fmt))])

    heading = summary(outcome, limit)
    if len(heading) > limit:
        # `limit` is a ceiling here as it is for `ask()` and `context`, and
        # this line is the smallest thing this tool has to say. Under it
        # there is no answer, not a first line that overruns.
        return ""
    field = _encode(",".join(named))
    walked = outcome["depth"]

    def handle_for(block: str):
        return lambda received: f"more:aff:{block}:{field}:{walked}:{received}"

    lines = {block: block_lines(outcome, block) for block in AFFECTED_NAMES}
    blocks = tuple(map_entry for map_entry in AFFECTED_BLOCKS if lines[map_entry[0]])
    return _blocked_answer(heading, blocks, lines, handle_for, limit,
                           first="unreachable")


def _blocked_answer(heading: str, blocks: tuple, lines: dict, handle_for,
                    limit: int, *, first: str = "") -> str:
    """A first line and a set of blocks, cut to `limit` and never past it.

    The shape every graph answer in this project has: `affected`, `path`,
    `range`, `dead` and `hot` all print a line of counts and then blocks of
    whole rows, each block guaranteed a floor share and handed what the
    others did not want, each block that was cut ending in a tail with the
    handle that fetches the rest, and each block there was no room for at all
    printed as one "raise the budget" line rather than dropped in silence.

    `blocks` is `(name, head, floor percentage)` per block, already filtered
    to the ones holding a row: five heads over five empty lists are five rows
    of a budget spent saying nothing twice. `first` is the block whose
    "raise the budget" line is given up last, which is the block that says
    the answer is partial where an answer has one.
    """
    collected = [heading]
    # Every block pays for the blank line above it, so what the blocks divide
    # is what is left after the first line and those separators, and the
    # answer is inside `limit` however it divides.
    room = limit - len(heading) - 2 * len(blocks)
    rooms: dict = {}
    if blocks and room > 0:
        rooms = _rooms_with_left_out(room, blocks, lines, handle_for)
        for block, bhead, _pct in blocks:
            if not rooms.get(block):
                continue
            chunk, _reached = _block_chunk(bhead, lines[block], rooms[block],
                                           handle_for(block), 0)
            if chunk:
                collected.append(chunk)
    content = "\n\n".join(collected)
    short = [block for block, _h, _p in blocks if not rooms.get(block)]
    return "\n\n".join([content, *_left_out(short, lines, handle_for, limit - len(content) - 2, first)])


def _left_line(block: str, map_rows: list, handle_for) -> str:
    """The one line a block nobody had room for gets: how many rows it holds
    and the handle that fetches them."""
    number = len(map_rows)
    return (f"… {number} row{'' if number == 1 else 's'} in {block}; raise the budget "
            f"({handle_for(block)(0)})")


def _left_out(short: list, lines: dict, handle_for, room: int,
              first: str = "") -> list:
    """Those lines for every block that was not printed, as one paragraph,
    while they fit in what is left.

    Printed in the blocks' own order, but claimed in another: `first` takes
    its room first and is the last of these lines to be given up. On an
    `affected` answer that block is `unreachable`, the one that says the
    answer is partial, which is why it is last in `BLOCKS` and holds a
    quarter of the floor; walking `short` in that same order here made it the
    first line dropped. An answer with no such block passes no name and the
    lines are claimed in printing order. Measured at 600
    characters on a suite of eight feature files with a file the graph has no
    row for: three of these lines printed and none for `unreachable`, whose
    row was then out of reach.

    The rest are claimed in printing order, and what does not fit is dropped:
    at a budget that cannot hold five of these there is nothing better to do
    than print the ones it can hold, and the first line still carries every
    count.
    """
    kept, order = [], sorted(short, key=lambda block_text: block_text != first)
    for block in order:
        text_line = _left_line(block, lines[block], handle_for)
        cost = len(text_line) + (1 if kept else 0)
        if cost > room:
            continue
        kept.append(block)
        room -= cost
    collected = [_left_line(block, lines[block], handle_for)
           for block in short if block in kept]
    return ["\n".join(collected)] if collected else []


def _rooms_with_left_out(room: int, blocks: tuple, lines: dict,
                         handle_for) -> dict:
    """`_block_rooms`, with the room those "raise the budget" lines need
    taken out of the share first.

    Two or three passes, not one: which blocks are left out decides how much
    those lines cost, and that cost decides which blocks are left out. It
    settles quickly, because giving a block less can only ever leave more
    blocks out, and the loop stops as soon as the same set comes back twice.
    """
    given = _block_rooms(room, blocks, lines, lambda byte_block: handle_for(byte_block)(0))
    for _ in range(3):
        short = tuple(block for block, _h, _p in blocks if not given[block])
        if not short:
            break
        cost = sum(len(_left_line(block_text, lines[block_text], handle_for)) + 1
                   for block_text in short) + 1
        fresh = _block_rooms(max(room - cost, 0), blocks, lines,
                             lambda block: handle_for(block)(0))
        again = tuple(block for block, _h, _p in blocks if not fresh[block])
        given = fresh
        if again == short:
            break
    return given


# What one `reaches` or `unreached` answer may take, in characters. The same
# ceiling `ask()`, `context` and `affected` print at, so an answer read off
# the command line and the same answer read off the MCP tool are one answer
# at one size.
REACHES_BUDGET = 12000
UNREACHED_BUDGET = 12000


def reaches_answer(map_path: str, symbol_name: str,
                   limit: int = REACHES_BUDGET) -> str:
    """Which scenarios and routes reach one name, from the graph in the map.

    `graph.reaches` does the walk and this cuts it, with the same first line,
    floor shares, tails and handles every other graph answer here has. The
    handle kind is `more:rch:<block>:<name>:<offset>`: the block and the name
    are in it, the walk is run again over the map on disk, and nothing is
    stored between the two calls.
    """
    named = (symbol_name or "").strip()
    if not named:
        return "reaches needs a name"
    outcome = reaches(load_map(os.path.dirname(map_path) or "."), named)
    heading = reaches_summary(outcome, limit)
    if len(heading) > limit:
        # `limit` is a ceiling here as it is everywhere else in this module,
        # and this line is the smallest thing the answer has to say.
        return ""
    field = _encode(named)

    def handle_for(block: str):
        return lambda received: f"more:rch:{block}:{field}:{received}"

    lines = {block: reaches_lines(outcome, block) for block in REACHES_NAMES}
    return _graph_answer(heading, REACHES_BLOCKS, lines, handle_for, limit)


def unreached_answer(map_path: str, map_rows: int = UNREACHED_LIMIT,
                     limit: int = UNREACHED_BUDGET) -> str:
    """The product this map's steps never reach, ranked, from the same walk.

    `rows` is how many definitions are ranked and printed and `limit` how
    many characters the answer may take. Two ceilings because they answer
    two different questions: a reader who wants the whole tail raises `rows`,
    and a caller with a small budget lowers `limit` and follows the
    `more:unr:<block>:<rows>:<offset>` handle the tail carries.
    """
    map_doc = load_map(os.path.dirname(map_path) or ".")
    outcome = unreached(map_doc, map_rows)
    heading = unreached_summary(outcome)
    if len(heading) > limit:
        return ""
    walked = outcome["limit"]

    def handle_for(block: str):
        return lambda received: f"more:unr:{block}:{walked}:{received}"

    lines = {block: unreached_lines(outcome, block) for block in UNREACHED_NAMES}
    return _graph_answer(heading, UNREACHED_BLOCKS, lines, handle_for, limit)


# What one `path` answer may take, in characters.
# What one `path` or `range` answer may take, in characters.
# What one `path`, `range`, `dead` or `hot` answer may take, in characters.
# The same ceiling `ask()`, `context` and `affected` print at: an answer read
# off the command line and the same answer read off the MCP tool land in the
# same conversation and are paid for again on every turn after.
GRAPH_BUDGET = 12000


def _graph_answer(heading: str, blocks: tuple, lines: dict, handle_for,
                  limit: int) -> str:
    """One graph answer, cut, or nothing at all when its first line overruns.

    `limit` is a ceiling here as it is for `ask()` and `context`, and the
    first line is the smallest thing these tools have to say. Under it there
    is no answer, not a first line that overruns.
    """
    if len(heading) > limit:
        return ""
    kept = tuple(map_entry for map_entry in blocks if lines[map_entry[0]])
    return _blocked_answer(heading, kept, lines, handle_for, limit)


def _with_heads(outcome: dict, blocks: tuple, head_for) -> tuple:
    """`(name, head, percentage)` per block, with each head composed from the
    result: a `range` head names the site it is about and a `path` head the
    hop its rows stopped at, so the head is not a constant the way
    `affected`'s are."""
    return tuple((symbol_name, head_for(outcome, symbol_name), pct) for symbol_name, pct in blocks)


def path_answer(map_path: str, first_item: str, block_text: str, depth: int = DEFAULT_DEPTH,
                limit: int = GRAPH_BUDGET) -> str:
    """The shortest call chain from `a` to `b`, from the graph in the map.

    `graph.path` walks it and this cuts it, by the rules every other answer
    here is cut by: whole rows, a floor share per block, a tail with a
    `more:pth:` handle under a block that did not fit.

    Two blocks, and only one of them ever holds a row: a walk that arrived
    prints its chain, and a walk that did not prints the names it reached at
    the last hop it managed, so "no path" says how far it got rather than
    only that it failed.
    """
    outcome = path(load_map(os.path.dirname(map_path) or "."), first_item, block_text, depth)
    heading = path_summary(outcome, limit)
    fields = (_encode(first_item), _encode(block_text), outcome["depth"])

    def handle_for(block: str):
        return lambda received: (f"more:pth:{block}:{fields[0]}:{fields[1]}:"
                            f"{fields[2]}:{received}")

    lines = {block: path_lines(outcome, block) for block in PATH_NAMES}
    return _graph_answer(heading, _with_heads(outcome, PATH_BLOCKS, path_head),
                         lines, handle_for, limit)


def range_answer(map_path: str, symbol_name: str,
                 limit: int = GRAPH_BUDGET) -> str:
    """Every home of one name, the shortest one's text, and the lines an
    editor anchors on.

    `graph.symbol_range` looks it up and this cuts it. The text block is the
    one that grows without bound, and it is the one a `more:rng:` handle
    continues: a definition of four hundred lines comes back as the head, as
    much of the body as the budget holds, and a handle for the rest, which is
    the same contract `at` has.
    """
    outcome = symbol_range(load_map(os.path.dirname(map_path) or "."), symbol_name)
    heading = range_summary(outcome, limit)
    field = _encode(symbol_name)

    def handle_for(block: str):
        return lambda received: f"more:rng:{block}:{field}:{received}"

    lines = {block: range_lines(outcome, block) for block in RANGE_NAMES}
    return _graph_answer(heading, _with_heads(outcome, RANGE_BLOCKS, range_head),
                         lines, handle_for, limit)


def dead_answer(map_path: str, limit_rows: int = DEAD_LIMIT,
                limit: int = GRAPH_BUDGET) -> str:
    """The definitions no `calls` row lands on, grouped by file.

    `limit_rows` is how many files the answer holds and `limit` how many
    characters it may take: the first is the question's own narrowing, the
    second the ceiling every answer here is printed at. A file cut by the
    budget rather than by the limit is behind a `more:dead:` handle.
    """
    outcome = dead(load_map(os.path.dirname(map_path) or "."), limit_rows)
    heading = dead_summary(outcome, limit)

    def handle_for(block: str):
        return lambda received: f"more:dead:{block}:{outcome['limit']}:{received}"

    lines = {block: dead_lines(outcome, block) for block in DEAD_NAMES}
    return _graph_answer(heading, _with_heads(outcome, DEAD_BLOCKS, dead_head),
                         lines, handle_for, limit)


def hot_answer(map_path: str, limit_rows: int = HOT_LIMIT,
               limit: int = GRAPH_BUDGET) -> str:
    """The ranked definitions weighted by how often their file changes."""
    outcome = hot(load_map(os.path.dirname(map_path) or "."), limit_rows)
    heading = hot_summary(outcome, limit)

    def handle_for(block: str):
        return lambda received: f"more:hot:{block}:{outcome['limit']}:{received}"

    lines = {block: hot_lines(outcome, block) for block in HOT_NAMES}
    return _graph_answer(heading, _with_heads(outcome, HOT_BLOCKS, hot_head),
                         lines, handle_for, limit)


# How to ask one graph answer again, from a handle's own fields: the walk or
# the lookup is done over the map on disk rather than remembered, which is
# what makes a handle survive a rebuild honestly. Each returns
# `(result, the fields the next handle repeats, what to call the question in
# a complaint)`, or a string, which is a stale handle and the answer.


def _pth_again(map_doc: dict, fields: list):
    """One `path` question again: two names and a depth."""
    asked = []
    for field in fields[1:3]:
        try:
            asked.append(_decode(field))
        except ValueError as exc:
            return _stale(f"{field!r} is not a name this wrote: {exc}")
    try:
        depth = int(fields[3])
    except ValueError:
        return _stale(f"{fields[3]!r} is not a depth")
    outcome = path(map_doc, asked[0], asked[1], depth)
    return (outcome, f"{fields[1]}:{fields[2]}:{outcome['depth']}",
            f"{asked[0]} to {asked[1]}")


def _rng_again(map_doc: dict, fields: list):
    """One `range` question again: a name."""
    try:
        symbol_name = _decode(fields[1])
    except ValueError as exc:
        return _stale(f"{fields[1]!r} is not a name this wrote: {exc}")
    return symbol_range(map_doc, symbol_name), fields[1], symbol_name


def _rows_again(map_doc: dict, fields: list, call):
    """One `dead` or `hot` question again: how many rows were asked for."""
    try:
        map_rows = int(fields[1])
    except ValueError:
        return _stale(f"{fields[1]!r} is not a limit")
    if map_rows < 1:
        return _stale("a limit starts at 1")
    outcome = call(map_doc, map_rows)
    return outcome, str(outcome["limit"]), f"the top {outcome['limit']}"


def _dead_again(map_doc: dict, fields: list):
    """One `dead` question again."""
    return _rows_again(map_doc, fields, dead)


def _hot_again(map_doc: dict, fields: list):
    """One `hot` question again."""
    return _rows_again(map_doc, fields, hot)


def _rch_again(map_doc: dict, fields: list):
    """One `reaches` question again: the name the handle carries."""
    try:
        named = _decode(fields[1])
    except ValueError as exc:
        return _stale(f"{fields[1]!r} is not a name this wrote: {exc}")
    return reaches(map_doc, named), fields[1], repr(named)


def _unr_again(map_doc: dict, fields: list):
    """One `unreached` question again. The middle field is how many
    definitions were ranked, not a character budget: the offset counts rows
    of that list, so continuing it needs the list it counted."""
    try:
        map_rows = int(fields[1])
    except ValueError:
        return _stale(f"{fields[1]!r} is not a row count")
    if map_rows < 1:
        return _stale("a row count cannot be below one")
    return unreached(map_doc, map_rows), str(map_rows), None


# The graph answers a `more:` handle can continue, and everything continuing
# one needs: how many fields its handle carries after the kind, the blocks it
# prints, the head of one block, its rows, and how to ask the question again.
# `more()` reads the widths off this, so an answer is here or it is nowhere.
_GRAPH_MORE = {
    "pth": (5, PATH_NAMES, path_head, path_lines, _pth_again),
    "rch": (3, REACHES_NAMES, lambda _r, block: REACHES_HEADS[block],
            reaches_lines, _rch_again),
    "unr": (3, UNREACHED_NAMES, lambda _r, block: UNREACHED_HEADS[block],
            unreached_lines, _unr_again),
    "rng": (3, RANGE_NAMES, range_head, range_lines, _rng_again),
    "dead": (3, DEAD_NAMES, dead_head, dead_lines, _dead_again),
    "hot": (3, HOT_NAMES, hot_head, hot_lines, _hot_again),
}

# What a block of one of those is called when a handle names one that is not
# there. The kind's own spelling reads as an error message for `pth`, which
# is what the flag is called; `rch` and `unr` are abbreviations of words a
# reader knows, so they are said in full.
_GRAPH_MORE_NOUN = {"rch": "reaches", "unr": "unreached"}


def _graph_more(map_path: str, kind: str, fields: list, offset: int,
                limit: int) -> str:
    """One block of a graph answer, from the line `offset` counts to.

    Nothing is stored between the call that printed the handle and this one:
    the question is in the handle's own fields, the graph is whatever the map
    on disk now holds, and the block is composed again from the same
    functions at this call's own budget. A block the rebuild shortened comes
    back as a stale handle instead of a slice of some other list.
    """
    _width, names, head_for, lines_for, again = _GRAPH_MORE[kind]
    block = fields[0]
    if block not in names:
        return _stale(f"{block!r} is not a {_GRAPH_MORE_NOUN.get(kind, kind)} "
                      "block; they are " + ", ".join(names))
    asked = again(load_map(os.path.dirname(map_path) or "."), fields)
    if isinstance(asked, str):
        return asked
    outcome, remainder, asked_for = asked
    lines = lines_for(outcome, block)
    if offset >= len(lines):
        # `asked_for` is None where the question has no subject to name: an
        # `unreached` answer is about the whole map rather than about a name.
        about = f" for {asked_for}" if asked_for else ""
        return _stale(f"the {block} block{about} is "
                      f"{len(lines)} line{'' if len(lines) == 1 else 's'} "
                      f"long, and this handle asks for line {offset + 1} "
                      "of it")
    def handle_at(received: int) -> str:
        return f"more:{kind}:{block}:{remainder}:{received}"

    heading = head_for(outcome, block)
    chunk, reached = _block_chunk(heading, lines[offset:], limit, handle_at,
                                  offset)
    if reached == offset:
        return _cut_row(heading, lines[offset], limit, handle_at, offset,
                        total=len(lines)) or chunk
    return chunk
