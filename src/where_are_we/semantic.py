"""The semantic half of the map: local embeddings, no service, no database.

The keyword ask answers when the asker knows the words the map used. The
sessions that pay the most do not: they ask "how do I close the values
dropdown" and the section says "dismiss an open picker". A local embedding
index closes that gap - built next to the map as two flat files, a float32
matrix and a JSON of chunks, rebuilt only when the sources' content hash
moves. At this scale (thousands of chunks, 384 dims) a numpy dot product IS
the vector database; anything heavier is dependencies looking for a job.

Models are fastembed's ONNX ones, small enough for a CPU container:
  - bi-encoder  BAAI/bge-small-en-v1.5   (~130 MB)  recall
  - cross-encoder Xenova/ms-marco-MiniLM-L-6-v2 (~90 MB) precision on top
Both load lazily and only if the `fastembed` package is present; without it
every entry point degrades to "no index", and the keyword path stands alone,
which is exactly what it did before this module existed.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import sys

from where_are_we._mapper.walk import _write_atomic

# And turning the semantic side off is a switch of its own, because that is what
# it is: a state, not the absence of a model name. A deployment that does not
# want to pay for embeddings - measured at 2.3-5.3s a `find` against 1.0s, and
# eleven map servers starting at once that never finished starting - says so
# here, and every reader below asks available() rather than guessing from a
# name. Off, 0, no and false all mean off; anything else means on.
_SEMANTIC_OFF = os.getenv("WAWE_SEMANTIC", "").strip().lower() in {
    "0", "off", "no", "false"}
SEMANTIC_LIBRARIES_PRESENT = False
RERANKER_PRESENT = False
if not _SEMANTIC_OFF:
    try:
        from fastembed import TextEmbedding
        from numpy import argsort, array, asarray, frombuffer, stack
        from numpy import load as load_array
        from numpy import save as save_array
        from numpy.linalg import norm
    except ImportError:
        pass
    else:
        SEMANTIC_LIBRARIES_PRESENT = True
    try:
        from fastembed.rerank.cross_encoder import TextCrossEncoder
    except ImportError:
        pass
    else:
        RERANKER_PRESENT = True

INDEX_MATRIX = "semantic_index.npy"
INDEX_CHUNKS = "semantic_index.json"
# Empty is not a value. `os.getenv(name, default)` hands back the default only
# when the variable is absent, so a name set to "" travelled on as the name of a
# model and reached fastembed, which said `Model  is not supported` and took the
# process with it. An empty setting here means the same as an unset one.
_BI_MODEL = os.getenv("WAWE_EMBED_MODEL") or "BAAI/bge-small-en-v1.5"
_CROSS_MODEL = os.getenv("WAWE_RERANK_MODEL") or "Xenova/ms-marco-MiniLM-L-6-v2"
# One sqlite file to keep embeddings in between runs, or "" for no cache. Read
# beside the two model names it belongs with rather than in the middle of the
# function that embeds.
EMBED_CACHE = os.getenv("WAWE_EMBED_CACHE", "")

_MODELS: dict[str, object] = {}
# One warning per process, not one per call: `search()` runs inside the MCP
# request loop, and a session that keeps asking would otherwise get the same
# stderr line on every question.
_WARNED: set[str] = set()


def available() -> bool:
    if _SEMANTIC_OFF:
        return False
    return SEMANTIC_LIBRARIES_PRESENT


def token_counter():
    """`(name, count)` for an exact token count, or None to estimate one.

    `--cost` reports what each section of the map costs, and a token figure
    is worth more than a byte figure to anyone deciding what to carry. This
    is the one place that says whether an exact one is available.

    Today it never is. The tokenizer this project could reach lives inside a
    fastembed model, and constructing one downloads roughly 130 MB the first
    time; a report on what a file costs is not allowed to fetch a model
    behind the caller's back, and a tokenizer for a different model than the
    reader's would be a precise wrong answer, which is worse than an honest
    division. So `--cost` divides by four and labels the column `estimate`.

    When an extra does ship a tokenizer that is already on the machine, this
    function returns its name and a callable that counts a string, and the
    label follows from that name with nothing else to change.
    """
    return


def _embedder():
    if "bi" not in _MODELS:
        _MODELS["bi"] = TextEmbedding(_BI_MODEL)
    return _MODELS["bi"]


def _reranker():
    if "cross" not in _MODELS:
        if not RERANKER_PRESENT:
            raise ImportError("fastembed.rerank.cross_encoder is not installed")
        _MODELS["cross"] = TextCrossEncoder(_CROSS_MODEL)
    return _MODELS["cross"]


def _split_sections(content: str) -> list[tuple[str, str]]:
    """(heading, body) per markdown section; the preamble rides under ''."""
    collected, heading, body_text = [], "", []
    for text_line in content.splitlines():
        if text_line.startswith("#") and text_line.lstrip("#").startswith(" "):
            if heading or body_text:
                collected.append((heading, "\n".join(body_text)))
            heading, body_text = text_line.strip(), []
        else:
            body_text.append(text_line)
    collected.append((heading, "\n".join(body_text)))
    return [(heading_text, block) for heading_text, block in collected if (heading_text + block).strip()]


def _chunks_of(symbol_name: str, path: str, piece: int = 2400) -> list[dict]:
    """One source file into chunks: markdown by section, anything else whole,
    and any body over `piece` characters split on blank lines."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            content = handle.read()
    except OSError:
        return []
    sections = (_split_sections(content) if path.endswith((".md", ".mdc"))
                else [("", content)])
    collected = []
    for heading, body_text in sections:
        pieces, buffer_text = [], ""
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
            collected.append({"source": symbol_name, "path": path, "title": title,
                        "text": segment.strip()})
    return collected


