from __future__ import annotations

import os

from where_are_we._mapper import walk as _walk
from where_are_we._mapper.textfile import _read_for_declarations
from where_are_we.model import LinesByFile, MapDocument, SourceDocument

type DocumentView = MapDocument | SourceDocument

_cache: dict[str, tuple[tuple[str, float, int], list[str]]] = {}


def paths(document: DocumentView) -> list[str]:
    files = document.get("files")
    if isinstance(files, list):
        return files
    return sorted(document.get("lines") or {})


def resolve(document: DocumentView, path: str) -> str:
    if os.path.isfile(path):
        return path
    root = str(document.get("repo") or "")
    if not root:
        return path
    for raw_base in (document.get("content_root"), document.get("repo")):
        base = str(raw_base or "")
        if base and path.startswith(base):
            moved = os.path.join(root, os.path.relpath(path, base))
            if os.path.isfile(moved):
                return moved
    return path


def body_lines(document: DocumentView, path: str) -> list[str]:
    stored = document.get("lines")
    if isinstance(stored, dict) and stored:
        return stored.get(path) or []
    real = resolve(document, path)
    try:
        lookup_key = (real, os.path.getmtime(real), os.path.getsize(real))
    except OSError:
        return []
    matched = _cache.get(real)
    if matched and matched[0] == lookup_key:
        return matched[1]
    content = _read_for_declarations(real)
    if content is None:
        return []
    map_rows: list[str] = content.splitlines()
    map_rows = _walk.redact_text_lines(map_rows)
    _cache[real] = (lookup_key, map_rows)
    return map_rows


def bodies(document: DocumentView) -> LinesByFile:
    stored = document.get("lines")
    if isinstance(stored, dict) and stored:
        return stored
    return {path_item: map_rows for path_item in paths(document) if (map_rows := body_lines(document, path_item))}
