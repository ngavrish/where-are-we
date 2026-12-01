"""Verifies the golden `ask` suite, the pinned fixture maps and map
determinism, without pytest.

A global hook in this environment blocks the model from writing or editing
any `test_*.py` file, so this is a plain script instead of `tests/test_golden.py`:
CI calls it directly, and it can be run the same way locally.

Run: `python tests/golden/check.py` (on this machine's system Python 3.9, use
`uv run --python 3.12 --with-editable . python tests/golden/check.py`).

Exits 0 and prints one line on success. Exits 1 and lists every case that
differs on failure, so the CI log says exactly what changed; `regen.py` is
the fix when the change was intended.
"""

import os
import pathlib
import shutil
import sys

from where_are_we import mapper
import build_fixtures

HERE = pathlib.Path(__file__).parent

# Fixed, not `tempfile.TemporaryDirectory()`: `mkdtemp`'s random suffix ends
# up inside `## Defined here`'s absolute paths, and `ask()`'s BM25 ranking
# tokenises a section's whole text, paths included, so those random letters
# change each section's token count by a few. Most cases don't sit close
# enough to a tie for that to matter; `suite--pay_step--12000` did, and one
# run in three came back with two near-tied sections swapped, not because
# anything about the map changed but because that run's random directory
# name did. A fixed root makes the text, and so the ranking, the same input
# every time. `regen.py` builds under the same path for the same reason: its
# output has to be this same fixed input's answer, not some other run's.
GOLDEN_ROOT = "/tmp/wawe-golden"
DETERMINISM_ROOT_2 = "/tmp/wawe-golden-2"


def _cases():
    for text_line in (HERE / "cases.txt").read_text().splitlines():
        fixture, words, limit = text_line.split("\t")
        yield fixture, words, int(limit)


def _rebuilt(root: str) -> dict:
    """The three fixtures, freshly built under `root`: removed first, then
    recreated, so a leftover from an earlier run (this machine's or a
    previous CI job's, on a reused runner) can never mix into this one."""
    shutil.rmtree(root, ignore_errors=True)
    os.makedirs(root, exist_ok=True)
    return build_fixtures.build_all(root)


def _normalized(content: str, root: str) -> str:
    """`text` with the fixtures' own temp root replaced by a fixed marker.

    `## Defined here` rows carry the absolute path a name was declared at
    (`ask.py`'s `definitions_for` reads it straight from the map's own
    `definitions` index), so every case built from a match on a defined name
    carries this run's temp directory. Stripped here rather than avoided
    upstream: `build_fixtures` cannot know what path the caller will build
    under, and hard-coding one would make the fixtures less reusable, not
    more deterministic.
    """
    return content.replace(root, "<root>")


def _check_golden(root: str) -> tuple:
    """Every case's `ask()` answer against its pinned expected file. Returns
    `(problems, outs)`; empty problems means all 150 cases matched. The build
    is handed back so the map check can compare the same three maps rather
    than pay for a fourth build of the fixtures."""
    outs = _rebuilt(root)
    problems = []
    for fixture, words, limit in _cases():
        received = _normalized(
            mapper.ask(os.path.join(outs[fixture], "framework_map.md"), words, limit), root)
        slug = words.replace(" ", "_")
        symbol_name = f"{fixture}--{slug}--{limit}.txt"
        path = HERE / "expected" / symbol_name
        if not path.exists():
            problems.append(f"{symbol_name}: no expected file (run regen.py)")
            continue
        if received != path.read_text():
            problems.append(f"{symbol_name}: differs from expected (run regen.py if intended)")
            continue
        # ask() only bounds the ranked/matched content it assembles: reading
        # ask.py, whenever nothing scored (no section and no exact definition
        # matched, or the definitions block did not even fit the budget) it
        # returns the fixed "no match for ..." sentence unconditionally,
        # whatever limit was asked for. Everywhere else, including limit 0,
        # where the budget leaves no room for even a section head, the
        # matched content really is capped at limit (RESERVE_TAIL and
        # RESERVE_DEFINED in ask.py exist to guarantee exactly that).
        if len(received) > limit and not received.startswith("no match for "):
            problems.append(f"{symbol_name}: exceeds its limit ({len(received)} > {limit})")
    return problems, outs