# What a corpus may hold. Docs, and source: a product tree handed over as a
# corpus is code, and "which component renders the values dropdown" is the
# question a UI session pays twenty Reads to answer without it. Chunking by
# blank lines works on source the way it works on prose - functions and
# blocks separate on empty lines - and the size cap keeps a bundled artifact
# or a lockfile from flooding the index.
_CORPUS_EXTS = (".md", ".mdc", ".txt", ".py", ".ts", ".tsx", ".js", ".jsx",
                ".go", ".java", ".sh", ".feature")
_CORPUS_FILE_CAP = 200_000
_CORPUS_SKIP_DIRS = {"node_modules", ".git", "dist", "build", "__pycache__",
                     ".venv", "coverage"}


def _walk(symbol_name: str, root: str) -> list[dict]:
    """A corpus argument is a file or a directory of doc and source files."""
    if os.path.isfile(root):
        return _chunks_of(symbol_name, root)
    collected = []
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
    chunks = []
    for path in sorted(collected):
        chunks.extend(_chunks_of(symbol_name, path))
    return chunks


def build_index(out_dir: str, corpora: list[tuple[str, str]]) -> str:
    """Embed every corpus into out_dir; a content hash makes rebuilds free.

    Returns a one-line summary for the build log.
    """
    if _SEMANTIC_OFF:
        return "semantic index skipped: WAWE_SEMANTIC is off"
    if not available():
        return "semantic index skipped: fastembed is not installed"
    chunks = []
    for symbol_name, root in corpora:
        chunks.extend(_walk(symbol_name, root))
    if not chunks:
        return "semantic index skipped: nothing to embed"
    fingerprint = hashlib.sha256(
        json.dumps([(char_item["source"], char_item["title"], char_item["text"]) for char_item in chunks],
                   ensure_ascii=False).encode()).hexdigest()
    meta_path = os.path.join(out_dir, INDEX_CHUNKS)
    try:
        with open(meta_path, encoding="utf-8") as handle:
            if (json.load(handle) or {}).get("fingerprint") == fingerprint:
                return f"semantic index current ({len(chunks)} chunks)"
    except (OSError, ValueError):
        pass
    os.makedirs(out_dir, exist_ok=True)
    texts = [f"{candidate['title']}\n{candidate['text']}" for candidate in chunks]
    matrix = _embed_cached(texts)
    matrix /= (norm(matrix, axis=1, keepdims=True) + 1e-9)
    # Both replaced rather than written in place, and the matrix first, so a
    # reader never meets a half-written index. save_array's own open(..., "wb")
    # truncates, and a zero-byte .npy is what makes load_array raise EOFError,
    # which search()'s except (OSError, ValueError) does not catch: a build
    # rewriting the index while a session asked it took the MCP server down
    # for the rest of that session.
    matrix_path = os.path.join(out_dir, INDEX_MATRIX)
    tmp_matrix = f"{matrix_path}.{os.getpid()}.tmp"
    try:
        with open(tmp_matrix, "wb") as handle:
            save_array(handle, matrix)
        os.replace(tmp_matrix, matrix_path)
    except OSError:
        with contextlib.suppress(OSError):
            os.remove(tmp_matrix)
        raise
    _write_atomic(meta_path, json.dumps(
        {"fingerprint": fingerprint, "model": _BI_MODEL, "chunks": chunks},
        ensure_ascii=False))
    return f"semantic index built: {len(chunks)} chunks from {len(corpora)} corpus(es)"


