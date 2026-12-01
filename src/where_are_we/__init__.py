"""The package. `mapper` is the facade; `cli` is the command line above it.

`init_manifest` and `main` are answered on first use rather than imported
here. They live in `cli.py`, which imports this package's whole world, so
importing them at this line would make `import where_are_we` build the
command line, the MCP server and the language server before it could hand
back `build`. The names still resolve, and `from where_are_we import main`
still works: Python asks a module's `__getattr__` when an ordinary lookup
fails, which is exactly when this one runs.
"""

import importlib

from where_are_we.mapper import brief, build, digest

__all__ = ["brief", "build", "digest", "init_manifest", "main"]
__version__ = "1.7.0"

_FROM_CLI = frozenset(("init_manifest", "main"))


def __getattr__(symbol_name):
    if symbol_name in _FROM_CLI:
        return getattr(importlib.import_module("where_are_we.cli"), symbol_name)
    raise AttributeError(f"module {__name__!r} has no attribute {symbol_name!r}")


def __dir__():
    return sorted(set(globals()) | _FROM_CLI)
