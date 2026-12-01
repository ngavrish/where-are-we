
import importlib

from where_are_we.mapper import brief, build, digest

__all__ = ["brief", "build", "digest", "init_manifest", "main"]
__version__ = "1.7.0"

_FROM_CLI = frozenset(("init_manifest", "main"))


def __getattr__(symbol_name: str) -> object:
    if symbol_name in _FROM_CLI:
        return getattr(importlib.import_module("where_are_we.cli"), symbol_name)
    raise AttributeError(f"module {__name__!r} has no attribute {symbol_name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _FROM_CLI)
