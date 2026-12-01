
import contextlib
import fnmatch
import glob
import hashlib
import json
import os
import re
import stat
import subprocess
import tomllib
from collections.abc import Callable, Iterable, Iterator, Sequence

from where_are_we._mapper import state
from where_are_we._mapper.state import (
    _FILE_CACHE,
    _IGNORE_CACHE,
    _LINK_CACHE,
    _TRACKED_CACHE,
    _WALK_CACHE,
    TRUNCATED,
)
from where_are_we.model import (
    FileHashEntry,
    JsonObject,
    JsonValue,
    MapDocument,
    ParseCacheDocument,
    ParseCacheEntry,
    load_json,
    parse_json,
)

SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".runs"}


FILE_CACHE_LIMIT = 20000
MAX_IMPORT_DEPTH = 3


def skipped(base: str, dir_name: str) -> bool:
    return dir_name in SKIP_DIRS or os.path.isfile(os.path.join(base, dir_name, "pyvenv.cfg"))


_PARSE_CACHE_FILE = ".wawe-cache.json"


def _drop_if_dead(scratch: str, stem_len: int) -> None:
    try:
        pid = int(scratch[stem_len + 1:-len(".tmp")])
    except ValueError:
        return
    if pid == os.getpid():
        return
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        with contextlib.suppress(OSError):
            os.remove(scratch)
    except OSError:
        pass


def _sweep_stale(path: str) -> None:
    for scratch in glob.glob(f"{glob.escape(path)}.*.tmp"):
        _drop_if_dead(scratch, len(path))


ARTEFACTS = ("framework_map.json", "framework_map.md", "framework_map_brief.md",
             "framework_map.html", "spec_map.json", "spec_map.md",
             _PARSE_CACHE_FILE, ".pointer-head",
             "semantic_index.npy", "semantic_index.json")


def sweep_out_dir(out_dir: str) -> None:
    if not os.path.isdir(out_dir):
        return
    for symbol_name in ARTEFACTS:
        stem = os.path.join(out_dir, symbol_name)
        for scratch in glob.glob(f"{glob.escape(stem)}.*.tmp"):
            _drop_if_dead(scratch, len(stem))


def _stage_atomic(path: str, content: str) -> str:
    _sweep_stale(path)
    scratch = f"{path}.{os.getpid()}.tmp"
    with open(scratch, "w", encoding="utf-8") as handle:
        handle.write(content)
    return scratch


def _discard(scratch_paths: Iterable[str]) -> None:
    for scratch in scratch_paths:
        with contextlib.suppress(OSError):
            os.remove(scratch)


def _write_atomic(path: str, content: str) -> None:
    scratch = _stage_atomic(path, content)
    try:
        os.replace(scratch, path)
    except OSError:
        _discard([scratch])
        raise


def _write_atomic_group(pairs: Iterable[tuple[str, str]]) -> None:
    staged: list[tuple[str, str]] = []
    try:
        for path, content in pairs:
            staged.append((_stage_atomic(path, content), path))
    except OSError:
        _discard([scratch for scratch, _ in staged])
        raise
    for index, (scratch, path) in enumerate(staged):
        try:
            os.replace(scratch, path)
        except OSError:
            _discard([token_text for token_text, _ in staged[index:]])
            raise


CACHE_KINDS = frozenset((
    "call_graph", "complexity", "exports_py", "func_edges_4", "hooks",
    "module_doc", "public_api", "py_spans_2", "pytest_ast", "redactions",
    "step_texts", "symbols"))
CACHE_KIND_PREFIXES = ("spans:", "ts:")


def _kind_is_live(lookup_key: str) -> bool:
    kind = lookup_key.split("\x1e", 1)[0]
    return kind in CACHE_KINDS or kind.startswith(CACHE_KIND_PREFIXES)


def _cache_path_in(out_dir: str, path: str) -> str:
    try:
        return os.path.relpath(path, out_dir)
    except ValueError:
        return path


def _cache_path_out(out_dir: str, path: str) -> str:
    if os.path.isabs(path):
        return path
    return os.path.normpath(os.path.join(out_dir, path))


