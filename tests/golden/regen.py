
import os
import pathlib
import shutil
import sys

from where_are_we import mapper
import build_fixtures

HERE = pathlib.Path(__file__).parent

GOLDEN_ROOT = "/tmp/wawe-golden"


def _cases():
    for text_line in (HERE / "cases.txt").read_text().splitlines():
        fixture, words, limit = text_line.split("\t")
        yield fixture, words, int(limit)


def _write_maps(outs: dict) -> int:
    maps_dir = HERE / "maps"
    written = 0
    for fixture, out_dir in sorted(outs.items()):
        target = maps_dir / fixture
        target.mkdir(parents=True, exist_ok=True)
        for filename in build_fixtures.MAP_FILES:
            content = build_fixtures.normalised_map(out_dir, filename, GOLDEN_ROOT)
            (target / filename).write_text(content, encoding="utf-8")
            written += 1
    return written


def main() -> int:
    maps = "--maps" in sys.argv[1:]
    expected_dir = HERE / "expected"
    expected_dir.mkdir(exist_ok=True)
    written = 0
    shutil.rmtree(GOLDEN_ROOT, ignore_errors=True)
    os.makedirs(GOLDEN_ROOT, exist_ok=True)
    outs = build_fixtures.build_all(GOLDEN_ROOT)
    for fixture, words, limit in _cases():
        received = mapper.ask(os.path.join(outs[fixture], "framework_map.md"), words, limit)
        received = received.replace(GOLDEN_ROOT, "<root>")
        slug = words.replace(" ", "_")
        path = expected_dir / f"{fixture}--{slug}--{limit}.txt"
        path.write_text(received, encoding="utf-8")
        written += 1
    print(f"wrote {written} expected files to {expected_dir}")
    if maps:
        print(f"wrote {_write_maps(outs)} map files to {HERE / 'maps'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
