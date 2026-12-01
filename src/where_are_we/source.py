"""The indexed files' text, read from the repository the map describes.

A map used to carry a copy of every line it indexed. It was written that way so
a phrase search would be a lookup in one parsed file rather than a walk, and it
made framework_map.json most of its own size: on one checkout indexed beside
its product repo the file came to 87 MB, of which `lines` was 20 and a nested
`also` - carrying its own copy - 35.

The copy was never worth it, because a map without its repository answers
nothing anyway. It is attached to a checkout; `--ask` names files and line
numbers in it, the `handle` fields point into it, and every answer is read by
somebody who has it. Storing the checkout inside the description of the
checkout was twenty megabytes spent on a case that does not arise.

So the map stores `files` - which paths were indexed - and the text comes from
disk when something asks for it. Reading 1,500 small files costs less than
parsing 20 MB of JSON, and the pass that wanted them was already walking all of
them.

`lines` is still read when a map has it: a map built by 1.6.2 or earlier must
keep working against 1.6.3's code, and an older map is exactly the one whose
checkout is most likely gone.
"""
from __future__ import annotations

import os

from where_are_we._mapper import walk as _walk

_cache: dict = {}


def paths(document: dict) -> list:
    """Every file the map indexed, in a stable order."""
    files = document.get("files")
    if isinstance(files, list):
        return files
    return sorted(document.get("lines") or {})


def resolve(document: dict, path: str) -> str:
    """Where that file is now.

    The map records the path it walked. A map built in a container and read on
    the workstation - or a checkout re-cloned somewhere else since - has the
    same tree under a different root, and the repository the map names is the
    one to ask.
    """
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


def body_lines(document: dict, path: str) -> list:
    """The lines of one indexed file, without their endings."""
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
    # The reader the index used, not a plain utf-8 open. It sniffs the byte
    # order mark, so a UTF-16 source file decodes instead of coming back as
    # mojibake; it keeps the same 2 MB cap the line index had; and it rejects
    # what is not text at all. Two readers here would be two answers to "is
    # this file text", and the map's own answer is the one every other section
    # was built from. Imported inside the call because declare reads back
    # through this module.
    from where_are_we._mapper.declare import _read_for_declarations
    content = _read_for_declarations(real)
    if content is None:
        return []
    map_rows = content.splitlines()
    # Redacted here, because this is where the text leaves the tool.
    #
    # It used to be redacted once, at index time, and the map carried the
    # redacted copy: "a map written to disk is redacted" was the whole
    # property, and it held because every answer was a slice of that copy.
    # Reading from disk instead would have handed a live credential to the
    # next `--at`, the next phrase search and the next scenario body - into
    # exactly the prompts the redaction exists for. Same sweep, same
    # `contiguous`, one file's consecutive lines.
    map_rows = _walk.redact(map_rows, contiguous=True)
    _cache[real] = (lookup_key, map_rows)
    return map_rows


def bodies(document: dict) -> dict:
    """Every indexed file's lines, the shape the scanning passes want.

    A dict rather than a generator because both callers index into it after
    walking it, and because a map that still carries `lines` hands its own
    dictionary straight back.
    """
    stored = document.get("lines")
    if isinstance(stored, dict) and stored:
        return stored
    return {path_item: map_rows for path_item in paths(document) if (map_rows := body_lines(document, path_item))}
