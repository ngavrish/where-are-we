import collections
import hashlib
import json
import math
import os
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from itertools import accumulate
from typing import NamedTuple, Protocol

from where_are_we import source
from where_are_we._mapper import rank as _rank_graph
from where_are_we._mapper.declare import find_text
from where_are_we._mapper.handles import _cut_row, _encode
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
from where_are_we.model import (
    AskLogRow,
    LinesByFile,
    MapDocument,
    QueryDocument,
    Span,
    findall_texts,
    group_text,
)

RANK_LIMIT = _rank_graph.TOP

RESERVE_TAIL = 96
RESERVE_DEFINED = 32
RESERVE_CONTEXT = 48

HANDLE_PREFIX = "more:"
_SLUG_BAD = re.compile(r"[^a-z0-9_]+")

LOG_ANSWERS = os.environ.get("WAWE_ASK_LOG") != "0"

_ROW_PATH = re.compile(r"^- `([^`]*/)([^`/]+)`(.*)$")
_DEF_ROW = re.compile(r"^- `([^`]+)`")


type _Block = tuple[str, list[str]]
type _Scored = tuple[float, str, list[str]]
type _DeclaredSite = tuple[str, int, int | None, str, str]
type _GraphBlocks = tuple[tuple[str, str, int], ...]
type _HandleAt = Callable[[int], str]
type _HandleFor = Callable[[str], _HandleAt]


class _TailFor(Protocol):
    def __call__(self, dropped: int, received: int, *, handles: bool) -> str: ...


class _Scope(NamedTuple):
    root: str
    homes: dict[str, list[str]]
    files: list[str]
    field: str


