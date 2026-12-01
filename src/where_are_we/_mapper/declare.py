
import ast
import importlib
import os
import re
from collections.abc import Callable
from typing import NamedTuple, Protocol

from where_are_we import source
from where_are_we._mapper import state
from where_are_we._mapper.handles import _cut_row, _encode
from where_are_we._mapper.parse import _parse_source
from where_are_we._mapper.state import DEFINITIONS, INDEXED, LINES, SPANS, TRUNCATED
from where_are_we._mapper.textfile import _read_for_declarations
from where_are_we._mapper.walk import SLURP_LIMIT, _cached, _slurp, _slurp_source, redact_text_lines
from where_are_we.model import (
    JsonValue,
    SourceDocument,
    Span,
    SpansByName,
    findall_texts,
    group_text,
    load_json,
)

STEP_DECORATORS = {"step", "given", "when", "then"}


class DeclaredSpan(NamedTuple):
    symbol_name: str
    start: int
    end: int | None
    kind: str


class SpanBounds(NamedTuple):
    end: int | None
    kind: str


class PythonSpans(NamedTuple):
    exact: dict[str, SpanBounds]
    quoted: list[tuple[int, int]]


class StepTexts(NamedTuple):
    texts: list[str]
    defs: list[tuple[str, str]]
    spans: list[DeclaredSpan]


class TsNode(Protocol):
    type: str
    children: list["TsNode"]
    start_byte: int
    end_byte: int
    start_point: tuple[int, int]
    end_point: tuple[int, int]

    def child_by_field_name(self, field_name: str) -> "TsNode | None": ...


class TsTree(Protocol):
    root_node: TsNode


class TsParser(Protocol):
    def parse(self, content: bytes) -> TsTree: ...


class TsLanguages(Protocol):
    def get_parser(self, lang: str) -> TsParser: ...


def _descending_score(scored_hit: tuple[float, str, int, str]) -> float:
    return -scored_hit[0]


def _decorator_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _span_order(span: Span) -> tuple[str, int, bool, int, str]:
    return span["file"], span["start"], span["end"] is None, span["end"] or 0, span["kind"]


def _declared_span_order(span: DeclaredSpan) -> tuple[str, int, bool, int]:
    return span.symbol_name, span.start, span.end is None, span.end or 0


def _decoded_declared_spans(stored: JsonValue) -> list[DeclaredSpan]:
    collected: list[DeclaredSpan] = []
    if not isinstance(stored, list):
        return collected
    for stored_span in stored:
        match stored_span:
            case [str() as symbol_name, int() as start, None | int() as end, str() as kind]:
                collected.append(DeclaredSpan(symbol_name, start, end, kind))
    return collected


def _encoded_declared_spans(spans: list[DeclaredSpan]) -> JsonValue:
    encoded: list[JsonValue] = [[span.symbol_name, span.start, span.end, span.kind] for span in spans]
    return encoded


DECLARATIONS = {
    ".ts": (
        r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)",
        r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_$][\w$]*)",
        r"^\s*(?:export\s+)?(?:declare\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)",
        r"^\s*(?:export\s+)?(?:type|interface)\s+([A-Za-z_$][\w$]*)",
        r"^\s*(?:export\s+)?enum\s+([A-Za-z_$][\w$]*)",
    ),
    ".py": (
        r"^\s*(?:async\s+)?def\s+([A-Za-z_][\w]*)",
        r"^\s*class\s+([A-Za-z_][\w]*)",
        r"^([A-Z][A-Z0-9_]{2,})\s*=",
    ),
    ".feature": (
        r"^\s*(?:Scenario(?: Outline)?|Feature):\s*(.+?)\s*$",
    ),
    ".rs": (
        r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait|type|const|static|mod)\s+([A-Za-z_]\w*)",
    ),
    ".kt": (
        r"^\s*(?:(?:public|private|internal|open|data|sealed|abstract|suspend|override|inline)\s+)*(?:fun|class|object|interface|val|var)\s+(?:<[^>]*>\s*)?(?:[\w.]+\.)?([A-Za-z_]\w*)",
    ),
    ".cs": (
        r"^\s*(?:(?:public|private|protected|internal|static|abstract|sealed|partial|async|override|virtual|readonly)\s+)*(?:class|interface|struct|enum|record|delegate)\s+([A-Za-z_]\w*)",
        r"^\s*(?:(?:public|private|protected|internal|static|abstract|async|override|virtual)\s+)+[\w<>\[\],.?]+\s+([A-Za-z_]\w*)\s*\(",
    ),
    ".rb": (
        r"^\s*(?:def\s+(?:self\.)?|class\s+|module\s+)([A-Za-z_]\w*[?!=]?)",
    ),
}
for _alias in (".tsx", ".js", ".jsx", ".mjs", ".cjs"):
    DECLARATIONS[_alias] = DECLARATIONS[".ts"]
