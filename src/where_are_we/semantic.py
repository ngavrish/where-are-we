from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import os
import sqlite3
import sys
from typing import TYPE_CHECKING, BinaryIO, Protocol, Self

from where_are_we._mapper.walk import _write_atomic
from where_are_we.model import Chunk, JsonObject, JsonValue, ScoredChunk, TokenCounter, query_rows

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator


class FloatArray(Protocol):
    def __getitem__(self, index: int) -> FloatArray: ...
    def __len__(self) -> int: ...
    def __float__(self) -> float: ...
    def __neg__(self) -> FloatArray: ...
    def __add__(self, other: float | FloatArray) -> FloatArray: ...
    def __mul__(self, other: float | FloatArray) -> FloatArray: ...
    def __truediv__(self, other: float | FloatArray) -> FloatArray: ...
    def __itruediv__(self, other: float | FloatArray) -> Self: ...
    def __matmul__(self, other: FloatArray) -> FloatArray: ...
    def tobytes(self) -> bytes: ...
    def copy(self) -> FloatArray: ...


class IndexArray(Protocol):
    def __getitem__(self, index: slice) -> IndexArray: ...
    def __iter__(self) -> Iterator[int]: ...


class NumpyModule(Protocol):
    def array(self, vectors: list[FloatArray] | FloatArray, dtype: str) -> FloatArray: ...
    def asarray(self, vector: FloatArray, dtype: str) -> FloatArray: ...
    def frombuffer(self, buffer: bytes, dtype: str, count: int) -> FloatArray: ...
    def stack(self, arrays: list[FloatArray]) -> FloatArray: ...
    def argsort(self, scores: FloatArray) -> IndexArray: ...
    def load(self, path: str) -> FloatArray: ...
    def save(self, handle: BinaryIO, matrix: FloatArray) -> None: ...


class LinalgModule(Protocol):
    def norm(self, vectors: FloatArray, *, axis: int | None = None, keepdims: bool = False) -> FloatArray: ...


class Embedder(Protocol):
    def embed(self, texts: list[str]) -> Iterable[FloatArray]: ...


class Reranker(Protocol):
    def rerank(self, query: str, texts: list[str]) -> Iterable[float]: ...


class FastembedModule(Protocol):
    TextEmbedding: Callable[[str], Embedder]


class CrossEncoderModule(Protocol):
    TextCrossEncoder: Callable[[str], Reranker]


_SEMANTIC_OFF = os.getenv("WAWE_SEMANTIC", "").strip().lower() in {
    "0", "off", "no", "false"}
SEMANTIC_LIBRARIES_PRESENT = False
RERANKER_PRESENT = False
fastembed_module: FastembedModule | None = None
numpy_module: NumpyModule | None = None
linalg_module: LinalgModule | None = None
cross_encoder_module: CrossEncoderModule | None = None
if not _SEMANTIC_OFF:
    try:
        fastembed_module = importlib.import_module("fastembed")
        numpy_module = importlib.import_module("numpy")
        linalg_module = importlib.import_module("numpy.linalg")
    except ImportError:
        pass
    else:
        SEMANTIC_LIBRARIES_PRESENT = True
    try:
        cross_encoder_module = importlib.import_module("fastembed.rerank.cross_encoder")
    except ImportError:
        pass
    else:
        RERANKER_PRESENT = True

INDEX_MATRIX = "semantic_index.npy"
INDEX_CHUNKS = "semantic_index.json"
_BI_MODEL = os.getenv("WAWE_EMBED_MODEL") or "BAAI/bge-small-en-v1.5"
_CROSS_MODEL = os.getenv("WAWE_RERANK_MODEL") or "Xenova/ms-marco-MiniLM-L-6-v2"
EMBED_CACHE = os.getenv("WAWE_EMBED_CACHE", "")

_EMBEDDERS: dict[str, Embedder] = {}
_RERANKERS: dict[str, Reranker] = {}
_WARNED: set[str] = set()


