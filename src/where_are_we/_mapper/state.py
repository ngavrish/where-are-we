
import os
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

from where_are_we.model import FileHashEntry, LinesByFile, ParseCacheEntry, SpansByName

try:
    __version__ = _pkg_version("where-are-we")
except PackageNotFoundError:
    __version__ = "0"


DEFINITIONS: dict[str, str] = {}


SPANS: SpansByName = {}


INDEXED: dict[str, int] = {}


LINES: LinesByFile = {}


CACHE_SCHEMA = 4
_PARSE_CACHE: dict[str, ParseCacheEntry] = {}


_HASH_CACHE: dict[str, FileHashEntry] = {}


HASH_COUNT = 0


HASH_MARK: int | None = None


HASHES_AT_LOAD: dict[str, FileHashEntry] = {}


_HASHED_THIS_BUILD: set[str] = set()


HASHES_MOVED: list[str] = []
HASHES_ADDED: list[str] = []
HASHES_GONE: list[str] = []


PARSE_CACHE_READS = True


PARSE_CACHE_WRITES = True


REDACT_LINES = True

LINES_REDACTED = False


PARSE_COUNT = 0

PARSED_FILES: set[str] = set()


_FILE_CACHE: dict[tuple[str, int], str] = {}
_WALK_CACHE: dict[tuple[str, str], list[str]] = {}


_IGNORE_CACHE: dict[str, list[str]] = {}


_TRACKED_CACHE: dict[str, tuple[frozenset[str], frozenset[str]]] = {}


_LINK_CACHE: dict[tuple[str, str], bool] = {}


CUT_FILES: list[str] = []


TRUNCATED: list[str] = []


def parse_cache() -> dict[str, ParseCacheEntry]:
    return _PARSE_CACHE


def hash_cache() -> dict[str, FileHashEntry]:
    return _HASH_CACHE


def hashed_this_build() -> set[str]:
    return _HASHED_THIS_BUILD


def replace_parse_cache(entry_list: dict[str, ParseCacheEntry]) -> None:
    _PARSE_CACHE.clear()
    _PARSE_CACHE.update(entry_list)


def keep_hashes_over(loaded: dict[str, FileHashEntry]) -> None:
    merged = {**loaded, **_HASH_CACHE}
    _HASH_CACHE.clear()
    _HASH_CACHE.update(merged)


def reset(*, keep_indexes: bool = False) -> None:
    HASHES_MOVED.clear()
    HASHES_ADDED.clear()
    HASHES_GONE.clear()
    _HASHED_THIS_BUILD.clear()
    _WALK_CACHE.clear()
    _IGNORE_CACHE.clear()
    _TRACKED_CACHE.clear()
    _FILE_CACHE.clear()
    _LINK_CACHE.clear()
    if keep_indexes:
        return
    DEFINITIONS.clear()
    SPANS.clear()
    INDEXED.clear()
    LINES.clear()
    TRUNCATED.clear()
    CUT_FILES.clear()


NO_CACHE = bool(os.environ.get("WAWE_NO_CACHE"))


DEBUG_PARSES = bool(os.environ.get("WAWE_DEBUG_PARSES"))


POINTER_MAX = int(os.getenv("WAWE_POINTER_MAX", "4000"))