for _alias in (".pyi",):
    DECLARATIONS[_alias] = DECLARATIONS[".py"]

DECLARATIONS["*"] = (
    (r"^\s*(?:public|private|protected|internal|static|final|abstract|open|"
    r"export|pub|declare)?\s*"
    r"(?:function|func|def|fun|class|struct|interface|trait|enum|type|record|"
    r"module|package|const|val|var|let)\s+([A-Za-z_$][\w$]*)"),
    r"^([A-Z][A-Z0-9_]{2,})\s*[:=]",
    (r"^\s*(?:CREATE|create)\s+(?:TABLE|VIEW|INDEX|FUNCTION|PROCEDURE)\s+"
    r"(?:IF NOT EXISTS\s+)?[`\"']?([A-Za-z_][\w.]*)"),
)


MIN_NAME_LENGTH = 2
MIN_PHRASE_LENGTH = 2


def index_lines(path: str, body_text: str) -> None:
    lines = body_text.splitlines()
    if not state.REDACT_LINES:
        LINES[path] = lines
        return

    def _diff() -> JsonValue:
        changed: list[JsonValue] = [[index, new] for index, (old, new)
                                    in enumerate(zip(lines, redact_text_lines(lines), strict=False)) if old != new]
        return changed

    stored = _cached(path, "redactions", _diff)
    if isinstance(stored, list):
        for stored_change in stored:
            match stored_change:
                case [int() as index, str() as replacement] if index < len(lines):
                    lines[index] = replacement
    LINES[path] = lines


_PER_FILE_CAP = 6

_DECLARES = re.compile(
    r"^\s*(?:@(?:given|when|then|step)\b|def\s|class\s|async\s+def\s"
    r"|(?:export\s+)?(?:const|let|var|function|class|interface|type)\s)",
    re.IGNORECASE)


def _source_document(stored_map: JsonValue) -> tuple[SourceDocument, set[str]]:
    document: SourceDocument = {}
    dead: set[str] = set()
    if not isinstance(stored_map, dict):
        return document, dead
    files = stored_map.get("files")
    if isinstance(files, list):
        document["files"] = [file_name for file_name in files if isinstance(file_name, str)]
    stored_lines = stored_map.get("lines")
    if isinstance(stored_lines, dict):
        document["lines"] = {
            path: [text_line for text_line in file_lines if isinstance(text_line, str)]
            for path, file_lines in stored_lines.items() if isinstance(file_lines, list)}
    repo = stored_map.get("repo")
    if isinstance(repo, str):
        document["repo"] = repo
    content_root = stored_map.get("content_root")
    if isinstance(content_root, str):
        document["content_root"] = content_root
    dead_files = stored_map.get("dead_files")
    if isinstance(dead_files, list):
        dead = {file_name for file_name in dead_files if isinstance(file_name, str)}
    return document, dead