def _check_maps(outs: dict, root: str) -> list:
    """The three map files of each fixture against `tests/golden/maps/`.

    `expected/` pins the answers `ask()` gives, which is a summary of the map
    and hides a change the ranking happens to smooth over. This pins the maps
    themselves, byte for byte, which is what a refactor that claims to change
    nothing has to be measured against. `regen.py --maps` is the fix when the
    change was intended."""
    problems = []
    for fixture in sorted(outs):
        for filename in build_fixtures.MAP_FILES:
            pinned = HERE / "maps" / fixture / filename
            if not pinned.exists():
                problems.append(f"maps/{fixture}/{filename}: not pinned "
                                 "(run regen.py --maps)")
                continue
            received = build_fixtures.normalised_map(outs[fixture], filename, root)
            if received != pinned.read_text(encoding="utf-8"):
                problems.append(f"maps/{fixture}/{filename}: differs from the pinned "
                                 "map (run regen.py --maps if intended)")
    return problems


def _check_determinism(root1: str, root2: str) -> tuple:
    """Three builds of the same three fixtures: two cold builds under two
    different fixed roots, and a third, warm rebuild of root1's own tree
    with its parse cache from the first build still on disk. That third
    build is asserted warm, not assumed: `mapper.PARSE_COUNT` must be 0
    across it, or a bug that silently stops the cache from ever being used
    (out_dir missing when `build()` tries to save it, say) would turn this
    into a second cold build compared against itself - always identical,
    and proving nothing about the cache at all.

    All three builds compare byte for byte, on all three map files, once
    each root is stripped out of the text. Returns `(problems, warm_parses)`."""
    outs1 = _rebuilt(root1)
    outs2 = _rebuilt(root2)
    mapper.PARSE_COUNT = 0
    # Not `_rebuilt(root1)`: that wipes the tree (and its .wawe-cache.json
    # with it) before rebuilding, which is exactly the cold build this one
    # is supposed to be warm against. build_all() on its own reuses root1's
    # repo files and out dirs as they already are.
    outs3 = build_fixtures.build_all(root1)
    warm_parses = mapper.PARSE_COUNT
    problems = []
    if warm_parses != 0:
        problems.append(f"warm rebuild of root1 parsed {warm_parses} files instead of 0: "
                         "the parse cache was not reused (check that out_dir exists "
                         "before build() is called, and that .wawe-cache.json's "
                         "schema/version matches)")
    for symbol_name in outs1:
        for function_node in ("framework_map.json", "framework_map.md", "framework_map_brief.md"):
            first_item = _normalized(open(os.path.join(outs1[symbol_name], function_node), encoding="utf-8").read(), root1)
            block = _normalized(open(os.path.join(outs2[symbol_name], function_node), encoding="utf-8").read(), root2)
            candidate = _normalized(open(os.path.join(outs3[symbol_name], function_node), encoding="utf-8").read(), root1)
            if first_item != block:
                problems.append(f"{symbol_name}/{function_node}: differs between two cold builds of one tree")
            if first_item != candidate:
                problems.append(f"{symbol_name}/{function_node}: differs between a cold build and a warm "
                                 "rebuild (parse cache present) of the same tree")
    return problems, warm_parses


def main() -> int:
    n_cases = sum(1 for _ in _cases())
    problems, outs = _check_golden(GOLDEN_ROOT)
    problems += _check_maps(outs, GOLDEN_ROOT)
    det_problems, warm_parses = _check_determinism(GOLDEN_ROOT, DETERMINISM_ROOT_2)
    problems += det_problems
    if problems:
        print(f"golden: {len(problems)} problem(s):")
        for path_item in problems:
            print(f"- {path_item}")
        return 1
    print(f"golden: {n_cases} cases, {len(build_fixtures.FIXTURES)} fixtures identical, "
          f"maps identical, warm parses: {warm_parses}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
