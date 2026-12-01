"""The package's own import graph, and the cycles in it.

A cycle between modules is not a style question here. It is what forced eleven
imports in this package to be written inside functions: `mapper` re-exported
the command line, the command line imported `ask`, `hooks`, `lsp` and `mcp`,
and each of those imported `mapper` back, so whichever module was imported
first found a half-built one on the other side and raised "cannot import name
from partially initialized module". The workaround was to defer the import to
call time, and one of those deferrals carried a fourteen-line comment
explaining itself.

So the graph is measured instead of argued about. Only imports that run at
module level are edges: those are the ones that execute while a module is
still being built, and so the only ones that can produce that error. Imports
inside a function or a method run after everything has finished loading and
are listed separately, with the module they pull in, so that a new one has to
be looked at rather than slipped in. Their count is of pairs, not of import
statements: one statement is listed once per module of this package it names,
and again for each function it is nested inside, because both are what a
reader checking a deferral has to look at.

Run: `python tests/golden/import_graph.py` (add `--verbose` for every edge).
Exits 0 when there are no cycles, 1 and names each cycle otherwise.
"""

import argparse
import ast
import pathlib
import sys

SRC = pathlib.Path(__file__).resolve().parents[2] / "src" / "where_are_we"
PKG = "where_are_we"


def _module_name(path: pathlib.Path) -> str:
    rel = path.relative_to(SRC).with_suffix("")
    pieces = list(rel.parts)
    if pieces[-1] == "__init__":
        pieces.pop()
    return ".".join([PKG] + pieces)


def _modules() -> dict:
    return {_module_name(path_item): path_item for path_item in sorted(SRC.rglob("*.py"))}


def _resolve(tree_node, here: str, known: set) -> list:
    """The modules of this package that one import statement names.

    Both spellings count: the relative one a packaged run uses, and the plain
    one `python src/where_are_we/mapper.py` falls back to, which names the
    same file from a different root.
    """
    collected = []
    if isinstance(tree_node, ast.Import):
        candidates = [first_item.name for first_item in tree_node.names]
    else:
        base = tree_node.module or ""
        if tree_node.level:
            pieces = here.split(".")[:-1]
            pieces = pieces[:len(pieces) - (tree_node.level - 1)] if tree_node.level > 1 else pieces
            base = ".".join(pieces + ([base] if base else []))
        elif base:
            base = f"{PKG}.{base}"
        subs = [f"{base}.{left_item.name}" for left_item in tree_node.names if base]
        # `from . import source` imports the submodule and reads nothing off
        # the package, the same as `from .source import x`, which has never
        # been an edge to the package. Only a name the package itself defines
        # is: that is the "partially initialized module" a cycle breaks.
        if subs and all(string_item in known for string_item in subs):
            candidates = subs
        else:
            candidates = [base] + subs
    for symbol_name in candidates:
        if not symbol_name:
            continue
        if symbol_name.endswith("__init__"):
            symbol_name = symbol_name.rpartition(".")[0] or PKG
        if symbol_name != PKG and not symbol_name.startswith(PKG + "."):
            symbol_name = f"{PKG}.{symbol_name}"
        # Walk up to the nearest module this package actually has, but never
        # as far as the package itself: `import os` is not an edge to
        # `where_are_we` just because nothing called `where_are_we.os` exists.
        while symbol_name.count(".") and symbol_name not in known:
            symbol_name = symbol_name.rpartition(".")[0]
        if symbol_name in known and symbol_name != here and (symbol_name != PKG or PKG in candidates
                                               or f"{PKG}.__init__" in candidates):
            collected.append(symbol_name)
    return collected


def graph() -> tuple:
    """`(edges, deferred)`: module-level imports, and function-local ones."""
    mods = _modules()
    known = set(mods)
    edges: dict = {symbol_name: set() for symbol_name in mods}
    deferred = []
    for symbol_name, path in mods.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        inner = set()
        for parent in ast.walk(tree):
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for tree_node in ast.walk(parent):
                    if isinstance(tree_node, (ast.Import, ast.ImportFrom)):
                        inner.add(id(tree_node))
                        for target in _resolve(tree_node, symbol_name, known):
                            deferred.append((symbol_name, target, parent.name, tree_node.lineno))
        for tree_node in ast.walk(tree):
            if isinstance(tree_node, (ast.Import, ast.ImportFrom)) and id(tree_node) not in inner:
                edges[symbol_name].update(_resolve(tree_node, symbol_name, known))
    return edges, sorted(set(deferred))


def cycles(edges: dict) -> list:
    """Every simple cycle, each written from its alphabetically first module
    so one cycle is reported once rather than once per member.

    Every distinct loop is listed, not one per strongly connected component:
    `mapper -> cli -> ask -> mapper` and `mapper -> cli -> hooks -> mapper`
    are two different reasons an import has to be deferred, and a fix that
    removes one and leaves the other has not finished.
    """
    matches = set()
    order = sorted(edges)

    def walk(start, tree_node, path, on_path):
        for following in sorted(edges.get(tree_node, ())):
            if following == start:
                matches.add(tuple(path))
            elif following not in on_path and following > start:
                walk(start, following, path + [following], on_path | {following})

    for tree_node in order:
        walk(tree_node, tree_node, [tree_node], {tree_node})
    return sorted(matches)


def main() -> int:
    arg_parser = argparse.ArgumentParser()
    arg_parser.add_argument("--verbose", action="store_true",
                    help="print every module level edge and every deferred import")
    arguments = arg_parser.parse_args()
    edges, deferred = graph()
    n_edges = sum(len(entry_value) for entry_value in edges.values())
    if arguments.verbose:
        for symbol_name in sorted(edges):
            for target in sorted(edges[symbol_name]):
                print(f"edge     {symbol_name} -> {target}")
        for source_text, target, func, lineno in deferred:
            print(f"deferred {source_text} -> {target} (in {func}, line {lineno})")
    loops = cycles(edges)
    for loop in loops:
        print("cycle: " + " -> ".join(loop + (loop[0],)))
    print(f"import graph: {len(edges)} modules, {n_edges} module level edges, "
          f"{len(loops)} cycles, {len(deferred)} deferred imports")
    return 1 if loops else 0


if __name__ == "__main__":
    sys.exit(main())