def find_text(out_dir: str, phrase: str, limit: int = 40,
              offset: int = 0, room: int = 0) -> str:
    phrase = (phrase or "").strip()
    if len(phrase) < MIN_PHRASE_LENGTH:
        return "give me something longer than a character to look for"
    try:
        with open(os.path.join(out_dir, "framework_map.json"), encoding="utf-8") as file_handle:
            document, dead = _source_document(load_json(file_handle))
    except (OSError, ValueError) as exc:
        return f"no map in {out_dir}: {exc}"
    lines = source.bodies(document)
    if not lines:
        return ("this map has no line index — it was built by a version that did "
                "not keep one, or the walk found nothing")

    needle = phrase.lower()
    words = [word for word in findall_texts(r"[A-Za-z0-9_]+", phrase) if len(word) > 1]
    whole = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(needle)
                       + r"(?![A-Za-z0-9_])")
    hits: list[tuple[float, str, int, str]] = []
    scanned = 0
    for path, map_rows in lines.items():
        low_path = path.lower()
        path_bonus = sum(1 for word_text in words if word_text.lower() in low_path)
        for number, content in enumerate(map_rows, 1):
            scanned += 1
            low = content.lower()
            if needle not in low:
                continue
            score = 1.0 + 0.75 * path_bonus
            if whole.search(low):
                score += 2.0
            if phrase in content:
                score += 0.5
            if _DECLARES.search(content):
                score += 2.5
            if path in dead:
                score -= 2.0
            score -= min(1.0, len(content) / 400.0)
            hits.append((score, path, number, content.strip()[:160]))
    if not hits:
        return (f"no line holds {phrase!r}. searched {len(lines)} files, "
                f"{scanned} lines")
    hits.sort(key=_descending_score)
    per_file: dict[str, int] = {}
    capped: list[str] = []
    for _score, path, number, content in hits:
        if per_file.get(path, 0) >= _PER_FILE_CAP:
            continue
        per_file[path] = per_file.get(path, 0) + 1
        capped.append(f"- {path}:{number}: {content}")
    if offset >= len(capped):
        return (f"no such handle in this map: {len(capped)} lines hold "
                f"{phrase!r} once no one file may take the whole answer, "
                f"and this handle asks for number {offset + 1}")
    def block(node_count: int, form: int = 0) -> str:
        kept = capped[offset:offset + node_count]
        reached = offset + len(kept)
        if len(hits) <= reached:
            return "\n".join(kept)
        handle = (f"more:find:{_encode(phrase)}:{reached}"
                  if reached < len(capped) else "")
        if form == 1 and handle:
            return "\n".join(kept) + f"\n… {len(hits) - reached} more ({handle})"
        shown = (f"these are the {len(kept)} that rank highest" if not offset
                 else f"these are {len(kept)} of them, from number {offset + 1}")
        suffix = f" ({handle})" if form == 0 and handle else ""
        return ("\n".join(kept)
                + f"\n… {len(hits)} lines hold it across {len(per_file)} files; "
                + shown + suffix)

    return _fit_room(block, capped, phrase, (limit, offset, room))


def _fit_room(block: Callable[[int, int], str], capped: list[str],
              phrase: str, window: tuple[int, int, int]) -> str:
    limit, offset, room = window
    if not room:
        return block(limit, 0)
    most = min(limit, len(capped) - offset)
    for form in (0, 1, 2):
        for node_count in range(most, 0, -1):
            collected = block(node_count, form)
            if len(collected) <= room:
                return collected
    cut = _cut_row("", capped[offset], room,
                   lambda received: f"more:find:{_encode(phrase)}:{received}",
                   offset, total=len(capped))
    if cut:
        return cut
    return (f"no such handle in this map: hit {offset + 1} of {len(capped)} "
            f"and the marker saying how much of it was cut do not fit in "
            f"{room} characters together")


TS_LANG_BY_EXT = {".rs": "rust", ".kt": "kotlin", ".cs": "c_sharp", ".rb": "ruby"}

TS_END_BY_EXT = {".ts": "typescript", ".tsx": "tsx", ".js": "javascript",
                 ".jsx": "javascript", ".mjs": "javascript",
                 ".cjs": "javascript", ".go": "go"}


def _regex_declared_names(body_text: str, ext: str) -> list[tuple[str, int]]:
    patterns = DECLARATIONS.get(ext) or DECLARATIONS["*"]
    compiled = [re.compile(pattern) for pattern in patterns]
    collected: list[tuple[str, int]] = []
    for number, content in enumerate(body_text.splitlines(), 1):
        for pattern in compiled:
            matches = pattern.match(content) or pattern.search(content)
            if not matches:
                continue
            symbol_name = group_text(matches, 1).strip()
            if len(symbol_name) >= MIN_NAME_LENGTH and symbol_name in content:
                collected.append((symbol_name, number))
            break
    return collected


