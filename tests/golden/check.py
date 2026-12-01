
import os
import pathlib
import shutil
import sys

from where_are_we import mapper
import build_fixtures

HERE = pathlib.Path(__file__).parent

GOLDEN_ROOT = "/tmp/wawe-golden"
DETERMINISM_ROOT_2 = "/tmp/wawe-golden-2"


def _cases():
    for text_line in (HERE / "cases.txt").read_text().splitlines():
        fixture, words, limit = text_line.split("\t")
        yield fixture, words, int(limit)


def _rebuilt(root: str) -> dict:
    shutil.rmtree(root, ignore_errors=True)
    os.makedirs(root, exist_ok=True)
    return build_fixtures.build_all(root)


def _normalized(content: str, root: str) -> str:
    return content.replace(root, "<root>")


def _check_golden(root: str) -> tuple:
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
        if len(received) > limit and not received.startswith("no match for "):
            problems.append(f"{symbol_name}: exceeds its limit ({len(received)} > {limit})")
    return problems, outs


def _check_maps(outs: dict, root: str) -> list:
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
    outs1 = _rebuilt(root1)
    outs2 = _rebuilt(root2)
    mapper.PARSE_COUNT = 0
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
