
import math
import os
import re
from collections.abc import Collection, Iterable
from typing import NamedTuple

from where_are_we import source
from where_are_we.model import LinesByFile, RankRow, SourceDocument, SpansByName

IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_CASE_CHANGE = re.compile(r"[a-z][A-Z]")

_USE_AFTER = (".", "(", "[", "=")

DAMPING = 0.85
ITERATIONS = 100
DIGITS = 9
LONG_NAME = 8
COMMON_DECLARERS = 5
TOP = 200
PERSONAL_BOOST = 100.0


class Reference(NamedTuple):
    target: str
    symbol: str
    weight: float


class Definers(NamedTuple):
    homes: dict[str, list[str]]
    line_at: dict[tuple[str, str], int]
    declared: dict[tuple[str, str], set[int]]


type EdgesBySource = dict[str, list[Reference]]


def relative(path: str, root: str) -> str:
    collected = path.replace(os.sep, "/")
    stem = (root or "").replace(os.sep, "/").rstrip("/")
    if stem and collected.startswith(stem + "/"):
        collected = collected[len(stem) + 1:]
    return collected


def matches(path: str, root: str, wanted: Collection[str] | None) -> bool:
    if not wanted:
        return False
    rel = relative(path, root)
    for wanted_path in wanted:
        want = wanted_path.replace(os.sep, "/").lstrip("./")
        if not want:
            continue
        if rel == want or rel.startswith(want if want.endswith("/")
                                         else want + "/"):
            return True
    return False


def multiplier(symbol_name: str, declarers: int, asked: Collection[str]) -> float:
    mul = 1.0
    if symbol_name.lower() in asked:
        mul *= 10.0
    if len(symbol_name) >= LONG_NAME and ("_" in symbol_name or "-" in symbol_name
                                   or _CASE_CHANGE.search(symbol_name)):
        mul *= 10.0
    if symbol_name.startswith("_"):
        mul *= 0.1
    if declarers > COMMON_DECLARERS:
        mul *= 0.1
    return mul


def _definers(spans: SpansByName) -> Definers:
    homes: dict[str, list[str]] = {}
    line_at: dict[tuple[str, str], int] = {}
    declared: dict[tuple[str, str], set[int]] = {}
    for symbol_name in sorted(spans):
        if not IDENT.fullmatch(symbol_name):
            continue
        files: list[str] = []
        for site in spans[symbol_name] or ():
            path = site["file"]
            if not path:
                continue
            if path not in files:
                files.append(path)
            lookup_key = (path, symbol_name)
            start = site["start"] or 0
            if lookup_key not in line_at or start < line_at[lookup_key]:
                line_at[lookup_key] = start
            declared.setdefault(lookup_key, set()).add(start)
        if files:
            homes[symbol_name] = sorted(files)
    return Definers(homes, line_at, declared)


def _references(lines: LinesByFile, wanted: set[str],
                declared: dict[tuple[str, str], set[int]]) -> dict[str, dict[str, int]]:
    collected: dict[str, dict[str, int]] = {}
    for path in sorted(lines):
        counts: dict[str, int] = {}
        for lineno, text_line in enumerate(lines[path] or (), 1):
            for matched in IDENT.finditer(text_line):
                token = matched.group()
                if token not in wanted:
                    continue
                before = text_line[matched.start() - 1] if matched.start() else ""
                after = text_line[matched.end()] if matched.end() < len(text_line) else ""
                if before != "." and after not in _USE_AFTER:
                    continue
                if lineno in (declared.get((path, token)) or ()):
                    continue
                counts[token] = counts.get(token, 0) + 1
        if counts:
            collected[path] = counts
    return collected


def _edges(homes: dict[str, list[str]], refs: dict[str, dict[str, int]],
           asked: Collection[str]) -> tuple[list[str], EdgesBySource]:
    nodes: set[str] = set()
    collected: EdgesBySource = {}
    for source_text in sorted(refs):
        counts = refs[source_text]
        for symbol_name in sorted(counts):
            files = homes.get(symbol_name) or ()
            mul = multiplier(symbol_name, len(files), asked)
            weight = mul * math.sqrt(counts[symbol_name])
            if weight <= 0.0:
                continue
            for dst in files:
                if dst == source_text:
                    continue
                collected.setdefault(source_text, []).append(Reference(dst, symbol_name, weight))
                nodes.add(source_text)
                nodes.add(dst)
    return sorted(nodes), collected


def page_rank(nodes: list[str], out_edges: EdgesBySource,
              personal: dict[str, float]) -> dict[str, float]:
    rank = dict(personal)
    for _ in range(ITERATIONS):
        following = dict.fromkeys(nodes, 0.0)
        dangling = 0.0
        for source_text in nodes:
            edges = out_edges.get(source_text)
            share = rank[source_text]
            if not edges:
                dangling += share
                continue
            total = 0.0
            for _dst, _name, weight in edges:
                total += weight
            if total <= 0.0:
                dangling += share
                continue
            for dst, _name, weight in edges:
                following[dst] += DAMPING * share * (weight / total)
        leak = (1.0 - DAMPING) + DAMPING * dangling
        for tree_node in nodes:
            following[tree_node] += leak * personal[tree_node]
        rank = following
    return rank


def _personal(nodes: list[str], root: str, files: Collection[str] | None) -> dict[str, float]:
    weights = {tree_node: (PERSONAL_BOOST if matches(tree_node, root, files) else 1.0)
               for tree_node in nodes}
    total = 0.0
    for tree_node in nodes:
        total += weights[tree_node]
    if total <= 0.0:
        return dict.fromkeys(nodes, 0.0)
    return {tree_node: weights[tree_node] / total for tree_node in nodes}


def rank_rows(map_obj: SourceDocument, files: Collection[str] | None = (),
              words: Iterable[str] | None = (), limit: int = TOP) -> list[RankRow]:
    spans = map_obj.get("spans") or {}
    lines = source.bodies(map_obj)
    root = map_obj.get("repo") or ""
    asked = {word.lower() for word in (words or ()) if word}
    homes, line_at, declared = _definers(spans)
    if not homes:
        return []
    refs = _references(lines, set(homes), declared)
    nodes, out_edges = _edges(homes, refs, asked)
    scores: dict[tuple[str, str], float] = {}
    if nodes:
        ranked = page_rank(nodes, out_edges, _personal(nodes, root, files))
        for source_text in nodes:
            edges = out_edges.get(source_text)
            if not edges:
                continue
            total = 0.0
            for _dst, _name, weight in edges:
                total += weight
            if total <= 0.0:
                continue
            share = ranked[source_text]
            for dst, symbol_name, weight in edges:
                lookup_key = (dst, symbol_name)
                scores[lookup_key] = scores.get(lookup_key, 0.0) + share * (weight / total)
    collected: list[RankRow] = [
        {"name": symbol_name, "file": path,
         "line": line_at.get((path, symbol_name), 0),
         "score": round(scores.get((path, symbol_name), 0.0), DIGITS)}
        for symbol_name in sorted(homes)
        for path in homes[symbol_name]]
    collected.sort(key=lambda map_row: (-map_row["score"], map_row["file"], map_row["name"]))
    return collected[:limit] if limit and limit > 0 else collected