def _line_for_name(lines: list[str], symbol_name: str, start: int, end: int = 0) -> int:
    whole_word = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(symbol_name)
                            + r"(?![A-Za-z0-9_])")
    last = max(start, end or start)
    for number in range(start, min(last, len(lines)) + 1):
        if number >= 1 and whole_word.search(lines[number - 1]):
            return number
    return start


def _declared_names(body_text: str, ext: str, path: str = "") -> list[tuple[str, int]]:
    return [(span.symbol_name, span.start) for span in _spans_of(body_text, ext, path)]


_KIND_BY_WORD = {
    "class": "class", "object": "class", "record": "class",
    "interface": "interface", "trait": "trait", "struct": "struct",
    "enum": "enum", "type": "type", "typedef": "type",
    "def": "function", "fn": "function", "func": "function",
    "function": "function", "fun": "function", "method": "function",
    "mod": "module", "module": "module", "namespace": "module",
    "package": "module",
    "const": "constant", "val": "constant",
    "let": "variable", "var": "variable",
    "scenario": "scenario", "feature": "feature",
}
_WORDS = re.compile(r"[A-Za-z_]+")
_CONSTANT_NAME = re.compile(r"^[A-Z][A-Z0-9_]{2,}$")


def _kind_of(content: str, symbol_name: str) -> str:
    where = content.find(symbol_name)
    for word in reversed(findall_texts(_WORDS, content[:where] if where > 0 else "")):
        kind = _KIND_BY_WORD.get(word.lower())
        if kind:
            return kind
    if where >= 0 and content[where + len(symbol_name):].lstrip().startswith("("):
        return "function"
    return "constant" if _CONSTANT_NAME.match(symbol_name) else "name"