def _object_section(document: JsonObject, section_name: str) -> JsonObject:
    section = document.get(section_name)
    return section if isinstance(section, dict) else {}


def _file_hash_entry(stored: JsonValue) -> FileHashEntry | None:
    if not isinstance(stored, dict):
        return None
    mtime, size, ctime, sha = (stored.get("mtime"), stored.get("size"),
                               stored.get("ctime"), stored.get("sha"))
    if (isinstance(mtime, int) and isinstance(size, int)
            and isinstance(ctime, int) and isinstance(sha, str)):
        return {"mtime": mtime, "size": size, "ctime": ctime, "sha": sha}
    return None


def _parse_cache_entry(stored: JsonValue) -> ParseCacheEntry | None:
    if not isinstance(stored, dict):
        return None
    sha = stored.get("sha")
    if isinstance(sha, str) and "value" in stored:
        return {"sha": sha, "value": stored["value"]}
    return None


def _load_parse_cache(out_dir: str) -> None:
    try:
        with open(os.path.join(out_dir, _PARSE_CACHE_FILE), encoding="utf-8") as handle:
            document = _object_or_empty(load_json(handle))
        hashes: dict[str, FileHashEntry] = {}
        for entry_key, stored_hash in _object_section(document, "hashes").items():
            hash_entry = _file_hash_entry(stored_hash)
            if hash_entry is not None:
                hashes[_cache_path_out(out_dir, entry_key)] = hash_entry
        if (document.get("schema") != state.CACHE_SCHEMA
                or document.get("version") != state.__version__):
            state.replace_parse_cache({})
            state.HASHES_AT_LOAD = hashes
            return
        entry_list: dict[str, ParseCacheEntry] = {}
        for entry_key, stored_entry in _object_section(document, "entries").items():
            cache_entry = _parse_cache_entry(stored_entry)
            if cache_entry is not None:
                kind, _, path = entry_key.partition("\x1e")
                entry_list[f"{kind}\x1e{_cache_path_out(out_dir, path)}"] = cache_entry
        for entry_key, sha in _object_section(document, "empty").items():
            if isinstance(sha, str):
                kind, _, path = entry_key.partition("\x1e")
                entry_list[f"{kind}\x1e{_cache_path_out(out_dir, path)}"] = \
                    {"sha": sha, "value": []}
        state.replace_parse_cache(entry_list)
        state.HASHES_AT_LOAD = hashes
        state.keep_hashes_over(hashes)
    except (OSError, ValueError):
        state.replace_parse_cache({})
        state.HASHES_AT_LOAD = {}


def _save_parse_cache(out_dir: str) -> None:
    if not os.path.isdir(out_dir):
        return
    try:
        live: dict[str, ParseCacheEntry] = {}
        empty: dict[str, str] = {}
        for entry_key, cache_entry in state.parse_cache().items():
            kind, _, path = entry_key.partition("\x1e")
            if not os.path.exists(path) or not _kind_is_live(entry_key):
                continue
            short = f"{kind}\x1e{_cache_path_in(out_dir, path)}"
            if cache_entry["value"] == []:
                empty[short] = cache_entry["sha"]
            else:
                live[short] = cache_entry
        hashes = {_cache_path_in(out_dir, entry_key): hash_entry
                  for entry_key, hash_entry in state.hash_cache().items() if os.path.exists(entry_key)}
        document: ParseCacheDocument = {
            "schema": state.CACHE_SCHEMA, "version": state.__version__,
            "entries": live, "empty": empty, "hashes": hashes}
        _write_atomic(os.path.join(out_dir, _PARSE_CACHE_FILE), json.dumps(document))
    except OSError:
        pass


_HASH_CHUNK = 1024 * 1024