# An embedding never changes for the same text and the same model, and a
# run's index is rebuilt from scratch in a fresh RUN_DIR every time - so on a
# stack where the product source and the rules corpus barely move between
# runs, five and a half of the six minutes of every index build were spent
# recomputing vectors that were computed yesterday. The cache is sqlite -
# already in the stdlib, one file, its own locking - keyed by (model, text
# hash), living wherever WAWE_EMBED_CACHE points (unset = no cache, exactly
# the old behavior). It stores raw vectors; normalization stays the caller's.
def _embed_cached(texts: list):
    cache_path = EMBED_CACHE
    if not cache_path:
        return array(list(_embedder().embed(texts)), dtype="float32")
    try:
        return _embed_with_cache(cache_path, texts)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"embed cache unavailable, embedding without it: {exc}",
              file=sys.stderr)
        return array(list(_embedder().embed(texts)), dtype="float32")


def _embed_with_cache(cache_path: str, texts: list):
    keys = [hashlib.sha256((_BI_MODEL + "\x00" + token_text).encode()).hexdigest()
            for token_text in texts]
    con = sqlite3.connect(cache_path, timeout=30)
    try:
        # WAL lets a reader through while this connection holds the write
        # lock, and survives a killed build's stale -journal better than
        # the default rollback journal.
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE IF NOT EXISTS vec "
                    "(key TEXT PRIMARY KEY, dim INTEGER, blob BLOB)")
        have = {}
        for index in range(0, len(keys), 500):
            batch = keys[index:index + 500]
            for lookup_key, dim, blob in con.execute(
                    "SELECT key, dim, blob FROM vec "
                    "WHERE key IN (SELECT value FROM json_each(?))",
                    (json.dumps(batch),)):
                have[lookup_key] = frombuffer(blob, dtype="float32", count=dim)
        missing = [index for index, key_item in enumerate(keys) if key_item not in have]
        if missing:
            fresh = list(_embedder().embed([texts[index] for index in missing]))
            map_rows = []
            for index, vec in zip(missing, fresh, strict=False):
                array_items = asarray(vec, dtype="float32")
                have[keys[index]] = array_items
                map_rows.append((keys[index], len(array_items), array_items.tobytes()))
            con.executemany("INSERT OR REPLACE INTO vec VALUES (?,?,?)", map_rows)
            con.commit()
    finally:
        con.close()
    return stack([array(have[entry_key], dtype="float32") for entry_key in keys])


def search(out_dir: str, query: str, count: int = 6,
           *, rerank: bool = True) -> list[dict]:
    """Top-`count` chunks for the query: bi-encoder recall, cross-encoder precision.

    Returns [] when there is no index or no library - the caller's keyword
    path is the fallback, not an error.
    """
    if not available():
        return []
    try:
        matrix = load_array(os.path.join(out_dir, INDEX_MATRIX))
        with open(os.path.join(out_dir, INDEX_CHUNKS), encoding="utf-8") as handle:
            chunks = (json.load(handle) or {}).get("chunks") or []
    except (OSError, ValueError, EOFError) as exc:
        # A build rewriting the index mid-read (or a zero-byte file, which
        # is exactly the state `save_array`'s own `open(..., "wb")` creates
        # before it has written anything) is not an error for the caller:
        # the keyword answer stands alone, the same as "no index at all".
        if "corrupt_index" not in _WARNED:
            print(f"semantic index unreadable, answering without it: {exc}",
                  file=sys.stderr)
            _WARNED.add("corrupt_index")
        return []
    if len(chunks) != len(matrix):
        return []
    query_text = array(list(_embedder().embed([query])), dtype="float32")[0]
    query_text /= (norm(query_text) + 1e-9)
    sims = matrix @ query_text
    wide = min(len(chunks), max(count * 5, 30))
    order = argsort(-sims)[:wide]
    picked = [dict(chunks[index], score=float(sims[index])) for index in order]
    if rerank and len(picked) > count:
        with contextlib.suppress(OSError, ImportError, RuntimeError, ValueError):
            texts = [f"{candidate['title']}\n{candidate['text']}"[:2000] for candidate in picked]
            scores = list(_reranker().rerank(query, texts))
            for candidate, string_item in zip(picked, scores, strict=False):
                candidate["score"] = float(string_item)
            picked.sort(key=lambda candidate: -candidate["score"])
    return picked[:count]


def cluster(texts: list[str], threshold: float = 0.82) -> list[list[int]]:
    """Greedy cosine clustering, for the triage prefilter: one embedding per
    text, first-fit against cluster centroids. Hundreds of failure messages
    become a handful of groups a session can read whole.
    """
    if not available() or not texts:
        return [[index] for index in range(len(texts))]
    map_doc = array(list(_embedder().embed(texts)), dtype="float32")
    map_doc /= (norm(map_doc, axis=1, keepdims=True) + 1e-9)
    groups: list[list[int]] = []
    centroids: list = []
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
            centroids[best] /= (norm(centroids[best]) + 1e-9)
    return groups