def available() -> bool:
    if _SEMANTIC_OFF:
        return False
    return SEMANTIC_LIBRARIES_PRESENT


def token_counter() -> TokenCounter | None:
    return None


def _numpy() -> NumpyModule:
    if numpy_module is None:
        raise ImportError("numpy is not installed")
    return numpy_module


def _norm(vectors: FloatArray, *, axis: int | None = None, keepdims: bool = False) -> FloatArray:
    if linalg_module is None:
        raise ImportError("numpy is not installed")
    return linalg_module.norm(vectors, axis=axis, keepdims=keepdims)


def _embedder() -> Embedder:
    if "bi" not in _EMBEDDERS:
        if fastembed_module is None:
            raise ImportError("fastembed is not installed")
        _EMBEDDERS["bi"] = fastembed_module.TextEmbedding(_BI_MODEL)
    return _EMBEDDERS["bi"]


def _reranker() -> Reranker:
    if "cross" not in _RERANKERS:
        if cross_encoder_module is None:
            raise ImportError("fastembed.rerank.cross_encoder is not installed")
        _RERANKERS["cross"] = cross_encoder_module.TextCrossEncoder(_CROSS_MODEL)
    return _RERANKERS["cross"]


def _split_sections(content: str) -> list[tuple[str, str]]:
    collected: list[tuple[str, str]] = []
    heading = ""
    body_text: list[str] = []
    for text_line in content.splitlines():
        if text_line.startswith("#") and text_line.lstrip("#").startswith(" "):
            if heading or body_text:
                collected.append((heading, "\n".join(body_text)))
            heading, body_text = text_line.strip(), []
        else:
            body_text.append(text_line)
    collected.append((heading, "\n".join(body_text)))
    return [(heading_text, block) for heading_text, block in collected if (heading_text + block).strip()]


def _chunks_of(symbol_name: str, path: str, piece: int = 2400) -> list[Chunk]:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            content = handle.read()
    except OSError:
        return []
    sections = (_split_sections(content) if path.endswith((".md", ".mdc"))
                else [("", content)])
    collected: list[Chunk] = []
    for heading, body_text in sections:
        pieces: list[str] = []
        buffer_text = ""
        for para in body_text.split("\n\n"):
            if buffer_text and len(buffer_text) + len(para) > piece:
                pieces.append(buffer_text)
                buffer_text = para
            else:
                buffer_text = (buffer_text + "\n\n" + para) if buffer_text else para
        if buffer_text.strip():
            pieces.append(buffer_text)
        for index, segment in enumerate(pieces):
            title = heading or os.path.basename(path)
            if len(pieces) > 1:
                title = f"{title} ({index + 1}/{len(pieces)})"
            collected.append(Chunk(source=symbol_name, path=path, title=title,
                                   text=segment.strip()))
    return collected


_CORPUS_EXTS = (".md", ".mdc", ".txt", ".py", ".ts", ".tsx", ".js", ".jsx",
                ".go", ".java", ".sh", ".feature")
_CORPUS_FILE_CAP = 200_000
_CORPUS_SKIP_DIRS = {"node_modules", ".git", "dist", "build", "__pycache__",
                     ".venv", "coverage"}


def _walk(symbol_name: str, root: str) -> list[Chunk]:
    if os.path.isfile(root):
        return _chunks_of(symbol_name, root)
    collected: list[str] = []
    for base, dirs, files in os.walk(root):
        dirs[:] = [dir_name for dir_name in dirs if dir_name not in _CORPUS_SKIP_DIRS]
        for file_path in sorted(files):
            path = os.path.join(base, file_path)
            if not file_path.endswith(_CORPUS_EXTS):
                continue
            try:
                if os.path.getsize(path) > _CORPUS_FILE_CAP:
                    continue
            except OSError:
                continue
            collected.append(path)
    chunks: list[Chunk] = []
    for path in sorted(collected):
        chunks.extend(_chunks_of(symbol_name, path))
    return chunks


