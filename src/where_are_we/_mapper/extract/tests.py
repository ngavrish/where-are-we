
import os
import re

from where_are_we._mapper.extract.context import Ctx
from where_are_we._mapper.walk import _slurp
from where_are_we.model import Extracted, findall_groups


def coverage_by_file(ctx: Ctx) -> Extracted:
    _read = ctx.read
    code_files = ctx.code_files
    coverage_by_file: dict[str, str] = {}
    for rel in code_files:
        if os.path.basename(rel) not in ("coverage.xml", "lcov.info", "coverage-summary.json"):
            continue
        body_text = _read(rel, 400000)
        for fn2, rate in findall_groups(r'filename="([^"]+)"[^>]*line-rate="([\d.]+)"', body_text)[:200]:
            coverage_by_file[fn2] = f"{float(rate) * 100:.0f}%"
        for fn2, matched, matches in findall_groups(r"SF:(.+)\nFNF:\d+\nFNH:\d+\n(?:.*\n)*?LH:(\d+)\nLF:(\d+)",
                                          body_text)[:200]:
            if int(matches):
                coverage_by_file[fn2] = f"{int(matched) * 100 // int(matches)}%"
    coverage_by_file = dict(list(coverage_by_file.items())[:60])
    return {"coverage_by_file": coverage_by_file}


def performance_and_factories(ctx: Ctx) -> Extracted:
    code_files = ctx.code_files
    repo = ctx.repo
    perf_suites: dict[str, list[str]] = {}
    factory_matches: dict[str, list[tuple[str, ...]]] = {}
    for rel in code_files:
        low = rel.lower()
        body_text = _slurp(os.path.join(repo, rel))
        if low.endswith(".jmx"):
            perf_suites.setdefault("jmeter", []).append(rel)
        elif re.search(r"from\s+locust|class\s+\w+\(HttpUser\)", body_text):
            perf_suites.setdefault("locust", []).append(rel)
        elif "artillery" in low and low.endswith((".yml", ".yaml")):
            perf_suites.setdefault("artillery", []).append(rel)
        if re.search(r"factory_boy|class\s+\w+Factory\(|FactoryBot\.define", body_text):
            factory_matches[rel] = findall_groups(r"class\s+(\w+Factory)|factory\s+:(\w+)", body_text)[:10]
    perf_suites = {entry_key: entry_value[:12] for entry_key, entry_value in perf_suites.items()}
    factories = {key_item: [first_item or block for first_item, block in value_item] for key_item, value_item in list(factory_matches.items())[:20]}
    return {"factories": factories, "perf_suites": perf_suites}
