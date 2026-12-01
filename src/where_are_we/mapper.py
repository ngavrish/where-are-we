
import importlib
import sys
import types
from collections.abc import Callable
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from where_are_we._mapper import state
from where_are_we._mapper.build import build
from where_are_we._mapper.declare import (
    DECLARATIONS,
    STEP_DECORATORS,
    TS_LANG_BY_EXT,
    declarations_in,
    find_text,
    index_declarations,
    index_lines,
    record_span,
    spans_index,
)
from where_are_we._mapper.render import (
    brief,
    changed_since,
    cost,
    ctags,
    digest,
    export,
    for_audience,
    map_costs,
    meaning_tail,
    pointer,
    section_costs,
)
from where_are_we._mapper.walk import (
    MAX_FILES,
    SKIP_DIRS,
    content_hash,
    content_pairs,
    content_root,
    fingerprint,
    redact,
    redact_document,
)
from where_are_we.ask import (
    ask,
    context,
    definition_at,
    definitions_for,
    file_list,
    more,
    rank_lines,
    spans_for,
)
from where_are_we.model import (
    FileHashEntry,
    LinesByFile,
    ParseCacheEntry,
    SpansByName,
)

__version__ = state.__version__

_definitions_for = definitions_for
_fingerprint = fingerprint


_STATE_NAMES = frozenset((
    "DEFINITIONS", "SPANS", "INDEXED", "LINES", "TRUNCATED", "CACHE_SCHEMA",
    "HASH_COUNT", "HASHES_ADDED", "HASHES_GONE", "HASHES_MOVED", "PARSE_COUNT",
    "PARSED_FILES", "POINTER_MAX", "_FILE_CACHE", "_HASH_CACHE",
    "_IGNORE_CACHE", "_PARSE_CACHE", "_WALK_CACHE",
))


_CLI_NAMES = frozenset(("init_manifest", "install_hook", "main", "propose_docs"))


def _cli() -> types.ModuleType:
    return importlib.import_module("where_are_we.cli")


__all__ = [
    "CACHE_SCHEMA",
    "DECLARATIONS",
    "DEFINITIONS",
    "HASHES_ADDED",
    "HASHES_GONE",
    "HASHES_MOVED",
    "HASH_COUNT",
    "INDEXED",
    "LINES",
    "MAX_FILES",
    "PARSED_FILES",
    "PARSE_COUNT",
    "POINTER_MAX",
    "SKIP_DIRS",
    "SPANS",
    "STEP_DECORATORS",
    "TRUNCATED",
    "TS_LANG_BY_EXT",
    "_FILE_CACHE",
    "_HASH_CACHE",
    "_IGNORE_CACHE",
    "_PARSE_CACHE",
    "_WALK_CACHE",
    "ask",
    "brief",
    "build",
    "changed_since",
    "content_hash",
    "content_pairs",
    "content_root",
    "context",
    "cost",
    "ctags",
    "declarations_in",
    "definition_at",
    "definitions_for",
    "digest",
    "export",
    "file_list",
    "find_text",
    "fingerprint",
    "for_audience",
    "index_declarations",
    "index_lines",
    "map_costs",
    "meaning_tail",
    "more",
    "pointer",
    "rank_lines",
    "record_span",
    "redact",
    "redact_document",
    "section_costs",
    "spans_for",
    "spans_index",
]


CACHE_SCHEMA: int
DEFINITIONS: dict[str, str]
HASHES_ADDED: list[str]
HASHES_GONE: list[str]
HASHES_MOVED: list[str]
HASH_COUNT: int
INDEXED: dict[str, int]
LINES: LinesByFile
PARSED_FILES: set[str]
PARSE_COUNT: int
POINTER_MAX: int
SPANS: SpansByName
TRUNCATED: list[str]
_FILE_CACHE: dict[str, str]
_HASH_CACHE: dict[str, FileHashEntry]
_IGNORE_CACHE: dict[str, list[str]]
_PARSE_CACHE: dict[str, ParseCacheEntry]
_WALK_CACHE: dict[tuple[str, str], list[str]]

class _Facade(types.ModuleType):

    def __getattr__(self, symbol_name: str) -> object:
        if symbol_name in _STATE_NAMES:
            shared: object = getattr(state, symbol_name)
            return shared
        if symbol_name in _CLI_NAMES:
            exported: object = getattr(_cli(), symbol_name)
            return exported
        raise AttributeError(f"module {__name__!r} has no attribute {symbol_name!r}")

    def __setattr__(self, entry_name: str, entry_value: object) -> None:
        if entry_name in _STATE_NAMES:
            setattr(state, entry_name, entry_value)
        else:
            super().__setattr__(entry_name, entry_value)

    def __dir__(self) -> list[str]:
        return sorted(set(super().__dir__()) | _STATE_NAMES | _CLI_NAMES)


sys.modules[__name__].__class__ = _Facade


if __name__ == "__main__":
    cli_main: Callable[[], int] = _cli().main
    sys.exit(cli_main())