def build_index(out_dir: str, corpora: list[tuple[str, str]]) -> str:
    if _SEMANTIC_OFF:
        return "semantic index skipped: WAWE_SEMANTIC is off"
    if not available():
        return "semantic index skipped: fastembed is not installed"
    chunks: list[Chunk] = []
    for symbol_name, root in corpora:
        chunks.extend(_walk(symbol_name, root))
    if not chunks:
        return "semantic index skipped: nothing to embed"
    identity: list[tuple[str, str, str]] = [
        (char_item["source"], char_item["title"], char_item["text"]) for char_item in chunks]
    fingerprint = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
    meta_path = os.path.join(out_dir, INDEX_CHUNKS)
    try:
        with open(meta_path, encoding="utf-8") as handle:
            if _index_payload(handle.read()).get("fingerprint") == fingerprint:
                return f"semantic index current ({len(chunks)} chunks)"
    except (OSError, ValueError):
        pass
    os.makedirs(out_dir, exist_ok=True)
    texts = [f"{candidate['title']}\n{candidate['text']}" for candidate in chunks]
    matrix = _embed_cached(texts)
    matrix /= (_norm(matrix, axis=1, keepdims=True) + 1e-9)
    matrix_path = os.path.join(out_dir, INDEX_MATRIX)
    tmp_matrix = f"{matrix_path}.{os.getpid()}.tmp"
    try:
        with open(tmp_matrix, "wb") as handle:
            _numpy().save(handle, matrix)
        os.replace(tmp_matrix, matrix_path)
    except OSError:
        with contextlib.suppress(OSError):
            os.remove(tmp_matrix)
        raise
    meta: JsonObject = {"fingerprint": fingerprint, "model": _BI_MODEL,
                        "chunks": [_chunk_json(chunk) for chunk in chunks]}
    _write_atomic(meta_path, json.dumps(meta, ensure_ascii=False))
    return f"semantic index built: {len(chunks)} chunks from {len(corpora)} corpus(es)"


def _chunk_json(chunk: Chunk) -> JsonObject:
    return {"source": chunk["source"], "path": chunk["path"], "title": chunk["title"], "text": chunk["text"]}


def _index_payload(raw_text: str) -> JsonObject:
    payload: JsonValue = json.loads(raw_text)
    if isinstance(payload, dict):
        return payload
    return {}


def _loaded_chunks(payload: JsonObject) -> list[Chunk]:
    stored = payload.get("chunks")
    if not isinstance(stored, list):
        return []
    loaded: list[Chunk] = []
    for stored_chunk in stored:
        if not isinstance(stored_chunk, dict):
            continue
        source, path = stored_chunk.get("source"), stored_chunk.get("path")
        title, body_text = stored_chunk.get("title"), stored_chunk.get("text")
        if (isinstance(source, str) and isinstance(path, str)
                and isinstance(title, str) and isinstance(body_text, str)):
            loaded.append(Chunk(source=source, path=path, title=title, text=body_text))
    return loaded


def _embed_cached(texts: list[str]) -> FloatArray:
    cache_path = EMBED_CACHE
    if not cache_path:
        return _numpy().array(list(_embedder().embed(texts)), dtype="float32")
    try:
        return _embed_with_cache(cache_path, texts)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"embed cache unavailable, embedding without it: {exc}",
              file=sys.stderr)
        return _numpy().array(list(_embedder().embed(texts)), dtype="float32")