SYNONYMS: dict[str, list[str]] = {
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

_user_synonyms: dict[str, Sequence[str]] = {}


MIN_FIELD_TAIL = 3
MIN_RUN_LENGTH = 2
MIN_STEMMED_LENGTH = 5
MIN_STEM_LENGTH = 3


def set_synonyms(mapping: Mapping[str, Sequence[str]] | None) -> None:
    _user_synonyms.clear()
    _user_synonyms.update(mapping or {})


def _groups() -> list[list[str]]:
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


def _expand(terms: list[str]) -> list[str]:
    groups = _groups()
    collected = list(terms)
    visited = set(collected)

    def add(word: str) -> None:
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
    return _SLUG_BAD.sub("-", (content or "").lower()).strip("-") or "-"


SLUG_HEAD_MAX = 24


def _cut_slug(slug: str, cap: int) -> str:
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
    content = heading.lstrip("#").strip()
    digest = hashlib.blake2s(content.encode("utf-8"), digest_size=2).hexdigest()
    return f"{_cut_slug(_slug(content), SLUG_HEAD_MAX)}-{digest}"


def _decode(field: str) -> str:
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


def fit_indices(lines: list[str], budget: int, cost: Callable[[str], int] = len,
                sep: int = 1) -> list[int]:
    kept: list[int] = []
    used = 0
    for index, text_line in enumerate(lines):
        candidate = cost(text_line)
        if used + candidate + sep > budget:
            continue
        kept.append(index)
        used += candidate + sep
    return kept


def fit_lines(lines: list[str], budget: int, cost: Callable[[str], int] = len,
              sep: int = 1) -> tuple[list[str], int]:
    kept = fit_indices(lines, budget, cost, sep)
    return [lines[index] for index in kept], len(lines) - len(kept)


def _first_gap(total: int, kept: list[int]) -> int:
    have = set(kept)
    for index in range(total):
        if index not in have:
            return index
    return total


def _group_dirs(map_rows: list[str]) -> list[str]:
    collected: list[str] = []
    index = 0
    while index < len(map_rows):
        match = _ROW_PATH.match(map_rows[index])
        if not match:
            collected.append(map_rows[index])
            index += 1
            continue
        dir_name = group_text(match, 1)
        run = [match]
        inner_index = index + 1
        while inner_index < len(map_rows):
            number = _ROW_PATH.match(map_rows[inner_index])
            if not number or group_text(number, 1) != dir_name:
                break
            run.append(number)
            inner_index += 1
        if len(run) < MIN_RUN_LENGTH:
            collected.append(map_rows[index])
            index += 1
            continue
        collected.append(f"- `{dir_name}`")
        collected += [f"  - `{group_text(outcome, 2)}`{group_text(outcome, 3)}" for outcome in run]
        index = inner_index
    return collected


_ROW_SPLIT = re.compile(r"[^A-Za-z0-9_@.+/:~-]+")
_LINE_SUFFIX = re.compile(r":\d+(?:-(?:\d+|\?))?$")


def _row_paths(map_row: str) -> list[str]:
    collected: list[str] = []
    for piece in _ROW_SPLIT.split(map_row):
        token = _LINE_SUFFIX.sub("", piece).rstrip(".,;:")
        for form in (token, token.split(":", 1)[0]):
            if form and form not in collected and ("/" in form or "." in form):
                collected.append(form)
    return collected


def _load_document(path: str) -> QueryDocument:
    with open(path, encoding="utf-8") as handle:
        loaded: QueryDocument = json.load(handle)
    if not loaded:
        return {}
    if isinstance(loaded, dict):
        return loaded
    raise ValueError(f"{path} does not hold a map object")


def _scope(map_path: str, files: Sequence[str]) -> _Scope | None:
    if not files:
        return None
    path = os.path.join(os.path.dirname(map_path) or ".", "framework_map.json")
    root = ""
    homes: dict[str, list[str]] = {}
    try:
        payload = _load_document(path)
        root = payload.get("repo") or ""
        for full in source.paths(payload):
            rel = _rank_graph.relative(full, root)
            homes.setdefault(rel.rsplit("/", 1)[-1], []).append(rel)
    except (OSError, ValueError):
        pass
    return _Scope(root, homes, list(files), _encode(",".join(files)))


def _scope_field(scope: _Scope | None) -> str:
    return scope.field if scope else ""


def _scope_from_field(map_path: str, field: str) -> _Scope | None:
    files = [piece for piece in _decode(field).split(",") if piece]
    return _scope(map_path, files)


def _in_scope(map_row: str, scope: _Scope) -> bool:
    root, homes, wanted = scope.root, scope.homes, scope.files
    for token in _row_paths(map_row):
        if _rank_graph.matches(token, root, wanted):
            return True
        if "/" in token:
            continue
        for candidate in homes.get(token, ()):
            if _rank_graph.matches(candidate, root, wanted):
                return True
    return False


def _files_first(map_rows: list[str], scope: _Scope | None) -> list[str]:
    if not scope:
        return map_rows
    first: list[str] = []
    remainder: list[str] = []
    for map_row in map_rows:
        (first if _in_scope(map_row, scope) else remainder).append(map_row)
    return first + remainder


def _defined_here(exact: list[str], room: int, words: str = "",
                  base: int = 0, sfield: str = "") -> tuple[str, int]:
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
    if body_lines <= 1 and not tail:
        return "", reached
    return block, reached


_BM25_K1 = 1.5
_BM25_B = 0.75


def _descending_rounded_score(scored_block: _Scored) -> float:
    return -round(scored_block[0], 2)


def _innermost_order(site_row: _DeclaredSite) -> tuple[int, int | None, str, str]:
    return (-site_row[1], site_row[2], site_row[4], site_row[0])


def _rank(blocks: list[_Block], terms: Sequence[str],
          half: Collection[str] = ()) -> list[_Scored]:
    docs: list[tuple[str, list[str], collections.Counter[str], int]] = []
    for heading, body_text in blocks:
        words = findall_texts(r"[a-z][a-z_]{1,}",
                           (heading + "\n" + "\n".join(body_text)).lower())
        docs.append((heading, body_text, collections.Counter(words), len(words)))
    number = len(docs)
    if not number:
        return []
    visited: collections.Counter[str] = collections.Counter()
    for _, _, term_freq, _ in docs:
        visited.update(term_freq.keys())
    avgdl = sum(doc_length for _, _, _, doc_length in docs) / number or 1.0
    collected: list[_Scored] = []
    for heading, body_text, term_freq, doc_length in docs:
        score = 0.0
        for token_text in terms:
            file_path = term_freq.get(token_text, 0)
            if not file_path:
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
        if any(token_text in heading.lower() for token_text in terms):
            score *= 1.6
        collected.append((score, heading, body_text))
    collected.sort(key=_descending_rounded_score)
    return collected


def _blocks(content: str) -> list[_Block]:
    blocks: list[_Block] = []
    heading = ""
    body_text: list[str] = []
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


def map_heads(map_path: str) -> list[str]:
    return [heading.strip() for heading, _ in _blocks(map_text(map_path)) if heading.startswith("## ")]


def _split_rows(body_text: list[str], terms: list[str]) -> tuple[list[str], int]:
    matching, other = _rows_by_match(body_text, terms)
    return matching, len(other)


def is_row(text_line: str) -> bool:
    return bool(text_line.strip()) and not text_line.startswith("**")


def _rows_by_match(body_text: list[str], terms: list[str]) -> tuple[list[str], list[str]]:
    matching: list[str] = []
    other: list[str] = []
    for text_line in body_text:
        if not is_row(text_line):
            continue
        if any(token_text in text_line.lower() for token_text in terms):
            matching.append(text_line)
        else:
            other.append(text_line)
    return matching, other


def _definitions_block(map_path: str, terms: list[str], room: int,
                       extra: list[str] | None = None, words: str = "",
                       *, scope: _Scope | None = None) -> str:
    exact = definitions_for(map_path, terms, extra)
    if not exact:
        return ""
    return _defined_here(_files_first(exact, scope), room, words, 0,
                         _scope_field(scope))[0]


def _tail_line(dropped: int, unmatched: int, sec: str, words: str,
               offset: int, *, kind: str = "rows", sfield: str = "") -> str:
    tail = f":{sfield}" if sfield else ""
    pieces: list[str] = []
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


def _rows_chunk(heading: str, map_rows: list[str], unmatched: int, room: int,
                sec: str = "", *, words: str = "", base: int = 0,
                kind: str = "rows", sfield: str = "") -> tuple[str, bool, int, bool]:
    def tail_for(dropped: int, received: int, *, handles: bool) -> str:
        return _tail_line(dropped, unmatched, sec if handles else "",
                          words if handles else "", received, kind=kind,
                          sfield=sfield if handles else "")

    chunk, reached, lines, tail = _fit_chunk(heading, map_rows, room, RESERVE_TAIL,
                                             tail_for, render=_group_dirs, base=base)
    if not lines:
        return "", False, base, True
    handed = reached >= base + len(map_rows) or f"more:{kind}:" in tail
    if lines == 1 and not tail:
        return "", True, reached, handed
    return chunk, True, reached, handed


def _fit_chunk(heading: str, map_rows: list[str], room: int, reserve: int,
               tail_for: _TailFor,
               *, render: Callable[[list[str]], list[str]] | None = None,
               base: int = 0) -> tuple[str, int, int, str]:
    budget = room - reserve
    if budget <= len(heading):
        return "", base, 0, ""

    def build(give: int, *, handles: bool) -> tuple[str, int, int, str]:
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
            break
        plain = build(give, handles=False)[3]
        give = min(most, max(give + len(chunk) - room,
                             len(tail) - len(plain)))
        chunk, reached, lines, tail = build(give, handles=True)
    if len(chunk) > room:
        chunk, reached, lines, tail = build(0, handles=False)
    return chunk, reached, lines, tail


def _section_answer(heading: str, body_text: list[str], terms: list[str], room: int,
                    words: str = "", *, scope: _Scope | None = None) -> tuple[str, bool, bool]:
    matching, unmatched = _split_rows(body_text, terms)
    matching = _files_first(matching, scope)
    chunk, attempted, _reached, handed = _rows_chunk(
        heading, matching, unmatched, room,
        _head_slug(heading) if words else "", words=_encode(words) if words else "",
        kind="rows", sfield=_scope_field(scope))
    return chunk, attempted, handed


def callers(map_json_path: str, symbol_name: str) -> list[str]:
    map_doc = _call_graphs(map_json_path)
    return sorted(_calling_keys(map_doc, _bare(symbol_name)))


def _bare(symbol_name: str) -> str:
    symbol_name = (symbol_name or "").strip()
    return symbol_name.removesuffix("(")


def _call_graphs(map_json_path: str) -> QueryDocument:
    try:
        return _load_document(map_json_path)
    except (OSError, ValueError):
        return {}


def _calling_keys(map_doc: QueryDocument, target: str) -> set[str]:
    collected: set[str] = set()
    for lookup_key, calls in (map_doc.get("call_graph_files") or {}).items():
        for candidate in calls:
            if candidate.split(" (", 1)[0] == target:
                collected.add(lookup_key)
                break
    for lookup_key, calls in (map_doc.get("call_graph") or {}).items():
        if target in calls:
            collected.add(lookup_key)
    return collected


def _call_tables(map_doc: QueryDocument) -> tuple[LinesByFile, LinesByFile]:
    return map_doc.get("call_graph_files") or {}, map_doc.get("call_graph") or {}


def _keys_named(map_doc: QueryDocument, target: str) -> list[str]:
    collected: set[str] = set()
    for graph in _call_tables(map_doc):
        for lookup_key in graph:
            if lookup_key.rsplit(":", 1)[-1] == target:
                collected.add(lookup_key)
    return sorted(collected)


def callees(map_json_path: str, symbol_name: str) -> list[str]:
    map_doc = _call_graphs(map_json_path)
    target = _bare(symbol_name)
    collected: set[str] = set()
    for graph in _call_tables(map_doc):
        for lookup_key, calls in graph.items():
            if lookup_key.rsplit(":", 1)[-1] == target:
                collected.update(calls)
    qualified = {candidate.split(" (", 1)[0] for candidate in collected if " (" in candidate}
    return sorted(char_item for char_item in collected if " (" in char_item or char_item not in qualified)


def callees_line(map_json_path: str, symbol_name: str) -> str:
    hits = callees(map_json_path, symbol_name)
    if not hits:
        return f"{symbol_name} calls nothing in the map"
    return f"{symbol_name}: " + ", ".join(hits)


IMPACT_CAP = 200
IMPACT_MAX_DEPTH = 6
NOTE_KEYS = 5

MAP_CALL_GRAPH_KEYS = 60
MAP_STEP_GRAPH_KEYS = 120


def _impact_caveat(target: str, depth: int, *, how: bool = False) -> str:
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


def _resolutions(map_doc: QueryDocument) -> dict[tuple[str, str], set[str]]:
    xrefs = map_doc.get("xrefs")
    if not xrefs:
        return {}
    collected: dict[tuple[str, str], set[str]] = {}
    for map_row in xrefs:
        if map_row.get("edge") != "calls":
            continue
        called = map_row.get("object")
        resolution = map_row.get("resolution")
        if called is None or resolution is None:
            continue
        rel, _, func = str(map_row.get("subject") or "").rpartition(":")
        lookup_key = f"{os.path.basename(rel)}:{func}"
        collected.setdefault((lookup_key, called), set()).add(resolution)
    return collected


STEP_GRAPH_HOW = "step_graph"


def impact(map_json_path: str, symbol_name: str, depth: int = 3) -> str:
    target = _bare(symbol_name)
    if not isinstance(depth, int) or isinstance(depth, bool) \
            or depth < 1 or depth > IMPACT_MAX_DEPTH:
        return f"depth must be a whole number from 1 to {IMPACT_MAX_DEPTH}, not {depth!r}"
    if not target:
        return "impact needs a name to walk back from"
    map_doc = _call_graphs(map_json_path)
    how_by_edge = _resolutions(map_doc)
    how_by_hop: list[dict[str, set[str]]] = []
    has_rows = bool(map_doc.get("xrefs"))
    caveat = _impact_caveat(target, depth, how=has_rows)

    hops: list[list[str]] = []
    notes: list[tuple[str, list[str]]] = []
    gave: dict[str, set[str]] = {}
    seen_keys = set(_keys_named(map_doc, target))
    seen_names = {target}
    frontier = [target]
    for _hop in range(depth):
        if not frontier:
            break
        matches: set[str] = set()
        by_name: dict[str, set[str]] = {}
        for number in frontier:
            defining = _keys_named(map_doc, number)
            if len(defining) > 1 and number not in [first_item[0] for first_item in notes]:
                notes.append((number, defining))
            by_name[number] = _calling_keys(map_doc, number)
            matches |= by_name[number]
        fresh = sorted(matches - seen_keys)
        if not fresh:
            break
        for number, calling in by_name.items():
            gave.setdefault(number, set()).update(calling & set(fresh))
        seen_keys.update(fresh)
        hops.append(fresh)
        this_hop: dict[str, set[str]] = {}
        for number, calling in by_name.items():
            for lookup_key in calling & set(fresh):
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

    lines = [caveat]
    left: list[str] = []
    room = IMPACT_CAP
    printed: set[str] = set()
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
            continue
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
    json_path = os.path.join(os.path.dirname(map_path) or ".",
                              "framework_map.json")
    terms: list[str] = []
    visited: set[str] = set()
    for word in findall_texts(r"[^\s,]+", words):
        if len(word) > 1 and word not in visited:
            visited.add(word)
            terms.append(word)
    collected: list[str] = []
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


def _also_matched(def_block: str, section_chunks: list[str], terms: list[str],
                  candidates: list[str]) -> str:
    if not candidates:
        return ""
    extra: list[str] = []
    visited: set[str] = set()

    def credit(low: str) -> None:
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
            name_low = group_text(match, 1).lower()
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
    for form in _note_forms(words, offset, unshown=unshown, sfield=sfield):
        if len(form) + 2 <= room:
            return form
    return ""


def _note_forms(words: str, offset: int, *, unshown: bool = True,
                sfield: str = "") -> list[str]:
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


_KEPT_KINDS = frozenset(("defs",))


def _handle_kinds(blocks: list[str]) -> set[str]:
    return set(findall_texts(_HANDLE_KIND, "\n\n".join(blocks))) & _KEPT_KINDS


def _assemble(map_path: str, terms: list[str], expanded: list[str], candidates: list[str],
              words: str, *, scored: list[_Scored], room: int, hold: int,
              scope: _Scope | None = None
              ) -> tuple[list[str], str, list[str], bool, str, bool]:
    collected: list[str] = []
    section_chunks: list[str] = []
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
        if (not attempted or not handed) and first_unshown == len(scored):
            first_unshown = index
        if chunk:
            collected.append(chunk)
            section_chunks.append(chunk)
            room -= len(chunk) + 2
    room = min(room + hold + 2, start) if hold else room
    note = ""
    if first_unshown < len(scored):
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


def ask(map_path: str, words: str, limit: int = 12000, files: Sequence[str] = ()) -> str:
    try:
        content = map_text(map_path)
    except OSError as exc:
        return f"no map at {map_path}: {exc}"

    terms = [word.lower() for word in findall_texts(r"[^\s,]+", words) if len(word) > 1]
    if not terms:
        return "ask what?"
    expanded = _expand(terms)
    half = set(expanded) - set(terms)
    candidates = list(dict.fromkeys((token_text for token_text in expanded if token_text not in terms), True))
    note_room = len(f"(also matched: {', '.join(candidates)})") + 2 if candidates else 0
    scope = _scope(map_path, files)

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
        looked = ""
        try:
            counts = _load_document(os.path.join(os.path.dirname(map_path) or ".",
                                                 "framework_map.json")).get("indexed") or {}
            if counts:
                looked = (" indexed: "
                          + ", ".join(f"{where} {number} files"
                                      for where, number in sorted(counts.items())))
        except (OSError, ValueError):
            pass
        return f"no match for {words!r}.{looked}"

    scored.sort(key=_descending_rounded_score)
    room = limit - note_room
    arguments = (map_path, terms, expanded, candidates, words)
    built = _assemble(*arguments, scored=scored, room=room, hold=0, scope=scope)
    if built[3] and "more:sections:" not in built[4]:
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
    return f"no such handle in this map: {reason}"


def _handle_words(field: str) -> tuple[str, list[str], list[str], list[str]]:
    words = _decode(field)
    terms = [word.lower() for word in findall_texts(r"[^\s,]+", words) if len(word) > 1]
    if not terms:
        return words, [], [], []
    expanded = _expand(terms)
    candidates = [token_text for token_text in expanded if token_text not in terms]
    return words, terms, expanded, candidates


def _ranked(map_path: str, expanded: list[str], terms: list[str]) -> list[_Scored]:
    content = map_text(map_path)
    blocks = [(heading, block_text) for heading, block_text in _blocks(content) if heading.strip() != "## Defined here"]
    scored = _rank(blocks, expanded, set(expanded) - set(terms))
    scored.sort(key=_descending_rounded_score)
    return scored


class _StaleHandle(Exception):
    ...


class _Handle(NamedTuple):
    kind: str
    fields: list[str]
    sfield: str
    scope: _Scope | None
    offset: int


def _parse_handle(map_path: str, handle: str) -> _Handle:
    handle = (handle or "").strip()
    if not handle.startswith(HANDLE_PREFIX):
        raise _StaleHandle(f"{handle!r} is not a handle; they start with 'more:'")
    pieces = handle[len(HANDLE_PREFIX):].split(":")
    kind = pieces[0] if pieces else ""
    fields = pieces[1:]
    widths: dict[str, int] = {"rows": 3, "unmatched": 3, "defs": 2, "sections": 2, "find": 2,
              "at": 2, "ctx": 3, "aff": 4}
    widths.update({graph_name: graph_kind.width
                   for graph_name, graph_kind in _GRAPH_MORE.items()})
    scoped = ("rows", "unmatched", "defs", "sections")
    if kind not in widths:
        raise _StaleHandle(f"{kind!r} is not one of " + ", ".join(widths))
    sfield = ""
    if kind in scoped and len(fields) == widths[kind] + 1:
        sfield, fields = fields[-1], fields[:-1]
    if len(fields) != widths[kind]:
        want = (f"{widths[kind]} fields after the kind, or {widths[kind] + 1} "
                f"with a scope," if kind in scoped
                else f"{widths[kind]} fields after the kind,")
        raise _StaleHandle(f"a more:{kind} handle has {want} this one has "
                           f"{len(fields) + (1 if sfield else 0)}")
    try:
        scope = _scope_from_field(map_path, sfield) if sfield else None
    except ValueError as exc:
        raise _StaleHandle(f"{sfield!r} is not a file list this wrote: {exc}") from exc
    try:
        offset = int(fields[-1])
    except ValueError as exc:
        raise _StaleHandle(f"{fields[-1]!r} is not an offset") from exc
    if offset < 0:
        raise _StaleHandle("an offset cannot be negative")
    return _Handle(kind, fields, sfield, scope, offset)


def _more_at(map_path: str, parsed: _Handle, limit: int) -> str:
    try:
        place = _decode(parsed.fields[0])
    except ValueError as exc:
        raise _StaleHandle(f"{parsed.fields[0]!r} is not a place this wrote: {exc}") from exc
    return definition_at(map_path, place, limit, parsed.offset)


def _more_context(map_path: str, parsed: _Handle, limit: int) -> str:
    fields, offset = parsed.fields, parsed.offset
    block = fields[0]
    if block not in CONTEXT_NAMES:
        raise _StaleHandle(f"{block!r} is not a context block; they are "
                           + ", ".join(CONTEXT_NAMES))
    try:
        named = _decode(fields[1])
    except ValueError as exc:
        raise _StaleHandle(f"{fields[1]!r} is not a name this wrote: {exc}") from exc
    lines = _context_lines(map_path, block, named, limit)
    if offset >= len(lines):
        raise _StaleHandle(f"the {block} block for {named!r} is {len(lines)} "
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


def _more_affected(map_path: str, parsed: _Handle, limit: int) -> str:
    fields, offset = parsed.fields, parsed.offset
    block = fields[0]
    if block not in AFFECTED_NAMES and block not in AFFECTED_FORMATS:
        raise _StaleHandle(f"{block!r} is not an affected block; they are "
                           + ", ".join(AFFECTED_NAMES + AFFECTED_FORMATS))
    try:
        named = [file_path for file_path in _decode(fields[1]).split(",") if file_path]
    except ValueError as exc:
        raise _StaleHandle(f"{fields[1]!r} is not a file list this wrote: {exc}") from exc
    try:
        walked = int(fields[2])
    except ValueError as exc:
        raise _StaleHandle(f"{fields[2]!r} is not a depth") from exc
    outcome = affected(load_map(os.path.dirname(map_path) or "."), named,
                       walked)
    lines = block_lines(outcome, block)
    if offset >= len(lines):
        raise _StaleHandle(f"the {block} block for {', '.join(named)} is "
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


def _more_find(map_path: str, parsed: _Handle, limit: int) -> str:
    try:
        phrase = _decode(parsed.fields[0])
    except ValueError as exc:
        raise _StaleHandle(f"{parsed.fields[0]!r} is not a phrase this wrote: {exc}") from exc
    return find_text(os.path.dirname(map_path) or ".", phrase, 40,
                     parsed.offset, room=limit)


def _more_defs(map_path: str, parsed: _Handle, words: str, terms: list[str],
               candidates: list[str], *, limit: int) -> str:
    offset, sfield = parsed.offset, parsed.sfield
    map_rows = _files_first(definitions_for(map_path, terms, candidates, cap=0),
                            parsed.scope)
    if offset >= len(map_rows):
        raise _StaleHandle(f"{len(map_rows)} names in this map hold {words!r}, "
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


def _more_sections(parsed: _Handle, scored: list[_Scored], words: str, expanded: list[str],
                   limit: int) -> str:
    offset, sfield = parsed.offset, parsed.sfield
    if offset >= len(scored):
        raise _StaleHandle(f"{len(scored)} sections mention {words!r}, and this "
                           f"handle asks for number {offset + 1}")
    hold = len(f"… more sections match; ask for something narrower, or "
               f"more:sections:{_encode(words)}:{len(scored)}"
               f"{':' + sfield if sfield else ''}") + 2
    collected: list[str] = []
    room = limit - hold
    reached = offset
    for index, (_hits, heading_text, block_text) in enumerate(scored[offset:], offset):
        chunk, attempted, handed = _section_answer(heading_text, block_text, expanded, room,
                                                   words, scope=parsed.scope)
        if not attempted:
            break
        if chunk and not handed and index > offset:
            break
        reached = index + 1
        if chunk:
            collected.append(chunk)
            room -= len(chunk) + 2
    if reached == offset:
        symbol_name = scored[offset][1].lstrip("#").strip()
        text_line = _skipped_line(symbol_name, offset, limit)
        if not text_line:
            return ""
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


def _more_rows(parsed: _Handle, scored: list[_Scored], words: str, expanded: list[str],
               limit: int) -> str:
    fields, kind, offset, sfield = parsed.fields, parsed.kind, parsed.offset, parsed.sfield
    scoped = f":{sfield}" if sfield else ""
    for _hits, heading_text, block_text in scored:
        if _head_slug(heading_text) != fields[0]:
            continue
        matching, other = _rows_by_match(block_text, expanded)
        map_rows = _files_first(matching if kind == "rows" else other, parsed.scope)
        what = "matching rows" if kind == "rows" else "rows that do not mention it"
        if offset >= len(map_rows):
            raise _StaleHandle(f"{heading_text.lstrip('#').strip()!r} has {len(map_rows)} "
                               f"{what} for {words!r}, and this handle asks for "
                               f"number {offset + 1}")
        chunk, _attempted, reached, _handed = _rows_chunk(
            heading_text, map_rows[offset:], 0, limit, fields[0], words=_encode(words), base=offset, kind=kind,
            sfield=sfield)
        if reached == offset:
            def rows_handle(fetched: int) -> str:
                return f"more:{kind}:{fields[0]}:{_encode(words)}:{fetched}{scoped}"

            return _cut_row(heading_text, map_rows[offset], limit, rows_handle,
                            offset, total=len(map_rows)) or chunk
        return chunk
    raise _StaleHandle(f"no section called {fields[0]!r} mentions {words!r}")


def _more_ranked(map_path: str, parsed: _Handle, limit: int) -> str:
    try:
        words, terms, expanded, candidates = _handle_words(parsed.fields[-2])
    except ValueError as exc:
        raise _StaleHandle(f"{parsed.fields[-2]!r} is not a question this wrote: {exc}") from exc
    if not terms:
        raise _StaleHandle(f"{words!r} holds no word to ask about")

    if parsed.kind == "defs":
        return _more_defs(map_path, parsed, words, terms, candidates, limit=limit)

    try:
        scored = _ranked(map_path, expanded, terms)
    except OSError as exc:
        return f"no map at {map_path}: {exc}"

    if parsed.kind == "sections":
        return _more_sections(parsed, scored, words, expanded, limit)
    return _more_rows(parsed, scored, words, expanded, limit)


def _continue_handle(map_path: str, parsed: _Handle, limit: int) -> str:
    kind = parsed.kind
    if kind == "at":
        return _more_at(map_path, parsed, limit)
    if kind == "ctx":
        return _more_context(map_path, parsed, limit)
    if kind == "aff":
        return _more_affected(map_path, parsed, limit)
    if kind in _GRAPH_MORE:
        return _graph_more(map_path, kind, parsed.fields, parsed.offset, limit)
    if kind == "find":
        return _more_find(map_path, parsed, limit)
    return _more_ranked(map_path, parsed, limit)


def more(map_path: str, handle: str, limit: int = 4000) -> str:
    try:
        return _continue_handle(map_path, _parse_handle(map_path, handle), limit)
    except _StaleHandle as exc:
        return _stale(str(exc))


LOG_NAME = ".wawe-ask.log"


def log_answer(out_dir: str, tool: str, words: str, answer: str, room: int) -> None:
    if not LOG_ANSWERS:
        return
    log_row: AskLogRow = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "tool": tool,
        "words": words,
        "chars": len(answer),
        "tokens": len(answer) // 4,
        "room": room,
    }
    try:
        with open(os.path.join(out_dir, LOG_NAME), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(log_row) + "\n")
    except OSError:
        pass


DEFINITIONS_CAP = 40


def definitions_for(map_path: str, terms: list[str],
                    extra: list[str] | None = None,
                    cap: int = DEFINITIONS_CAP) -> list[str]:
    path = os.path.join(os.path.dirname(map_path) or ".", "framework_map.json")
    try:
        defs = _load_document(path).get("definitions") or {}
    except (OSError, ValueError):
        return []
    extra = extra or []
    literal: list[str] = []
    expansion: list[str] = []
    for symbol_name, where in defs.items():
        map_row = f"- `{symbol_name}` — {where}"
        matches = _name_matches(symbol_name, terms, extra)
        if matches == "literal":
            literal.append(map_row)
        elif matches == "expansion":
            expansion.append(map_row)
    map_rows = sorted(literal) + sorted(expansion)
    return map_rows[:cap] if cap else map_rows


_definitions_for = definitions_for


def _name_matches(symbol_name: str, terms: list[str], extra: list[str]) -> str:
    low = symbol_name.lower()
    if terms and (all(item_text in low for item_text in terms) or any(text_item == low for text_item in terms)):
        return "literal"
    if any(token_text in low for token_text in extra):
        return "expansion"
    return ""


def _site(site: Span) -> str:
    end = site.get("end")
    return (f"{site.get('file')}:{site.get('start')}-"
            f"{end if end is not None else '?'} ({site.get('kind') or 'name'})")


def file_list(entry_value: str | list[str] | tuple[str, ...] | None,
              read_stdin: Callable[[], str] | None = None) -> list[str]:
    if entry_value is None:
        return []
    if isinstance(entry_value, (list, tuple)):
        given = [str(element) for element in entry_value]
    elif entry_value.strip() == "-":
        given = (read_stdin() if read_stdin else "").splitlines()
    else:
        given = [entry_value]
    collected: list[str] = []
    for chunk in given:
        for raw_part in findall_texts(r"[^,\n]+", chunk):
            piece = raw_part.strip()
            if piece and piece not in collected:
                collected.append(piece)
    return collected


def unknown_files(map_path: str, files: Sequence[str]) -> list[str]:
    scope = _scope(map_path, files)
    if not scope or not scope.homes:
        return []
    known = [rel for rels in scope.homes.values() for rel in rels]
    return [want for want in scope.files
            if not any(_rank_graph.matches(rel, "", [want]) for rel in known)]


def rank_lines(map_path: str, files: Sequence[str] = (),
               words: str | Sequence[str] = (), limit: int = RANK_LIMIT) -> str:
    word_pieces = [words] if isinstance(words, str) else words
    wanted_words = [word for piece in (word_pieces or ())
                    for word in findall_texts(r"[^\s,]+", str(piece)) if word]
    path = os.path.join(os.path.dirname(map_path) or ".", "framework_map.json")
    try:
        payload = _load_document(path)
    except (OSError, ValueError) as exc:
        return f"no map at {path}: {exc}"
    map_rows = _rank_graph.rank_rows(payload, files=files, words=wanted_words, limit=limit)
    if not map_rows:
        return "nothing to rank: the map declares no name any file references"
    return "\n".join(f"{map_row['score']:.9f} {map_row['name']} "
                     f"{map_row['file']}:{map_row['line']}" for map_row in map_rows)


def spans_for(map_path: str, terms: list[str], extra: list[str] | None = None,
              cap: int = DEFINITIONS_CAP) -> list[str]:
    path = os.path.join(os.path.dirname(map_path) or ".", "framework_map.json")
    try:
        document = _load_document(path)
    except (OSError, ValueError):
        return []
    spans = document.get("spans")
    if not spans:
        return definitions_for(map_path, terms, extra, cap)
    extra = extra or []
    literal: list[str] = []
    expansion: list[str] = []
    for symbol_name, sites in spans.items():
        map_row = f"{symbol_name}: " + ", ".join(_site(string_item) for string_item in sites)
        matches = _name_matches(symbol_name, terms, extra)
        if matches == "literal":
            literal.append(map_row)
        elif matches == "expansion":
            expansion.append(map_row)
    map_rows = sorted(literal) + sorted(expansion)
    return map_rows[:cap] if cap else map_rows


AT_BUDGET = 12000


def _at_target(target: str) -> tuple[tuple[str, int] | None, str]:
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


def _at_files(paths: Collection[str], wanted: str) -> list[str]:
    paths = sorted(paths)
    exact = [path_item for path_item in paths if path_item == wanted]
    if exact:
        return exact
    suffix = [piece for piece in paths if piece.endswith(("/" + wanted, os.sep + wanted))]
    if suffix:
        return suffix
    base = os.path.basename(wanted)
    return [path_text for path_text in paths if os.path.basename(path_text) == base]


class _NoDefinition(Exception):
    ...


class _Definition(NamedTuple):
    heading: str
    symbol_name: str
    body_text: list[str]


def _at_definition(map_path: str, target: str) -> _Definition:
    where, complaint = _at_target(target)
    if where is None:
        raise _NoDefinition(complaint)
    wanted, text_line = where
    path = os.path.join(os.path.dirname(map_path) or ".", "framework_map.json")
    try:
        document = _load_document(path)
    except (OSError, ValueError) as exc:
        raise _NoDefinition(f"no map at {path}: {exc}") from exc
    if "spans" not in document:
        raise _NoDefinition("this map has no spans index: it was built by a version "
                "before 1.5.0, which recorded one line per name and no end. "
                "Rebuild with --force: a build skips a tree that has not "
                "moved, so an upgrade alone does not add the key")
    spans = document.get("spans") or {}
    indexed = source.paths(document)
    files = _at_files(set(indexed) | {text_s["file"] for row_items in spans.values()
                                      for text_s in row_items}, wanted)
    if not files:
        raise _NoDefinition(f"no file in this map is called {wanted!r}; "
                f"{len(indexed)} files were indexed")
    here = [(site["file"], site["start"], site.get("end"),
             site.get("kind") or "name", symbol_name)
            for symbol_name, map_rows in spans.items()
            for site in map_rows
            if site.get("file") in files]
    if not here:
        raise _NoDefinition(f"no definition encloses {wanted}:{text_line} "
                f"(nothing in this map is declared in {', '.join(files)})")
    holding = sorted((section for section in here
                      if section[2] is not None and section[1] <= text_line <= section[2]),
                     key=_innermost_order)
    if not holding:
        def nearest_order(site_row: _DeclaredSite) -> tuple[int, bool, str, int, str]:
            return (abs(site_row[1] - text_line), site_row[1] > text_line,
                    site_row[0], site_row[1], site_row[4])

        near = sorted(here, key=nearest_order)[:3]
        answer = (f"no definition encloses {wanted}:{text_line} (nearest: "
                  + ", ".join(f"{string_item[4]} " + _site({"file": string_item[0], "start": string_item[1],
                                                  "end": string_item[2], "kind": string_item[3]})
                              for string_item in near) + ")")
        if any(string_item[2] is None and string_item[1] <= text_line for string_item in here):
            answer += ("; an end of ? is a declaration this map could not "
                       "measure, so one of them may be the one you are in")
        raise _NoDefinition(answer)
    also = sorted({string_item[0] for string_item in holding})
    file, start, end, kind, symbol_name = next(string_item for string_item in holding if string_item[0] == also[0])
    body_text = source.body_lines(document, file)[start - 1:end]
    if not body_text:
        raise _NoDefinition(f"{file}:{start}-{end} {symbol_name} ({kind}), and there is no text "
                "to read for that file")
    heading = f"{file}:{start}-{end} {symbol_name} ({kind})"
    if len(also) > 1:
        heading += (f" ({wanted} also matches "
                 + ", ".join(file_path for file_path in also if file_path != file)
                 + "; this is the first in path order)")
    return _Definition(heading, symbol_name, body_text)


def definition_at(map_path: str, target: str, limit: int = AT_BUDGET,
       offset: int = 0) -> str:
    try:
        heading, symbol_name, body_text = _at_definition(map_path, target)
    except _NoDefinition as exc:
        return str(exc)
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

    grown = list(accumulate((len(map_row) + 1 for map_row in remainder), initial=0))

    def size(count: int, *, handle: bool) -> int:
        return len(heading) + grown[count] + len(tail(count, handle=handle))

    for handle in (True, False):
        low, high = (1 if handle else 0), most
        if size(low, handle=handle) > limit:
            continue
        while low < high:
            mid = (low + high + 1) // 2
            if size(mid, handle=handle) <= limit:
                low = mid
            else:
                high = mid - 1
        while low > (1 if handle else 0) and size(low, handle=handle) > limit:
            low -= 1
        if size(low, handle=handle) <= limit:
            return block(low, handle=handle)
    return heading


CONTEXT_BUDGET = 12000

CONTEXT_DEPTH = 1

CONTEXT_BLOCKS = (
    ("spans", "## Declared in", 15),
    ("ask", "## What the map says", 35),
    ("callers", "## Callers", 15),
    ("callees", "## Callees", 15),
    ("impact", "## Impact", 20),
)
CONTEXT_NAMES = tuple(block for block, _head, _pct in CONTEXT_BLOCKS)
CONTEXT_HEADS = {block: heading for block, heading, _pct in CONTEXT_BLOCKS}

_GROUPED_HEAD = re.compile(r"^- `([^`]*/)`$")
_GROUPED_ROW = re.compile(r"^  - `([^`]+)`(.*)$")


def _ungroup_dirs(lines: list[str]) -> list[str]:
    collected: list[str] = []
    directory: str | None = None
    for text_line in lines:
        heading = _GROUPED_HEAD.match(text_line)
        if heading:
            directory = group_text(heading, 1)
            continue
        map_row = _GROUPED_ROW.match(text_line) if directory else None
        if map_row:
            collected.append(f"- `{directory}{group_text(map_row, 1)}`{group_text(map_row, 2)}")
            continue
        directory = None
        collected.append(text_line)
    return collected


def _context_lines(map_path: str, block: str, symbol_name: str, limit: int) -> list[str]:
    json_path = os.path.join(os.path.dirname(map_path) or ".",
                             "framework_map.json")
    if block == "spans":
        map_rows = spans_for(map_path, [symbol_name.lower()], cap=0)
        return [outcome if outcome.startswith("- ") else f"- {outcome}" for outcome in map_rows] or \
            [f"no declaration of {symbol_name!r} in the map"]
    if block == "ask":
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


def _context_chunk(heading: str, lines: list[str], room: int, block: str,
                   field: str, *, base: int) -> tuple[str, int]:
    return _block_chunk(heading, lines, room,
                        lambda received: f"more:ctx:{block}:{field}:{received}", base)


def _block_chunk(heading: str, lines: list[str], room: int, handle_at: _HandleAt,
                 base: int) -> tuple[str, int]:
    def tail_for(dropped: int, received: int, *, handles: bool) -> str:
        if not dropped:
            return ""
        plural = "" if dropped == 1 else "s"
        if handles:
            return f"… {dropped} more line{plural} ({handle_at(received)})"
        return f"… {dropped} more line{plural}; no room for a handle"

    chunk, reached, _lines, _tail = _fit_chunk(heading, lines, room,
                                               RESERVE_CONTEXT, tail_for,
                                               render=None, base=base)
    return chunk, reached


def _context_need(heading: str, lines: list[str]) -> int:
    return RESERVE_CONTEXT + len(heading) + sum(len(text_line) + 1 for text_line in lines)


def _block_floor(heading: str, lines: list[str], handle: str) -> int:
    tail = (f"… {len(lines)} more line{'' if len(lines) == 1 else 's'} "
            f"({handle})")
    return max(len(heading) + RESERVE_CONTEXT + 1, len(heading) + 1 + len(tail))


def _context_rooms(room: int, lines: dict[str, list[str]], field: str) -> dict[str, int]:
    return _block_rooms(room, CONTEXT_BLOCKS, lines,
                        lambda block: f"more:ctx:{block}:{field}:0")


def _block_rooms(room: int, blocks: _GraphBlocks, lines: dict[str, list[str]],
                 handle_for: Callable[[str], str]) -> dict[str, int]:
    need = {block: _context_need(heading, lines[block])
            for block, heading, _pct in blocks}
    given: dict[str, int] = {}
    spare = room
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
            continue
        extra = min(spare, need[block] - given[block])
        given[block] += extra
        spare -= extra
    return given


def context(map_path: str, symbol_name: str, limit: int = CONTEXT_BUDGET) -> str:
    symbol_name = _bare(symbol_name)
    if not symbol_name:
        return "context needs a name"
    field = _encode(symbol_name)
    shares = "/".join(str(pct) for _b, _h, pct in CONTEXT_BLOCKS)
    heading = (f"Context for `{symbol_name}`: declared, map rows, callers, callees, "
            f"impact to depth {CONTEXT_DEPTH}. {limit} characters, floor "
            f"shares {shares} percent.")
    if len(heading) > limit:
        return ""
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


MCP_SELECTORS = 20


def affected_tool_answer(map_path: str, files: Sequence[str], depth: int = DEFAULT_DEPTH,
                         fmt: str = "", limit: int = 12000) -> str:
    answer = affected_answer(map_path, files, depth, fmt, limit)
    if not fmt or len(answer) <= limit:
        return answer
    named = [file_path for file_path in files if file_path]
    outcome = affected(load_map(os.path.dirname(map_path) or "."), named, depth)
    map_rows = selectors(outcome, fmt)
    heading, bhead = summary(outcome, limit), format_head(outcome, fmt)
    tail = (f"selection too large for a tool reply: {len(map_rows)} selectors; "
            f"run where-are-we --affected {','.join(named)} "
            f"--affected-format {fmt} --affected-out FILE")
    room = limit - len(heading) - len(bhead) - len(tail) - 3
    shown: list[str] = []
    for map_row in map_rows[:MCP_SELECTORS]:
        if len(map_row) + 1 > room:
            break
        shown.append(map_row)
        room -= len(map_row) + 1
    return "\n".join([heading, bhead, *shown, tail])


def selection_lines(map_path: str, files: Sequence[str], depth: int = DEFAULT_DEPTH,
                    fmt: str = "") -> str:
    named = [file_path for file_path in files if file_path]
    if not named or fmt not in AFFECTED_FORMATS:
        return ""
    outcome = affected(load_map(os.path.dirname(map_path) or "."), named, depth)
    map_rows = selectors(outcome, fmt)
    return "\n".join(map_rows) + "\n" if map_rows else ""


AFFECTED_BUDGET = 12000


def affected_answer(map_path: str, files: Sequence[str], depth: int = DEFAULT_DEPTH,
                    fmt: str = "", limit: int = AFFECTED_BUDGET) -> str:
    named = [file_path for file_path in files if file_path]
    if not named:
        return "affected needs the files a change touched"
    if fmt and fmt not in AFFECTED_FORMATS:
        return (f"{fmt!r} is not a format; they are "
                + ", ".join(AFFECTED_FORMATS))
    outcome = affected(load_map(os.path.dirname(map_path) or "."), named, depth)

    if fmt:
        return "\n\n".join([summary(outcome, 0), format_head(outcome, fmt)
                            + "\n" + "\n".join(block_lines(outcome, fmt))])

    heading = summary(outcome, limit)
    if len(heading) > limit:
        return ""
    field = _encode(",".join(named))
    walked = outcome["depth"]

    def handle_for(block: str) -> _HandleAt:
        return lambda received: f"more:aff:{block}:{field}:{walked}:{received}"

    lines = {block: block_lines(outcome, block) for block in AFFECTED_NAMES}
    blocks = tuple(map_entry for map_entry in AFFECTED_BLOCKS if lines[map_entry[0]])
    return _blocked_answer(heading, blocks, lines, handle_for, limit,
                           first="unreachable")


def _blocked_answer(heading: str, blocks: _GraphBlocks, lines: dict[str, list[str]],
                    handle_for: _HandleFor, limit: int, *, first: str = "") -> str:
    collected = [heading]
    room = limit - len(heading) - 2 * len(blocks)
    rooms: dict[str, int] = {}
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


def _left_line(block: str, map_rows: list[str], handle_for: _HandleFor) -> str:
    number = len(map_rows)
    return (f"… {number} row{'' if number == 1 else 's'} in {block}; raise the budget "
            f"({handle_for(block)(0)})")


def _left_out(short: list[str], lines: dict[str, list[str]], handle_for: _HandleFor,
              room: int, first: str = "") -> list[str]:
    kept: list[str] = []
    def not_first(block_text: str) -> bool:
        return block_text != first

    order = sorted(short, key=not_first)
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


def _rooms_with_left_out(room: int, blocks: _GraphBlocks, lines: dict[str, list[str]],
                         handle_for: _HandleFor) -> dict[str, int]:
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


REACHES_BUDGET = 12000
UNREACHED_BUDGET = 12000


def reaches_answer(map_path: str, symbol_name: str,
                   limit: int = REACHES_BUDGET) -> str:
    named = (symbol_name or "").strip()
    if not named:
        return "reaches needs a name"
    outcome = reaches(load_map(os.path.dirname(map_path) or "."), named)
    heading = reaches_summary(outcome, limit)
    if len(heading) > limit:
        return ""
    field = _encode(named)

    def handle_for(block: str) -> _HandleAt:
        return lambda received: f"more:rch:{block}:{field}:{received}"

    lines = {block: reaches_lines(outcome, block) for block in REACHES_NAMES}
    return _graph_answer(heading, REACHES_BLOCKS, lines, handle_for, limit)


def unreached_answer(map_path: str, map_rows: int = UNREACHED_LIMIT,
                     limit: int = UNREACHED_BUDGET) -> str:
    map_doc = load_map(os.path.dirname(map_path) or ".")
    outcome = unreached(map_doc, map_rows)
    heading = unreached_summary(outcome)
    if len(heading) > limit:
        return ""
    walked = outcome["limit"]

    def handle_for(block: str) -> _HandleAt:
        return lambda received: f"more:unr:{block}:{walked}:{received}"

    lines = {block: unreached_lines(outcome, block) for block in UNREACHED_NAMES}
    return _graph_answer(heading, UNREACHED_BLOCKS, lines, handle_for, limit)


GRAPH_BUDGET = 12000


def _graph_answer(heading: str, blocks: _GraphBlocks, lines: dict[str, list[str]],
                  handle_for: _HandleFor, limit: int) -> str:
    if len(heading) > limit:
        return ""
    kept = tuple(map_entry for map_entry in blocks if lines[map_entry[0]])
    return _blocked_answer(heading, kept, lines, handle_for, limit)


def _with_heads[Outcome](outcome: Outcome, blocks: tuple[tuple[str, int], ...],
                         head_for: Callable[[Outcome, str], str]) -> _GraphBlocks:
    return tuple((symbol_name, head_for(outcome, symbol_name), pct) for symbol_name, pct in blocks)


def path_answer(map_path: str, first_item: str, block_text: str, depth: int = DEFAULT_DEPTH,
                limit: int = GRAPH_BUDGET) -> str:
    outcome = path(load_map(os.path.dirname(map_path) or "."), first_item, block_text, depth)
    heading = path_summary(outcome, limit)
    fields = (_encode(first_item), _encode(block_text), outcome["depth"])

    def handle_for(block: str) -> _HandleAt:
        return lambda received: (f"more:pth:{block}:{fields[0]}:{fields[1]}:"
                            f"{fields[2]}:{received}")

    lines = {block: path_lines(outcome, block) for block in PATH_NAMES}
    return _graph_answer(heading, _with_heads(outcome, PATH_BLOCKS, path_head),
                         lines, handle_for, limit)


def range_answer(map_path: str, symbol_name: str,
                 limit: int = GRAPH_BUDGET) -> str:
    outcome = symbol_range(load_map(os.path.dirname(map_path) or "."), symbol_name)
    heading = range_summary(outcome, limit)
    field = _encode(symbol_name)

    def handle_for(block: str) -> _HandleAt:
        return lambda received: f"more:rng:{block}:{field}:{received}"

    lines = {block: range_lines(outcome, block) for block in RANGE_NAMES}
    return _graph_answer(heading, _with_heads(outcome, RANGE_BLOCKS, range_head),
                         lines, handle_for, limit)


def dead_answer(map_path: str, limit_rows: int = DEAD_LIMIT,
                limit: int = GRAPH_BUDGET) -> str:
    outcome = dead(load_map(os.path.dirname(map_path) or "."), limit_rows)
    heading = dead_summary(outcome, limit)

    def handle_for(block: str) -> _HandleAt:
        return lambda received: f"more:dead:{block}:{outcome['limit']}:{received}"

    lines = {block: dead_lines(outcome, block) for block in DEAD_NAMES}
    return _graph_answer(heading, _with_heads(outcome, DEAD_BLOCKS, dead_head),
                         lines, handle_for, limit)


def hot_answer(map_path: str, limit_rows: int = HOT_LIMIT,
               limit: int = GRAPH_BUDGET) -> str:
    outcome = hot(load_map(os.path.dirname(map_path) or "."), limit_rows)
    heading = hot_summary(outcome, limit)

    def handle_for(block: str) -> _HandleAt:
        return lambda received: f"more:hot:{block}:{outcome['limit']}:{received}"

    lines = {block: hot_lines(outcome, block) for block in HOT_NAMES}
    return _graph_answer(heading, _with_heads(outcome, HOT_BLOCKS, hot_head),
                         lines, handle_for, limit)


class _Continuation(NamedTuple):
    lines: list[str]
    heading: str
    remainder: str
    asked_for: str | None


class _GraphKind(NamedTuple):
    width: int
    names: tuple[str, ...]
    again: Callable[[MapDocument, list[str], str], "_Continuation | str"]


def _pth_again(map_doc: MapDocument, fields: list[str], block: str) -> _Continuation | str:
    asked: list[str] = []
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
    return _Continuation(path_lines(outcome, block), path_head(outcome, block),
                         f"{fields[1]}:{fields[2]}:{outcome['depth']}",
                         f"{asked[0]} to {asked[1]}")


def _rng_again(map_doc: MapDocument, fields: list[str], block: str) -> _Continuation | str:
    try:
        symbol_name = _decode(fields[1])
    except ValueError as exc:
        return _stale(f"{fields[1]!r} is not a name this wrote: {exc}")
    outcome = symbol_range(map_doc, symbol_name)
    return _Continuation(range_lines(outcome, block), range_head(outcome, block),
                         fields[1], symbol_name)


def _limit_field(fields: list[str]) -> int | str:
    try:
        map_rows = int(fields[1])
    except ValueError:
        return _stale(f"{fields[1]!r} is not a limit")
    if map_rows < 1:
        return _stale("a limit starts at 1")
    return map_rows


def _dead_again(map_doc: MapDocument, fields: list[str], block: str) -> _Continuation | str:
    map_rows = _limit_field(fields)
    if isinstance(map_rows, str):
        return map_rows
    outcome = dead(map_doc, map_rows)
    return _Continuation(dead_lines(outcome, block), dead_head(outcome, block),
                         str(outcome["limit"]), f"the top {outcome['limit']}")


def _hot_again(map_doc: MapDocument, fields: list[str], block: str) -> _Continuation | str:
    map_rows = _limit_field(fields)
    if isinstance(map_rows, str):
        return map_rows
    outcome = hot(map_doc, map_rows)
    return _Continuation(hot_lines(outcome, block), hot_head(outcome, block),
                         str(outcome["limit"]), f"the top {outcome['limit']}")


def _rch_again(map_doc: MapDocument, fields: list[str], block: str) -> _Continuation | str:
    try:
        named = _decode(fields[1])
    except ValueError as exc:
        return _stale(f"{fields[1]!r} is not a name this wrote: {exc}")
    outcome = reaches(map_doc, named)
    return _Continuation(reaches_lines(outcome, block), REACHES_HEADS[block],
                         fields[1], repr(named))


def _unr_again(map_doc: MapDocument, fields: list[str], block: str) -> _Continuation | str:
    try:
        map_rows = int(fields[1])
    except ValueError:
        return _stale(f"{fields[1]!r} is not a row count")
    if map_rows < 1:
        return _stale("a row count cannot be below one")
    outcome = unreached(map_doc, map_rows)
    return _Continuation(unreached_lines(outcome, block), UNREACHED_HEADS[block],
                         str(map_rows), None)


_GRAPH_MORE = {
    "pth": _GraphKind(5, PATH_NAMES, _pth_again),
    "rch": _GraphKind(3, REACHES_NAMES, _rch_again),
    "unr": _GraphKind(3, UNREACHED_NAMES, _unr_again),
    "rng": _GraphKind(3, RANGE_NAMES, _rng_again),
    "dead": _GraphKind(3, DEAD_NAMES, _dead_again),
    "hot": _GraphKind(3, HOT_NAMES, _hot_again),
}

_GRAPH_MORE_NOUN = {"rch": "reaches", "unr": "unreached"}


def _graph_more(map_path: str, kind: str, fields: list[str], offset: int,
                limit: int) -> str:
    graph_kind = _GRAPH_MORE[kind]
    block = fields[0]
    if block not in graph_kind.names:
        return _stale(f"{block!r} is not a {_GRAPH_MORE_NOUN.get(kind, kind)} "
                      "block; they are " + ", ".join(graph_kind.names))
    asked = graph_kind.again(load_map(os.path.dirname(map_path) or "."), fields, block)
    if isinstance(asked, str):
        return asked
    lines, heading, remainder, asked_for = asked
    if offset >= len(lines):
        about = f" for {asked_for}" if asked_for else ""
        return _stale(f"the {block} block{about} is "
                      f"{len(lines)} line{'' if len(lines) == 1 else 's'} "
                      f"long, and this handle asks for line {offset + 1} "
                      "of it")
    def handle_at(received: int) -> str:
        return f"more:{kind}:{block}:{remainder}:{received}"

    chunk, reached = _block_chunk(heading, lines[offset:], limit, handle_at,
                                  offset)
    if reached == offset:
        return _cut_row(heading, lines[offset], limit, handle_at, offset,
                        total=len(lines)) or chunk
    return chunk