def _py_spans(path: str) -> PythonSpans:
    def _compute() -> JsonValue:
        bounds_by_key: dict[str, SpanBounds] = {}
        quoted: list[JsonValue] = []
        tree = _parse_source(path)
        if tree is not None:
            _text, was_cut = _slurp_source(path)
            deepest = 0
            for tree_node in ast.walk(tree):
                if isinstance(tree_node, (ast.stmt, ast.expr)):
                    deepest = max(deepest, tree_node.end_lineno or 0)
                if isinstance(tree_node, (ast.Constant, ast.JoinedStr)):
                    start = tree_node.lineno
                    end = tree_node.end_lineno or 0
                    if end > start + 1:
                        quoted.append([start + 1, end - 1])
                if isinstance(tree_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    bounds_by_key[f"{tree_node.name}\x1e{tree_node.lineno}"] = SpanBounds(tree_node.end_lineno, "function")
                elif isinstance(tree_node, ast.ClassDef):
                    bounds_by_key[f"{tree_node.name}\x1e{tree_node.lineno}"] = SpanBounds(tree_node.end_lineno, "class")
                elif isinstance(tree_node, (ast.Assign, ast.AnnAssign)):
                    targets = (tree_node.targets if isinstance(tree_node, ast.Assign)
                               else [tree_node.target])
                    for target in targets:
                        if (isinstance(target, ast.Name) and target.col_offset == 0
                                and _CONSTANT_NAME.match(target.id)):
                            bounds_by_key[f"{target.id}\x1e{target.lineno}"] = SpanBounds(tree_node.end_lineno,
                                                                                 "constant")
            if was_cut:
                for lookup_key, bounds in bounds_by_key.items():
                    if bounds.end is not None and bounds.end >= deepest:
                        bounds_by_key[lookup_key] = SpanBounds(None, bounds.kind)
        encoded: dict[str, JsonValue] = {span_key: [bounds.end, bounds.kind] for span_key, bounds in bounds_by_key.items()}
        return {"spans": encoded, "quoted": quoted}

    return _decoded_python_spans(_cached(path, "py_spans_2", _compute))


def _decoded_python_spans(stored: JsonValue) -> PythonSpans:
    exact: dict[str, SpanBounds] = {}
    quoted: list[tuple[int, int]] = []
    if not isinstance(stored, dict):
        return PythonSpans(exact, quoted)
    stored_spans = stored.get("spans")
    if isinstance(stored_spans, dict):
        for span_key, bounds in stored_spans.items():
            match bounds:
                case [None | int() as end, str() as kind]:
                    exact[span_key] = SpanBounds(end, kind)
    stored_quoted = stored.get("quoted")
    if isinstance(stored_quoted, list):
        for pair in stored_quoted:
            match pair:
                case [int() as first, int() as last]:
                    quoted.append((first, last))
    return PythonSpans(exact, quoted)


_HEREDOC_EXTS = {".sh", ".bash", ".zsh", ".ksh", ".yml", ".yaml"}

_HEREDOC_START = re.compile(
    r"""<<-?[ \t]*
        (?: '(?P<sq>[A-Za-z_]\w*)'
          | "(?P<dq>[A-Za-z_]\w*)"
          | (?P<bare>[A-Za-z_]\w*) )
        [ \t]*
        (?: [0-9]?[<>|&;].* )?
        $""", re.VERBOSE)

_SHIFT_CONTEXT = re.compile(
    r"\$\(\(|\(\(|(?:^|[;&|]|\bthen\b|\bdo\b|\belse\b)\s*"
    r"(?:let\b|(?:declare|typeset|local)\s+-[a-zA-Z]*i)")


def _heredoc_opener(content: str) -> tuple[str, bool] | None:
    matches = _HEREDOC_START.search(content)
    if not matches:
        return None
    if _SHIFT_CONTEXT.search(content[:matches.start()]):
        return None
    word = matches.group("sq") or matches.group("dq")
    return (word, True) if word else (matches.group("bare"), False)


def _heredoc_lines(body_text: str) -> tuple[list[tuple[int, int]], str | None]:
    lines = body_text.splitlines()
    collected: list[tuple[int, int]] = []
    term: str | None = None
    start = 0
    for number, content in enumerate(lines, 1):
        if term is None:
            opened = _heredoc_opener(content)
            if not opened:
                continue
            word, quoted = opened
            if not quoted and not any(later.strip() == word
                                      for later in lines[number:]):
                continue
            term, start = word, number + 1
            continue
        if content.strip() == term:
            if number > start:
                collected.append((start, number - 1))
            term = None
    if term is not None:
        if len(lines) >= start:
            collected.append((start, len(lines)))
        return collected, term
    return collected, None


def note_unterminated_heredoc(path: str, body_text: str, ext: str) -> None:
    if ext not in _HEREDOC_EXTS:
        return
    _ranges, term = _heredoc_lines(body_text)
    if term is None:
        return
    note = (f"a heredoc opened with {term} in {path} is never closed: the rest "
            f"of that file is read as the body of it and declares nothing")
    if note not in TRUNCATED:
        TRUNCATED.append(note)


def _not_code_lines(body_text: str, ext: str, quoted_ranges: list[tuple[int, int]]) -> set[int]:
    ranges = list(quoted_ranges)
    if ext in _HEREDOC_EXTS:
        ranges += _heredoc_lines(body_text)[0]
    collected: set[int] = set()
    for start, end in ranges:
        collected.update(range(start, end + 1))
    return collected


def _declared_spans(body_text: str, ext: str, path: str = "") -> list[DeclaredSpan]:
    ts_lang = TS_LANG_BY_EXT.get(ext)
    lines = body_text.splitlines()
    if ts_lang and path and _tree_sitter(ts_lang) is not None:
        symbols = _ts_symbols(path, ts_lang)
        if symbols:
            from_symbols: list[DeclaredSpan] = []
            for symbol in symbols:
                text_line = _line_for_name(lines, symbol.symbol_name, symbol.start, symbol.end or symbol.start)
                from_symbols.append(DeclaredSpan(
                    symbol.symbol_name, text_line,
                    symbol.end if symbol.end and symbol.end >= text_line else None,
                    symbol.kind or _kind_of(lines[text_line - 1]
                                            if 0 < text_line <= len(lines) else "",
                                            symbol.symbol_name)))
            return from_symbols
    pairs = _regex_declared_names(body_text, ext)
    parsed = _py_spans(path) if path and ext in (".py", ".pyi") else PythonSpans({}, [])
    exact = parsed.exact
    quoted = _not_code_lines(body_text, ext, parsed.quoted)
    if quoted:
        pairs = [(symbol_name, start) for symbol_name, start in pairs if start not in quoted]
    from_tree: dict[str, DeclaredSpan] = {}
    end_lang = TS_END_BY_EXT.get(ext)
    if not exact and end_lang and path and _tree_sitter(end_lang) is not None:
        for symbol in _ts_symbols(path, end_lang):
            from_tree.setdefault(f"{symbol.symbol_name}\x1e{symbol.start}", symbol)
            from_tree.setdefault(symbol.symbol_name, symbol)
    collected: list[DeclaredSpan] = []
    for symbol_name, start in pairs:
        end, kind = None, ""
        known = exact.get(f"{symbol_name}\x1e{start}")
        if known:
            end, kind = known.end, known.kind
        else:
            from_tree_symbol = from_tree.get(f"{symbol_name}\x1e{start}") or from_tree.get(symbol_name)
            if from_tree_symbol:
                end = from_tree_symbol.end if from_tree_symbol.end and from_tree_symbol.end >= start else None
                kind = from_tree_symbol.kind
        if not kind:
            content = lines[start - 1] if 0 < start <= len(lines) else ""
            kind = _kind_of(content, symbol_name)
        collected.append(DeclaredSpan(symbol_name, start, end, kind))
    return collected


def _spans_of(body_text: str, ext: str, path: str = "") -> list[DeclaredSpan]:
    return _decoded_declared_spans(_cached(
        path, f"spans:{ext}",
        lambda: _encoded_declared_spans(_declared_spans(body_text, ext, path))))


def record_span(symbol_name: str, path: str, start: int, end: int | None, kind: str) -> None:
    SPANS.setdefault(symbol_name, []).append({"file": path, "start": start, "end": end, "kind": kind})


def spans_index() -> SpansByName:
    collected: SpansByName = {}
    for symbol_name in sorted(SPANS):
        map_rows: list[Span] = []
        visited: set[tuple[str, int]] = set()
        for span in sorted(
                SPANS[symbol_name], key=_span_order):
            if (span["file"], span["start"]) in visited:
                continue
            visited.add((span["file"], span["start"]))
            map_rows.append(span.copy())
        collected[symbol_name] = map_rows
    return collected


def declarations_in(path: str) -> list[tuple[str, int]]:
    ext = os.path.splitext(path)[1].lower()
    body_text = _read_for_declarations(path)
    if body_text is None:
        return []
    return _declared_names(body_text, ext, path)


def index_declarations(path: str, label: str = "") -> None:
    ext = os.path.splitext(path)[1].lower()
    body_text = _read_for_declarations(path)
    if body_text is None:
        return
    INDEXED[label or ext] = INDEXED.get(label or ext, 0) + 1
    index_lines(path, body_text)
    note_unterminated_heredoc(path, body_text, ext)
    for span in _spans_of(body_text, ext, path):
        DEFINITIONS.setdefault(span.symbol_name, f"{path}:{span.start}")
        record_span(span.symbol_name, path, span.start, span.end, span.kind)


def _step_texts(path: str) -> list[str]:
    def _parse() -> JsonValue:
        collected: list[JsonValue] = []
        defs: list[JsonValue] = []
        spans: list[JsonValue] = []
        tree = _parse_source(path)
        if tree is None:
            return {"texts": collected, "defs": defs, "spans": spans}
        for tree_node in ast.walk(tree):
            if not isinstance(tree_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in tree_node.decorator_list:
                if not isinstance(dec, ast.Call) or not dec.args:
                    continue
                symbol_name = _decorator_name(dec.func)
                if symbol_name.lower() not in STEP_DECORATORS:
                    continue
                arg = dec.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    collected.append(arg.value)
                    spans.append([arg.value, tree_node.lineno, tree_node.end_lineno,
                                  "step"])
                    spans.append([f"def {tree_node.name}", tree_node.lineno,
                                  tree_node.end_lineno, "function"])
                    defs.append([arg.value, f"{path}:{tree_node.lineno}"])
                    defs.append([f"def {tree_node.name}", f"{path}:{tree_node.lineno}"])
        return {"texts": collected, "defs": defs, "spans": spans}

    outcome = _decoded_step_texts(_cached(path, "step_texts", _parse))
    for symbol_name, loc in outcome.defs:
        DEFINITIONS.setdefault(symbol_name, loc)
    for span in outcome.spans:
        record_span(span.symbol_name, path, span.start, span.end, span.kind)
    return outcome.texts


def _decoded_step_texts(stored: JsonValue) -> StepTexts:
    texts: list[str] = []
    defs: list[tuple[str, str]] = []
    if not isinstance(stored, dict):
        return StepTexts(texts, defs, [])
    stored_texts = stored.get("texts")
    if isinstance(stored_texts, list):
        texts = [step_text for step_text in stored_texts if isinstance(step_text, str)]
    stored_defs = stored.get("defs")
    if isinstance(stored_defs, list):
        for stored_def in stored_defs:
            match stored_def:
                case [str() as symbol_name, str() as loc]:
                    defs.append((symbol_name, loc))
    return StepTexts(texts, defs, _decoded_declared_spans(stored.get("spans")))


_TS_PARSERS: dict[str, TsParser | None] = {}


def _tree_sitter(lang: str) -> TsParser | None:
    if lang in _TS_PARSERS:
        return _TS_PARSERS[lang]
    parser = None
    try:
        languages: TsLanguages = importlib.import_module("tree_sitter_languages")
        parser = languages.get_parser(lang)
    except (ImportError, OSError, RuntimeError, ValueError, AttributeError):
        parser = None
    _TS_PARSERS[lang] = parser
    return parser


_TS_KIND = {
    "function_declaration": "function", "func_declaration": "function",
    "function_item": "function", "method_definition": "function",
    "method_declaration": "function", "method": "function",
    "singleton_method": "function", "delegate_declaration": "function",
    "class_declaration": "class", "class": "class",
    "object_declaration": "class", "record_declaration": "class",
    "interface_declaration": "interface", "trait_item": "trait",
    "struct_declaration": "struct", "struct_item": "struct",
    "enum_declaration": "enum", "enum_item": "enum",
    "type_alias_declaration": "type", "type_declaration": "type",
    "type_item": "type",
    "const_item": "constant", "static_item": "constant",
    "lexical_declaration": "constant",
    "mod_item": "module", "module": "module",
}


def _ts_symbols(path: str, lang: str) -> list[DeclaredSpan]:
    parser = _tree_sitter(lang)
    if parser is None:
        return []

    def _parse() -> JsonValue:
        content = _slurp(path)
        encoded_content = content.encode()
        try:
            tree = parser.parse(encoded_content)
        except (OSError, RuntimeError, TypeError, ValueError):
            return []
        wanted = {"function_declaration", "class_declaration", "method_definition",
                  "interface_declaration", "type_alias_declaration", "enum_declaration",
                  "lexical_declaration", "type_declaration", "func_declaration",
                  "function_item", "struct_item", "enum_item", "trait_item",
                  "const_item", "static_item", "mod_item", "type_item",
                  "object_declaration",
                  "struct_declaration", "record_declaration", "delegate_declaration",
                  "method_declaration",
                  "method", "singleton_method", "class", "module"}
        no_export_keyword = {"go", "rust", "kotlin", "c_sharp", "ruby"}
        collected: list[DeclaredSpan] = []

        def walk(tree_node: TsNode, *, exported: bool = False) -> None:
            if tree_node.type == "export_statement":
                exported = True
            if tree_node.type in wanted:
                for child in tree_node.children:
                    if child.type in ("identifier", "type_identifier",
                                       "property_identifier", "simple_identifier",
                                       "constant"):
                        symbol_name = encoded_content[child.start_byte:child.end_byte].decode(errors="replace")
                        if exported or lang in no_export_keyword:
                            collected.append(DeclaredSpan(
                                symbol_name, tree_node.start_point[0] + 1,
                                tree_node.end_point[0] + 1,
                                _TS_KIND.get(tree_node.type, "")))
                        break
            for child in tree_node.children:
                walk(child, exported=exported)

        walk(tree.root_node)
        if len(content) >= SLURP_LIMIT:
            deepest = tree.root_node.end_point[0] + 1
            collected = [DeclaredSpan(span.symbol_name, span.start,
                                      span.end if span.end is not None and span.end < deepest else None,
                                      span.kind) for span in collected]
        collected.sort(key=_declared_span_order)
        return _encoded_declared_spans(collected)

    return _decoded_declared_spans(_cached(path, f"ts:{lang}", _parse))