def _embed_with_cache(cache_path: str, texts: list[str]) -> FloatArray:
    keys = [hashlib.sha256((_BI_MODEL + "\x00" + token_text).encode()).hexdigest()
            for token_text in texts]
    con = sqlite3.connect(cache_path, timeout=30)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE IF NOT EXISTS vec "
                    "(key TEXT PRIMARY KEY, dim INTEGER, blob BLOB)")
        have: dict[str, FloatArray] = {}
        for index in range(0, len(keys), 500):
            batch = keys[index:index + 500]
            for stored_row in query_rows(
                    con, "SELECT key, dim, blob FROM vec "
                    "WHERE key IN (SELECT value FROM json_each(?))",
                    (json.dumps(batch),)):
                match stored_row:
                    case (str() as lookup_key, int() as dim, bytes() as blob):
                        have[lookup_key] = _numpy().frombuffer(blob, dtype="float32", count=dim)
        missing = [index for index, key_item in enumerate(keys) if key_item not in have]
        if missing:
            fresh = list(_embedder().embed([texts[index] for index in missing]))
            map_rows = []
            for index, vec in zip(missing, fresh, strict=False):
                array_items = _numpy().asarray(vec, dtype="float32")
                have[keys[index]] = array_items
                map_rows.append((keys[index], len(array_items), array_items.tobytes()))
            con.executemany("INSERT OR REPLACE INTO vec VALUES (?,?,?)", map_rows)
            con.commit()
    finally:
        con.close()
    return _numpy().stack([_numpy().array(have[entry_key], dtype="float32") for entry_key in keys])


def _descending_score(chunk: ScoredChunk) -> float:
    return -chunk["score"]


def search(out_dir: str, query: str, count: int = 6,
           *, rerank: bool = True) -> list[ScoredChunk]:
    if not available():
        return []
    try:
        matrix = _numpy().load(os.path.join(out_dir, INDEX_MATRIX))
        with open(os.path.join(out_dir, INDEX_CHUNKS), encoding="utf-8") as handle:
            chunks = _loaded_chunks(_index_payload(handle.read()))
    except (OSError, ValueError, EOFError) as exc:
        if "corrupt_index" not in _WARNED:
            print(f"semantic index unreadable, answering without it: {exc}",
                  file=sys.stderr)
            _WARNED.add("corrupt_index")
        return []
    if len(chunks) != len(matrix):
        return []
    query_text = _numpy().array(list(_embedder().embed([query])), dtype="float32")[0]
    query_text /= (_norm(query_text) + 1e-9)
    sims = matrix @ query_text
    wide = min(len(chunks), max(count * 5, 30))
    order = _numpy().argsort(-sims)[:wide]
    picked = [ScoredChunk(source=chunks[index]["source"], path=chunks[index]["path"],
                          title=chunks[index]["title"], text=chunks[index]["text"],
                          score=float(sims[index])) for index in order]
    if rerank and len(picked) > count:
        with contextlib.suppress(OSError, ImportError, RuntimeError, ValueError):
            texts = [f"{candidate['title']}\n{candidate['text']}"[:2000] for candidate in picked]
            scores = list(_reranker().rerank(query, texts))
            for candidate, string_item in zip(picked, scores, strict=False):
                candidate["score"] = float(string_item)
            picked.sort(key=_descending_score)
    return picked[:count]


def cluster(texts: list[str], threshold: float = 0.82) -> list[list[int]]:
    if not available() or not texts:
        return [[index] for index in range(len(texts))]
    map_doc = _numpy().array(list(_embedder().embed(texts)), dtype="float32")
    map_doc /= (_norm(map_doc, axis=1, keepdims=True) + 1e-9)
    groups: list[list[int]] = []
    centroids: list[FloatArray] = []
    for index in range(len(texts)):
        best, best_sim = -1, threshold
        for group, candidate in enumerate(centroids):
            sim = float(map_doc[index] @ candidate)
            if sim >= best_sim:
                best, best_sim = group, sim
        if best < 0:
            groups.append([index])
            centroids.append(map_doc[index].copy())
        else:
            groups[best].append(index)
            number = len(groups[best])
            centroids[best] = (centroids[best] * (number - 1) + map_doc[index]) / number
            centroids[best] /= (_norm(centroids[best]) + 1e-9)
    return groups