def content_hash(path: str) -> str | None:
    try:
        stat_result = os.stat(path)
    except OSError:
        return None
    map_entry = state.hash_cache().get(path)
    trusted = state.PARSE_CACHE_READS or path in state.hashed_this_build()
    if (trusted and map_entry is not None and map_entry["mtime"] == stat_result.st_mtime_ns
            and map_entry["size"] == stat_result.st_size
            and map_entry["ctime"] == stat_result.st_ctime_ns):
        return map_entry["sha"]
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            while True:
                block = handle.read(_HASH_CHUNK)
                if not block:
                    break
                digest.update(block)
    except OSError:
        return None
    sha = digest.hexdigest()
    state.HASH_COUNT += 1
    state.hashed_this_build().add(path)
    state.hash_cache()[path] = {"mtime": stat_result.st_mtime_ns, "size": stat_result.st_size,
                               "ctime": stat_result.st_ctime_ns, "sha": sha}
    return sha


def content_pairs(repo: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for full in _indexable(repo):
        sha = content_hash(full)
        if sha is None:
            continue
        pairs.append((os.path.relpath(full, repo).replace(os.sep, "/"), sha))
    pairs.sort()
    return pairs


def content_root(repo: str) -> str:
    return _root_of(content_pairs(repo))


def _root_of(pairs: Sequence[tuple[str, str]]) -> str:
    digest = hashlib.sha256()
    for rel, sha in pairs:
        digest.update(rel.encode("utf-8", "surrogateescape"))
        digest.update(b"\0")
        digest.update(sha.encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _cached(path: str, kind: str, compute: Callable[[], JsonValue]) -> JsonValue:
    if state.NO_CACHE:
        state.PARSE_COUNT += 1
        state.PARSED_FILES.add(path)
        return compute()
    sha = content_hash(path)
    if sha is None:
        state.PARSE_COUNT += 1
        state.PARSED_FILES.add(path)
        return compute()
    lookup_key = f"{kind}\x1e{path}"
    if state.PARSE_CACHE_READS:
        map_entry = state.parse_cache().get(lookup_key)
        if map_entry is not None and map_entry["sha"] == sha:
            return map_entry["value"]
    entry_value = compute()
    state.PARSE_COUNT += 1
    state.PARSED_FILES.add(path)
    state.parse_cache()[lookup_key] = {"sha": sha, "value": entry_value}
    return entry_value


def _config(repo: str) -> JsonObject:
    path = os.path.join(repo, ".wawe.toml")
    if not os.path.exists(path):
        return {}
    body_text = _slurp(path, 64 * 1024)
    try:
        payload: JsonObject = tomllib.loads(body_text)
    except (tomllib.TOMLDecodeError, RecursionError):
        return {}
    tool_table = payload.get("tool")
    nested = tool_table.get("where-are-we") if isinstance(tool_table, dict) else None
    collected = payload.get("where-are-we") or nested or payload
    if not isinstance(collected, dict):
        return {}
    synonyms = payload.get("synonyms")
    if isinstance(synonyms, dict) and "synonyms" not in collected:
        collected = {**collected, "synonyms": synonyms}
    return collected


def config_synonyms(repo: str) -> dict[str, list[str]]:
    declared = _config(repo).get("synonyms")
    if not isinstance(declared, dict):
        return {}
    return {term: [str(alias) for alias in aliases]
            for term, aliases in declared.items() if isinstance(aliases, list)}


_SECRET_SHAPES = re.compile(
    r"(?<![A-Za-z0-9_-])"
    r"(?:AKIA[0-9A-Z]{16}"
    r"|ghp_[A-Za-z0-9]{20,}"
    r"|gh[opsu]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprse]-[A-Za-z0-9-]{10,}"
    r"|sk_(?:live|test)_[A-Za-z0-9]{10,}"
    r"|rk_(?:live|test)_[A-Za-z0-9]{10,}"
    r"|sk-(?:proj-)?[A-Za-z0-9_-]{20,}"
    r"|pypi-[A-Za-z0-9_-]{40,}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]+)?"
    r")")

_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL)

_B64_BLOB = re.compile(
    r"(?<![A-Za-z0-9+/=])"
    r"(?=[A-Za-z0-9+/]{40})"
    r"(?![A-Za-z0-9/]+(?![A-Za-z0-9+/=]))"
    r"[A-Za-z0-9+/]{40,}={0,2}")

_SECRET_URL = re.compile(
    r"(?i)\b([a-z][a-z0-9+.\-]*://[^\s/:@\"\']+):[^\s/@\"\']+@")

_KEY_SEG = r"[A-Za-z0-9]+"
_CREDENTIAL_WORD = (r"(?:secret|passw(?:or)?d|token|api[_-]?key|private[_-]?key"
                r"|credential|auth(?:orization)?)")
_SECRET_NAME = rf"(?:{_KEY_SEG}[_.\-])*{_CREDENTIAL_WORD}s?(?![A-Za-z0-9_.\-])"
_SECRET_KEY = rf"[\"']?{_SECRET_NAME}[\"']?"

_NOT_A_SECRET = re.compile(
    r"(?:True|False|None|null|nil|true|false"
    r"|str|int|bool|float|bytes|list|dict|set|tuple|Any|object"
    r"|string|number|boolean|integer)\Z")

_COUNTER_WORD = re.compile(
    r"(?i)(?:^|[_.\-])(?:count|counts|index|idx|ttl|seconds|secs|size|limit"
    r"|max|maximum|min|minimum|len|length|num|number|total|timeout|retries"
    r"|retry|attempts|depth|width|height|port|version)(?:[_.\-]|$)")
_A_NUMBER = re.compile(
    r"[-+]?(?:0[xXbBoO][0-9A-Fa-f_]+"
    r"|[0-9][0-9_]*(?:\.[0-9_]+)?(?:[eE][-+]?[0-9]+)?)\Z")

_BARE_VALUE = r"([^\s'\"(){}\[\],;\\]+(?=$|[\s,;'\"\\)}\]]))"

_SECRET_KEYED_QUOTED = re.compile(
    rf"(?i)({_SECRET_KEY}\s*[:=]\s*)"
    r"([\"'])((?:(?!\2)[^\n])*)(\2)")
_SECRET_KEYED_BARE_EQ = re.compile(
    rf"(?i)({_SECRET_KEY}[ \t]*=[ \t]*)" + _BARE_VALUE)
_SECRET_KEYED_BARE_COLON = re.compile(
    rf"(?im)(^[ \t]*(?:-[ \t]+)?{_SECRET_NAME}[ \t]*:[ \t]*)"
    + _BARE_VALUE + r"(?![ \t]*=)")


def _redact_quoted(map_doc: re.Match[str]) -> str:
    body_text = map_doc.group(3)
    if not body_text or _NOT_A_SECRET.match(body_text):
        return map_doc.group(0)
    return f"{map_doc.group(1)}{map_doc.group(2)}[redacted]{map_doc.group(4)}"


def _redact_bare(map_doc: re.Match[str]) -> str:
    lookup_key, entry_value = map_doc.group(1), map_doc.group(2)
    if _NOT_A_SECRET.match(entry_value):
        return map_doc.group(0)
    if _A_NUMBER.match(entry_value) and _COUNTER_WORD.search(lookup_key):
        return map_doc.group(0)
    return f"{lookup_key}[redacted]"


_CONTIGUOUS_KEY = "lines"


def redact_text(entry_value: str) -> str:
    collected = _PEM_BLOCK.sub("[redacted]", entry_value)
    collected = _PEM_BEGIN.sub("[redacted]", collected)
    collected = _PEM_END.sub("[redacted]", collected)
    collected = _SECRET_SHAPES.sub("[redacted]", collected)
    collected = _B64_BLOB.sub("[redacted]", collected)
    collected = _SECRET_URL.sub(r"\1:[redacted]@", collected)
    collected = _SECRET_KEYED_QUOTED.sub(_redact_quoted, collected)
    collected = _SECRET_KEYED_BARE_EQ.sub(_redact_bare, collected)
    return _SECRET_KEYED_BARE_COLON.sub(_redact_bare, collected)


def redact(entry_value: JsonValue, *, contiguous: bool = False) -> JsonValue:
    if isinstance(entry_value, str):
        return redact_text(entry_value)
    if isinstance(entry_value, list):
        return _redact_json_lines(entry_value) if contiguous else [redact(value_item) for value_item in entry_value]
    if isinstance(entry_value, dict):
        return {entry_key: (value_item if entry_key == _CONTIGUOUS_KEY and state.LINES_REDACTED
                    else redact(value_item, contiguous=contiguous or entry_key == _CONTIGUOUS_KEY))
                for entry_key, value_item in entry_value.items()}
    return entry_value


def redact_document(document: MapDocument) -> MapDocument:
    as_json: JsonValue = json.loads(json.dumps(document))
    redacted_document: MapDocument = json.loads(json.dumps(redact(as_json)))
    return redacted_document


def _redact_line(text_line: str, *, in_pem: bool) -> tuple[str, bool]:
    if in_pem:
        return "[redacted]", not _PEM_END.search(text_line)
    if _PEM_BEGIN.search(text_line) and not _PEM_END.search(text_line):
        return "[redacted]", True
    return redact_text(text_line), False


def redact_text_lines(item_list: Sequence[str]) -> list[str]:
    collected: list[str] = []
    in_pem = False
    for list_item in item_list:
        redacted_line, in_pem = _redact_line(list_item, in_pem=in_pem)
        collected.append(redacted_line)
    return collected


def _redact_json_lines(item_list: list[JsonValue]) -> list[JsonValue]:
    collected: list[JsonValue] = []
    in_pem = False
    for list_item in item_list:
        if isinstance(list_item, str):
            redacted_line, in_pem = _redact_line(list_item, in_pem=in_pem)
            collected.append(redacted_line)
        else:
            collected.append(redact(list_item))
    return collected


def _lines_matching(body_text: str, words: Iterable[str], limit: int = 4) -> list[str]:
    collected: list[str] = []
    for text_line in body_text.splitlines():
        low = text_line.lower()
        if any(word in low for word in words):
            collected.append(text_line.strip()[:130])
            if len(collected) >= limit:
                break
    return collected


SLURP_LIMIT = 400000


def _slurp(path: str, limit: int = SLURP_LIMIT) -> str:
    lookup_key = (path, limit)
    matched = _FILE_CACHE.get(lookup_key)
    if matched is not None:
        return matched
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            body_text = handle.read(limit)
    except OSError:
        body_text = ""
    if len(_FILE_CACHE) < FILE_CACHE_LIMIT:
        _FILE_CACHE[lookup_key] = body_text
    return body_text


MAX_FILES = int(os.getenv("WAWE_MAX_FILES", "40000"))


AST_LIMIT = 1024 * 1024


def _slurp_source(path: str, limit: int = AST_LIMIT) -> tuple[str, bool]:
    body_text = _slurp(path, limit)
    try:
        cut = os.path.getsize(path) > limit
    except OSError:
        cut = False
    if not cut:
        return body_text, False
    newline_at = body_text.rfind("\n")
    if newline_at > 0:
        body_text = body_text[:newline_at + 1]
    if path not in state.CUT_FILES:
        state.CUT_FILES.append(path)
    return body_text, True


def _ignores(root: str) -> list[str]:
    if root in _IGNORE_CACHE:
        return _IGNORE_CACHE[root]
    pats: list[str] = []
    strict: list[str] = []
    for symbol_name in (".wawe-ignore", ".gitignore"):
        file_path = os.path.join(root, symbol_name)
        if not os.path.exists(file_path):
            continue
        try:
            with open(file_path, encoding="utf-8", errors="replace", newline=None) as handle:
                for raw_line in handle:
                    text_line = raw_line.strip()
                    if text_line and not text_line.startswith("#"):
                        pats.append(text_line.rstrip("/"))
        except OSError:
            continue
        if symbol_name == ".wawe-ignore":
            strict = list(pats)
            break
    _IGNORE_CACHE[root] = pats
    _IGNORE_CACHE[root + "\x00strict"] = strict
    return pats


_ESCAPED_NOTE = ("something in this tree was not read: a symlink that resolves "
                 "outside the repository (a link that leaves the repository is "
                 "not part of it, and what is on the other end has no business "
                 "in a map that gets committed and pasted into prompts), or a "
                 "file that is not a regular file, such as a pipe or a device")


def _unreadable(path: str, real_root: str) -> bool:
    lookup_key = (real_root, path)
    matched = _LINK_CACHE.get(lookup_key)
    if matched is not None:
        return matched
    collected = False
    try:
        stat_result = os.lstat(path)
    except OSError:
        collected = True
    else:
        if stat.S_ISLNK(stat_result.st_mode):
            try:
                real = os.path.realpath(path)
                collected = not (real == real_root
                           or real.startswith(real_root + os.sep))
                if not collected:
                    collected = not stat.S_ISREG(os.stat(path).st_mode)
            except OSError:
                collected = True
        else:
            collected = not stat.S_ISREG(stat_result.st_mode)
    _LINK_CACHE[lookup_key] = collected
    return collected


def _tree(root: str) -> Iterator[tuple[str, list[str], list[str]]]:
    real_root = os.path.realpath(root)
    visited = 0
    tracked_files, tracked_dirs = _tracked(root)
    for base, dirs, files in os.walk(root):
        dirs[:] = [dir_name for dir_name in dirs if not skipped(base, dir_name)]
        tracked_here = files
        if tracked_files:
            location = os.path.relpath(base, root)
            prefix = "" if location == "." else location + "/"
            dirs[:] = [directory for directory in dirs if prefix + directory in tracked_dirs]
            tracked_here = [file_entry for file_entry in files if prefix + file_entry in tracked_files]
        kept = [file_path for file_path in tracked_here if not _unreadable(os.path.join(base, file_path), real_root)]
        if len(kept) != len(tracked_here) and _ESCAPED_NOTE not in TRUNCATED:
            TRUNCATED.append(_ESCAPED_NOTE)
        visited += len(dirs) + len(kept)
        yield base, dirs, kept
        if visited >= MAX_FILES:
            note = (f"a tree walk stopped after {MAX_FILES} entries under "
                    f"{root}: raise WAWE_MAX_FILES or add to .wawe-ignore; "
                    f"what was reached is mapped and the rest is not")
            if note not in TRUNCATED:
                TRUNCATED.append(note)
            return


def _ignored(rel: str, pats: list[str]) -> bool:
    for path_item in pats:
        if path_item.startswith("/"):
            if fnmatch.fnmatch(rel, path_item[1:]) or fnmatch.fnmatch(rel, path_item[1:] + "/*"):
                return True
            continue
        if fnmatch.fnmatch(rel, path_item) or fnmatch.fnmatch(rel, path_item + "/*") \
                or fnmatch.fnmatch(os.path.basename(rel), path_item):
            return True
    return False


def _tracked(root: str) -> tuple[frozenset[str], frozenset[str]]:
    if root in _TRACKED_CACHE:
        return _TRACKED_CACHE[root]
    files: set[str] = set()
    dirs: set[str] = set()
    try:
        collected = subprocess.run(["git", "-C", root, "ls-files", "-z"],
                             capture_output=True, timeout=30, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        collected = b""
    for raw_text in collected.split(b"\0"):
        if not raw_text:
            continue
        rel = raw_text.decode("utf-8", "replace")
        files.add(rel)
        parent = os.path.dirname(rel)
        while parent:
            if parent in dirs:
                break
            dirs.add(parent)
            parent = os.path.dirname(parent)
    _TRACKED_CACHE[root] = (frozenset(files), frozenset(dirs))
    return _TRACKED_CACHE[root]


def _indexable(root: str) -> Iterator[str]:
    base_repo = os.getenv("AGENT_REPO", root)
    pats = _ignores(base_repo)
    strict = _IGNORE_CACHE.get(base_repo + "\x00strict") or []
    overridable = bool(pats) and pats != strict
    keep_files, keep_dirs = (_tracked(base_repo) if overridable
                             else (frozenset(), frozenset()))

    def _blocked(rel: str, tracked: frozenset[str]) -> bool:
        if not _ignored(rel, pats):
            return False
        if _ignored(rel, strict):
            return True
        return rel not in tracked

    for base, dirs, files in _tree(root):
        if pats:
            dirs[:] = [dir_name for dir_name in dirs
                       if not _blocked(os.path.relpath(os.path.join(base, dir_name),
                                                       base_repo), keep_dirs)]
        for file_path in files:
            full = os.path.join(base, file_path)
            if pats and _blocked(os.path.relpath(full, base_repo), keep_files):
                continue
            yield full


def _walk(root: str, want: str) -> list[str]:
    lookup_key = (root, want)
    if lookup_key in _WALK_CACHE:
        return _WALK_CACHE[lookup_key]
    hits: list[str] = []
    base_repo = os.getenv("AGENT_REPO", root)
    for full in _indexable(root):
        if not os.path.basename(full).endswith(want):
            continue
        hits.append(full)
        if len(hits) >= MAX_FILES:
            note = (f"the file walk stopped at {MAX_FILES} files under "
                    f"{base_repo}: raise WAWE_MAX_FILES or add to "
                    f".wawe-ignore; what is below that count is mapped and "
                    f"the rest is not")
            if note not in TRUNCATED:
                TRUNCATED.append(note)
            _WALK_CACHE[lookup_key] = sorted(hits)
            return _WALK_CACHE[lookup_key]
    _WALK_CACHE[lookup_key] = sorted(hits)
    return _WALK_CACHE[lookup_key]


def fingerprint(repo: str) -> str:
    heading = ""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        heading = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=15, check=False).stdout.strip()
    newest = 0
    for full in _indexable(repo):
        try:
            newest = max(newest, os.stat(full).st_mtime_ns)
        except OSError:
            continue
    return f"{heading}:{newest}"


_fingerprint = fingerprint


def _manifest(repo: str) -> JsonObject:
    path = os.path.join(repo, ".framework-map.json")
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as handle:
                return _object_or_empty(load_json(handle))
        except (OSError, ValueError):
            return {}
    for symbol_name in ("README.md", "readme.md", "docs/README.md"):
        file_path = os.path.join(repo, symbol_name)
        if not os.path.exists(file_path):
            continue
        body_text = _slurp(file_path, 1024 * 1024)
        match = re.search(r"```framework-map\s*(.+?)```", body_text, re.DOTALL)
        if match:
            try:
                return _object_or_empty(parse_json(match.group(1)))
            except ValueError:
                return {}
    return {}


def _object_or_empty(stored: JsonValue) -> JsonObject:
    return stored if isinstance(stored, dict) else {}


def _looks_like_suite(repo: str) -> bool:
    root = os.path.abspath(repo)
    try:
        for current, dirs, files in os.walk(root):
            depth = current[len(root):].count(os.sep)
            dirs[:] = [dir_name for dir_name in dirs if not dir_name.startswith(".") and dir_name not in ("node_modules", "venv", ".venv", "dist", "build")]
            if os.path.basename(current) in ("steps", "step_defs", "step_definitions"):
                return True
            if any(file_path.endswith(".feature") for file_path in files):
                return True
            if depth >= MAX_IMPORT_DEPTH:
                dirs[:] = []
    except OSError:
        return False
    return False


def _product_roots() -> list[str]:
    repo0 = os.getenv("AGENT_REPO", "/work")
    stated = _manifest(repo0).get("product_src") or []
    if isinstance(stated, str):
        stated = [stated]
    if stated and isinstance(stated, list):
        return [element for element in stated if element and isinstance(element, str)]
    raw_text = os.getenv("PRODUCT_SRC", "")
    if raw_text.strip().lower() in ("none", "-", "off"):
        return []
    if raw_text:
        return [member for member in re.split(r"[:,]", raw_text) if member]
    repo = os.getenv("AGENT_REPO", "/work")
    if not _looks_like_suite(repo):
        return []
    collected: list[str] = []
    for parent in (os.path.dirname(os.path.abspath(repo)), "/checkout"):
        if not os.path.isdir(parent):
            continue
        for symbol_name in sorted(os.listdir(parent))[:40]:
            cand = os.path.join(parent, symbol_name, "src")
            if os.path.isdir(cand):
                collected.append(cand)
    return collected[:6]
