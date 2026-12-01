
import contextlib
import json
import os
import subprocess

from where_are_we import semantic as _sem
from where_are_we._mapper import state
from where_are_we._mapper.state import TRUNCATED
from where_are_we._mapper.walk import _write_atomic
from where_are_we.ask import BRIEF_NAME, _blocks, fit_lines, is_row, map_heads, map_text

VOCAB_CAP = int(os.getenv("WAWE_VOCAB", "0")) or 10 ** 9

FILES_SHOWN = 20
METHODS_SHOWN = 16
ROUTES_SHOWN = 60
VALUES_SHOWN = 10


def digest(map_doc: dict) -> str:
    candidate = map_doc["counts"]
    lines = [
        "# Framework map",
        "",
        (f"Built from `{map_doc['repo']}` at the start of this run: "
        f"{candidate['step_modules']} step modules, {candidate['steps']} step phrases, "
        f"{candidate['features']} feature files, {candidate['scenarios']} scenarios."),
        "",
    ]
    if TRUNCATED:
        lines += ["## This map is incomplete", ""]
        lines += [f"- {note}" for note in TRUNCATED]
        lines += [""]
    lines += ["## Where things are"]
    for label, lookup_key in (("Page objects", "page_objects"), ("Drivers", "drivers"),
                       ("behave environment", "behave_environment_files"), ("Scripts", "scripts")):
        if map_doc[lookup_key]:
            lines.append(f"- **{label}**: " + ", ".join(f"`{path_item}`" for path_item in map_doc[lookup_key][:8]))
    lines += ["", "## Step modules and what they declare", ""]
    for path, texts in sorted(map_doc["steps"].items()):
        lines.append(f"### `{path}` — {len(texts)} steps")
        for token_text in texts:
            lines.append(f"- {token_text}")
        lines.append("")
    lines += ["## Feature files", ""]
    for path, file_path in sorted(map_doc["features"].items()):
        lines.append(f"- `{path}` — {len(file_path['scenarios'])} scenarios"
                     + (f", tags: {' '.join('@'+token_text for token_text in file_path['tags'][:10])}" if file_path["tags"] else ""))
    return "\n".join(lines) + "\n"


def _as_dict(entry_value):
    return entry_value if isinstance(entry_value, dict) else {}


def _as_list(entry_value):
    return entry_value if isinstance(entry_value, list) else []


_PRODUCT_SIDE = (
    "data model", "tables and the columns", "which code touches which table",
    "indexes and constraints", "datastores and brokers", "queues, topics",
    "cache keys", "permissions and roles", "error types", "http routes",
    "http surface", "scheduled work", "api versions", "deprecations",
    "generated code", "types declared", "public surface of the code",
    "how the top-level packages", "how the packages depend", "monorepo layout",
    "who calls whom", "largest files", "lines of code", "assets",
    "logging configuration", "retries, timeouts, breakers",
    "architecture decisions", "code owners", "dependencies",
    "contracts, schemas and mocks", "what those contracts actually say",
    "documentation pointing at", "who has been touching what",
    "most-changed files", "recent tickets and the files",
)
_TEST_SIDE = (
    "what you can already write with", "steps that overlap", "what a step may call",
    "what each step calls", "step modules", "feature files", "biggest feature files",
    "which feature is served", "how a feature file is written", "how a scenario is run",
    "how a test authenticates", "tags in use", "tags each ci job", "what the tags mean",
    "markers in use", "fixtures", "test data", "test ids", "which component owns which test id",
    "locator constants", "locators marked fragile", "page-object methods nothing calls",
    "shared helpers outside steps", "interface strings", "failure messages this suite",
    "visual baselines", "quarantined", "slow steps", "what past runs measured",
    "what earlier runs of this pipeline", "coverage documents", "behave configuration",
    "behave hooks", "pytest cases", "javascript/typescript tests", "other test suites",
    "what cannot run beside", "what a run leaves behind", "reporting and artefacts",
    "admitted debts", "the suite's own documentation", "how this suite is built",
    "api-level features",
)


def for_audience(content: str, audience: str) -> str:
    if audience not in ("author", "coder"):
        return content
    drop = _PRODUCT_SIDE if audience == "author" else _TEST_SIDE
    kept, dropping = [], False
    for text_line in content.splitlines():
        if text_line.startswith("## "):
            heading = text_line[3:].strip().lower()
            dropping = any(heading.startswith(element) for element in drop)
        elif text_line.startswith("# "):
            dropping = False
        if not dropping:
            kept.append(text_line)
    return "\n".join(kept).rstrip() + "\n"


def _cap_sections(content: str, max_lines: int) -> str:
    if max_lines <= 0 or content.count("\n") <= max_lines:
        return content
    lines = content.split("\n")
    heads = [index for index, text_line in enumerate(lines) if text_line.startswith("## ")]
    if not heads:
        return "\n".join(lines[:max_lines])
    preamble = lines[:heads[0]][:max(4, max_lines // 4)]
    share = max(0, (max_lines - len(preamble) - 3 * len(heads)) // len(heads))
    collected = list(preamble)
    for number, start in enumerate(heads):
        end = heads[number + 1] if number + 1 < len(heads) else len(lines)
        body_text = [text_line for text_line in lines[start + 1:end] if text_line.strip()]
        collected.append(lines[start])
        kept, dropped = fit_lines(body_text, share, cost=lambda _: 1, sep=0)
        collected += kept
        if dropped:
            collected.append(f"… {dropped} more in framework_map.md")
        collected.append("")
    return "\n".join(collected)


def brief(map_doc: dict) -> str:
    candidate = map_doc["counts"]
    lines = [
        "# Framework map (brief)",
        "",
        (f"{candidate['step_modules']} step modules / {candidate['steps']} step phrases, "
        f"{candidate['features']} feature files / {candidate['scenarios']} scenarios. "
        "Full map with every step phrase: `framework_map.md` in this run's "
        "directory — grep that file instead of grepping the repository."),
        "",
    ]
    if TRUNCATED:
        lines += ["## This map is incomplete", ""]
        lines += [f"- {note}" for note in TRUNCATED]
        lines += [""]
    stated = _as_dict(map_doc.get("stated"))
    if stated:
        lines += ["## What this repository says it is", ""]
        if stated.get("name"):
            lines.append(f"- **{stated['name']}**" + (f" — {stated.get('purpose','')}" if stated.get("purpose") else ""))
        for candidate in (stated.get("conventions") or [])[:12]:
            lines.append(f"- {candidate}")
        for cmd, what in (stated.get("entry_points") or {}).items():
            lines.append(f"- `{cmd}` — {what}")
        if stated.get("notes"):
            lines.append(f"- {stated['notes']}")
        lines.append("")
    languages = _as_dict(map_doc.get("languages"))
    if languages:
        lines += ["## What this codebase is made of", "",
                  ", ".join(f"{entry_key} ({number})" for entry_key, number in list(languages.items())[:10]), ""]
    entry_section = _as_dict(map_doc.get("entry"))
    if entry_section:
        lines += ["## Where it starts", ""]
        for entry_key, entry_value in list(entry_section.items())[:10]:
            if entry_key == "package.json scripts":
                lines.append("- npm scripts: " + ", ".join(f"`{first_item}` → {block[:40]}" for first_item, block in entry_value[:8]))
            elif isinstance(entry_value, list):
                lines.append(f"- {entry_key}: " + ", ".join(str(element)[:60] for element in entry_value[:8]))
        lines.append("")
    workspaces = _as_list(map_doc.get("workspaces"))
    if workspaces:
        lines += ["## Monorepo layout", "", ", ".join(f"`{element}`" for element in workspaces[:12]), ""]
    routes_served = _as_list(map_doc.get("routes_served"))
    if routes_served:
        lines += [f"## HTTP routes this codebase serves ({len(routes_served)})", ""]
        for outcome in routes_served[:30]:
            lines.append(f"- {outcome}")
        lines.append("")
    md2 = _as_dict(map_doc.get("models"))
    if md2:
        lines += ["## Data model", ""]
        for symbol_name, fields in list(md2.items())[:15]:
            lines.append(f"- `{symbol_name}`: " + ", ".join(fields[:12]))
        lines.append("")
    exports = _as_dict(map_doc.get("exports"))
    if exports:
        lines += ["## Public surface of the code", ""]
        for rel, names in list(exports.items())[:20]:
            lines.append(f"- `{rel}`: " + ", ".join(names[:10]))
        lines.append("")
    import_graph = _as_dict(map_doc.get("import_graph"))
    if import_graph:
        lines += ["## How the top-level packages depend on each other", ""]
        for top, deps in import_graph.items():
            lines.append(f"- `{top}` → " + ", ".join(deps))
        lines.append("")
    def _sect(title: str, map_rows: list) -> None:
        if map_rows:
            lines.extend(["## " + title, "", *map_rows, ""])

    messaging = _as_dict(map_doc.get("messaging"))
    _sect("Queues, topics and subjects",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:10]) for entry_key, entry_value in list(messaging.items())[:12]])
    grpc = _as_dict(map_doc.get("grpc"))
    _sect("gRPC services", [f"- `{entry_key}`: " + ", ".join(entry_value[:12]) for entry_key, entry_value in list(grpc.items())[:12]])
    sch = _as_dict(map_doc.get("schedules"))
    _sect("Scheduled work",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:6]) for entry_key, entry_value in list(sch.items())[:12]])
    kubernetes = _as_dict(map_doc.get("kubernetes"))
    _sect("Kubernetes and Helm",
          [f"- `{entry_key}` — {', '.join(entry_value['kinds'][:6])}: {', '.join(entry_value['names'][:6])}"
           for entry_key, entry_value in list(kubernetes.items())[:12]])
    iac = _as_dict(map_doc.get("iac"))
    _sect("Infrastructure as code",
          [f"- `{entry_key}`: " + ", ".join(f"{first_item}.{block}" for first_item, block in entry_value[:10]) for entry_key, entry_value in list(iac.items())[:10]])
    cache_keys = _as_list(map_doc.get("cache_keys"))
    _sect("Cache keys", ["- " + ", ".join(f"`{element}`" for element in cache_keys[:25])] if cache_keys else [])
    permissions = _as_dict(map_doc.get("permissions"))
    _sect("Permissions and roles",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:10]) for entry_key, entry_value in list(permissions.items())[:12]])
    observability = _as_dict(map_doc.get("observability"))
    _sect("Observability", [f"- {entry_key}: " + ", ".join(entry_value[:15]) for entry_key, entry_value in observability.items() if entry_value])
    error_types = _as_dict(map_doc.get("error_types"))
    _sect("Error types", ["- " + ", ".join(f"`{entry_key}` ({entry_value})" for entry_key, entry_value in list(error_types.items())[:20])] if error_types else [])
    cli_commands = _as_dict(map_doc.get("cli_commands"))
    _sect("Command line",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:12]) for entry_key, entry_value in list(cli_commands.items())[:10]])
    frontend = _as_dict(map_doc.get("frontend"))
    _sect("Frontend", [f"- {entry_key}: " + ", ".join(str(element) for element in entry_value[:15]) for entry_key, entry_value in frontend.items() if entry_value])
    adrs = _as_list(map_doc.get("adrs"))
    _sect("Architecture decisions", [f"- {element}" for element in adrs[:15]])
    cov = _as_dict(map_doc.get("coverage_reports"))
    _sect("Coverage reports", [f"- `{entry_key}`: " + ", ".join(entry_value) for entry_key, entry_value in list(cov.items())[:6]])
    hotspots = _as_list(map_doc.get("hotspots"))
    _sect("Largest files", ["- " + ", ".join(hotspots[:12])] if hotspots else [])
    dependency_licenses = _as_dict(map_doc.get("dependency_licenses"))
    _sect("Declared licenses", [f"- `{entry_key}`: " + ", ".join(entry_value[:6]) for entry_key, entry_value in list(dependency_licenses.items())[:6] if entry_value])

    call_graph_files = _as_dict(map_doc.get("call_graph_files"))
    _sect("Who calls whom, across files",
          [f"- `{entry_key}` → " + ", ".join(entry_value[:6]) for entry_key, entry_value in list(call_graph_files.items())[:20]])
    data_flow = _as_dict(map_doc.get("data_flow"))
    _sect("Which code touches which table",
          [f"- `{os.path.basename(entry_key)}`: {', '.join(entry_value['paths'][:4])} ↔ {', '.join(entry_value['tables'][:5])}"
           for entry_key, entry_value in list(data_flow.items())[:15]])
    blame_owners = _as_dict(map_doc.get("blame_owners"))
    _sect("Who has been touching what (last year)",
          [f"- `{entry_key}` — {', '.join(entry_value)}" for entry_key, entry_value in list(blame_owners.items())[:15]])
    cbf = _as_dict(map_doc.get("coverage_by_file"))
    _sect("Coverage by file",
          [f"- `{entry_key}` — {entry_value}" for entry_key, entry_value in list(cbf.items())[:20]])
    dep2 = _as_dict(map_doc.get("deprecations"))
    _sect("Deprecations",
          [f"- `{os.path.basename(entry_key)}`: " + " | ".join(entry_value[:2]) for entry_key, entry_value in list(dep2.items())[:12]])
    api_versions = _as_list(map_doc.get("api_versions"))
    _sect("API versions in use", ["- " + ", ".join(api_versions)] if api_versions else [])
    doc_drift = _as_list(map_doc.get("doc_drift"))
    _sect("Documentation pointing at things that are not there",
          [f"- {member}" for member in doc_drift[:15]])

    mss = _as_dict(map_doc.get("more_suites"))
    _sect("More test suites",
          [f"- **{entry_key}** — {len(entry_value)} files: " + ", ".join(os.path.basename(element) for element in list(entry_value)[:4])
           for entry_key, entry_value in mss.items()])
    data_stack = _as_dict(map_doc.get("data_stack"))
    _sect("Data engineering",
          ([f"- dbt models: {len(data_stack['dbt_models'])}"] if data_stack.get("dbt_models") else [])
          + (["- Airflow: " + ", ".join(f"`{os.path.basename(entry_key)}` ({len(entry_value)} tasks)"
                                        for entry_key, entry_value in list(data_stack["airflow_dags"].items())[:6])]
             if data_stack.get("airflow_dags") else [])
          + ([f"- Spark jobs: {len(data_stack['spark_jobs'])}"] if data_stack.get("spark_jobs") else [])
          + ([f"- notebooks: {len(data_stack['notebooks'])}"] if data_stack.get("notebooks") else []))
    build_systems = _as_dict(map_doc.get("build_systems"))
    _sect("Build systems", [f"- **{entry_key}**: " + "; ".join(entry_value[:4]) for entry_key, entry_value in build_systems.items()])
    stated = _as_dict(map_doc.get("stores"))
    _sect("Datastores and brokers", [f"- {entry_key}: " + ", ".join(entry_value[:12]) for entry_key, entry_value in stated.items()])
    obs_config = _as_dict(map_doc.get("obs_config"))
    _sect("Observability and policy configuration",
          [f"- {entry_key}: " + ", ".join(str(element)[:70] for element in entry_value[:5]) for entry_key, entry_value in obs_config.items()])
    perf_suites = _as_dict(map_doc.get("perf_suites"))
    _sect("Load testing", [f"- {entry_key}: " + ", ".join(os.path.basename(element) for element in entry_value[:8])
                           for entry_key, entry_value in perf_suites.items()])
    fac = _as_dict(map_doc.get("factories"))
    _sect("Test data factories",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(element for element in entry_value[:8] if element)
           for entry_key, entry_value in list(fac.items())[:10]])

    dbc = _as_dict(map_doc.get("db_constraints"))
    _sect("Indexes and constraints",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:10]) for entry_key, entry_value in list(dbc.items())[:12]])
    gen = _as_dict(map_doc.get("generated"))
    _sect("Generated code — do not edit by hand",
          [f"- `{entry_key}` — {entry_value}" for entry_key, entry_value in list(gen.items())[:15]])
    types_declared = _as_dict(map_doc.get("types_declared"))
    _sect("Types declared",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:12]) for entry_key, entry_value in list(types_declared.items())[:15]])
    defs = _as_dict(map_doc.get("definitions"))
    if defs:
        _cap = 80
        map_rows = [f"- `{symbol_name}` — {loc}" for symbol_name, loc in sorted(defs.items())[:_cap]]
        if len(defs) > _cap:
            map_rows.append(f"… {len(defs) - _cap} more declared names; ask `defines`")
        _sect("Defined here", map_rows)
    ebs = _as_dict(map_doc.get("env_by_service"))
    _sect("Environment by service",
          [f"- `{entry_key}`: " + ", ".join(entry_value[:12]) for entry_key, entry_value in list(ebs.items())[:15]])
    client_policies = _as_dict(map_doc.get("client_policies"))
    _sect("Retries, timeouts, breakers and limits",
          [f"- `{os.path.basename(entry_key)}`: " + " | ".join(entry_value[:2]) for entry_key, entry_value in list(client_policies.items())[:12]])
    transactions = _as_dict(map_doc.get("transactions"))
    _sect("Transactions and idempotency",
          [f"- `{os.path.basename(entry_key)}`: " + " | ".join(entry_value[:2]) for entry_key, entry_value in list(transactions.items())[:10]])
    logging_config = _as_dict(map_doc.get("logging_config"))
    _sect("Logging configuration", [f"- `{entry_key}`: " + ", ".join(entry_value) for entry_key, entry_value in list(logging_config.items())[:8]])
    tpl = _as_dict(map_doc.get("templates"))
    _sect("What the repository asks contributors for",
          [f"- `{entry_key}`: " + ", ".join(str(element)[:60] for element in entry_value[:8]) for entry_key, entry_value in tpl.items() if entry_value])
    license_headers = _as_dict(map_doc.get("license_headers"))
    _sect("License headers", ["- " + ", ".join(f"{entry_key} ({number})" for entry_key, number in license_headers.items())] if license_headers else [])

    locked = _as_dict(map_doc.get("locked"))
    _sect("What is actually installed",
          [f"- `{entry_key}`: " + ", ".join(entry_value[:12]) for entry_key, entry_value in locked.items()])
    scd = _as_dict(map_doc.get("status_codes"))
    _sect("Status codes the code returns",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:10]) for entry_key, entry_value in list(scd.items())[:12]])
    observability = _as_dict(map_doc.get("outbound"))
    _sect("Services this code calls",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:6]) for entry_key, entry_value in list(observability.items())[:12]])
    k8s_runtime = _as_dict(map_doc.get("k8s_runtime"))
    _sect("How pods are kept alive",
          [f"- `{os.path.basename(entry_key)}` — probes: {', '.join(entry_value['probes'][:3]) or 'none'}"
           f" · resources: {', '.join(entry_value['resources'][:4]) or 'unset'}"
           f" · replicas: {', '.join(entry_value['replicas'][:2]) or '—'}"
           for entry_key, entry_value in list(k8s_runtime.items())[:10]])
    ast_ = _as_dict(map_doc.get("assets"))
    _sect("Assets", ["- " + ", ".join(f"{entry_key} ({number})" for entry_key, number in ast_.items())] if ast_ else [])
    ts2 = _as_dict(map_doc.get("topic_schemas"))
    _sect("Which schema belongs to which topic",
          [f"- `{os.path.basename(entry_key)}`: {', '.join(entry_value['topics'][:4])} ↔ {', '.join(entry_value['schemas'][:4])}"
           for entry_key, entry_value in list(ts2.items())[:10]])
    flag_uses = _as_dict(map_doc.get("flag_uses"))
    _sect("Where flags are branched on",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:8]) for entry_key, entry_value in list(flag_uses.items())[:12]])
    time_assumptions = _as_dict(map_doc.get("time_assumptions"))
    _sect("Assumptions about time and locale",
          [f"- `{os.path.basename(entry_key)}`: " + " | ".join(entry_value[:2]) for entry_key, entry_value in list(time_assumptions.items())[:10]])
    complexity = _as_list(map_doc.get("complexity"))
    _sect("The functions that carry the complexity", [f"- {entry_item}" for entry_item in complexity[:15]])
    clones = _as_dict(map_doc.get("clones"))
    _sect("Blocks that appear more than once",
          [f"- `{entry_key}` ≈ " + ", ".join(entry_value[:3]) for entry_key, entry_value in list(clones.items())[:12]])

    loc_section = _as_dict(map_doc.get("loc"))
    _sect("Lines of code", ["- " + ", ".join(f"{entry_key}: {entry_value:,}" for entry_key, entry_value in list(loc_section.items())[:10])] if loc_section else [])
    test_ratio = _as_dict(map_doc.get("test_ratio"))
    _sect("How much of this is tests",
          [f"- {test_ratio.get('test_files')} test files of {test_ratio.get('code_files')} ({test_ratio.get('share')})"] if test_ratio else [])
    dfl = _as_list(map_doc.get("dead_files"))
    _sect("Files nothing imports", ["- " + ", ".join(f"`{element}`" for element in dfl[:20])] if dfl else [])
    cycles = _as_list(map_doc.get("cycles"))
    _sect("Circular dependencies", [f"- {element}" for element in cycles[:12]])
    sdks = _as_dict(map_doc.get("sdks"))
    _sect("Third-party services this code talks to",
          [f"- **{entry_key}** — {', '.join(entry_value[:5])}" for entry_key, entry_value in list(sdks.items())[:15]])
    quality_tools = _as_dict(map_doc.get("quality_tools"))
    _sect("What polices this repository",
          [f"- `{entry_key}`: " + ", ".join(str(element)[:50] for element in entry_value[:8]) for entry_key, entry_value in list(quality_tools.items())[:10]])
    releases = _as_list(map_doc.get("releases"))
    _sect("Releases", ["- " + ", ".join(releases[:12])] if releases else [])
    changelog_entries = _as_list(map_doc.get("changelog_entries"))
    _sect("Changelog",
          ["- " + ", ".join(f"{left_item}{' (' + block_text + ')' if block_text else ''}" for left_item, block_text in changelog_entries[:12])] if changelog_entries else [])
    dsi = _as_dict(map_doc.get("docs_site"))
    _sect("Documentation site",
          [f"- `{entry_key}`: " + ", ".join(str(element)[:40] for element in entry_value[:8]) for entry_key, entry_value in dsi.items()])
    env_parity = _as_dict(map_doc.get("env_parity"))
    _sect("Environment parity",
          (["- set in CI only: " + ", ".join(env_parity["in_ci_only"][:15])] if env_parity.get("in_ci_only") else [])
          + (["- in the example only: " + ", ".join(env_parity["in_example_only"][:15])]
             if env_parity.get("in_example_only") else []))
    binaries_routes = _as_dict(map_doc.get("binaries_routes"))
    _sect("Which binary serves what",
          [f"- `{entry_key}`: " + ", ".join(entry_value[:6]) for entry_key, entry_value in list(binaries_routes.items())[:8]])

    lines += ["## How this suite is built", ""]
    for entry_key, entry_value in (_as_dict(map_doc.get("layers"))).items():
        lines.append(f"- **{entry_key}** — {entry_value}")
    lines.append("")
    for label, lookup_key in (("Page objects", "page_objects"), ("Drivers", "drivers"),
                       ("behave environment", "behave_environment_files"), ("Scripts", "scripts")):
        if map_doc[lookup_key]:
            lines.append(f"- **{label}**: " + ", ".join(f"`{path_item}`" for path_item in map_doc[lookup_key][:6]))
    env_parity = _as_dict(map_doc.get("entry_points"))
    if env_parity:
        lines += ["", "## How a scenario is run", ""]
        for path, usage in list(env_parity.items())[:5]:
            lines.append(f"- `{path}`: " + "; ".join(usage))
    api = _as_dict(map_doc.get("public_api"))
    if api:
        lines += ["", "## What a step may call", ""]
        for path, methods in api.items():
            lines.append(f"- `{path}`: " + ", ".join(methods[:16])
                         + (f" … +{len(methods)-16} more in the full map" if len(methods) > METHODS_SHOWN else ""))
    module_docs = _as_dict(map_doc.get("module_docs"))
    if module_docs:
        lines += ["", "## What each module says it is for", ""]
        for path, document in list(module_docs.items())[:20]:
            lines.append(f"- `{path}` — {document.splitlines()[0][:180]}")
    docs = _as_dict(map_doc.get("docs"))
    if docs:
        lines += ["", "## The suite's own documentation", ""]
        for path, meta in list(docs.items())[:12]:
            lines.append(f"- `{path}` — " + ", ".join(meta["headings"][:6]))
    feature_links = _as_dict(map_doc.get("feature_links"))
    if feature_links:
        lines += ["", "## Which feature is served by which modules", ""]
        for path, link in sorted(feature_links.items(), key=lambda kv_pair: -len(kv_pair[1]["step_modules"]))[:20]:
            if not link["step_modules"]:
                continue
            lines.append(f"- `{os.path.basename(path)}` → steps: "
                         + ", ".join(os.path.basename(element) for element in link["step_modules"][:6])
                         + (" · pages: " + ", ".join(os.path.basename(element) for element in link["page_objects"][:4])
                            if link["page_objects"] else ""))
    helpers = _as_dict(map_doc.get("helpers"))
    if helpers:
        lines += ["", "## Shared helpers outside steps and page objects", ""]
        for path, methods in list(helpers.items())[:12]:
            lines.append(f"- `{path}`: " + ", ".join(methods[:10]))
    hooks = _as_dict(map_doc.get("hooks"))
    if hooks:
        lines += ["", "## behave hooks and what they do", ""]
        for symbol_name, meta in list(hooks.items())[:12]:
            lines.append(f"- `{symbol_name}` — {meta['doc'] or 'no docstring'}"
                         + (f" · calls: {', '.join(meta['calls'][:8])}" if meta["calls"] else ""))
    product = _as_dict(map_doc.get("product"))
    if any(product.values()):
        lines += ["", "## The product under test", ""]
        if product.get("routes"):
            lines.append("- routes: " + ", ".join(product["routes"][:20]))
        if product.get("storage_keys"):
            lines.append("- localStorage keys: " + ", ".join(product["storage_keys"][:20]))
        if product.get("api_paths"):
            lines.append("- API: " + ", ".join(product["api_paths"][:20]))
    testids = _as_dict(map_doc.get("testids"))
    if testids.get("product") or testids.get("suite"):
        lines += ["", "## Test ids", ""]
        if testids.get("product"):
            lines.append(f"- product exposes {len(testids['product'])}: "
                         + ", ".join(testids["product"][:25]) + " … (full list in the full map)")
        if testids.get("suite"):
            lines.append(f"- suite drives {len(testids['suite'])}: " + ", ".join(testids["suite"][:15]))
    data_flow = _as_list(map_doc.get("data_files"))
    if data_flow:
        lines += ["", "## Test data and fixtures", "",
                  ", ".join(f"`{element}`" for element in data_flow[:20])
                  + (f" … +{len(data_flow)-20}" if len(data_flow) > FILES_SHOWN else "")]
    reporting = _as_dict(map_doc.get("reporting"))
    if reporting:
        lines += ["", "## Reporting and artefacts", ""]
        for keyword, files in reporting.items():
            lines.append(f"- {keyword}: " + ", ".join(f"`{os.path.basename(file_path)}`" for file_path in files))
    quarantine = _as_dict(map_doc.get("quarantine"))
    if quarantine:
        lines += ["", "## Quarantined / known-unstable", ""]
        for path, marks in list(quarantine.items())[:15]:
            lines.append(f"- `{os.path.basename(path)}` — " + ", ".join("@"+element for element in marks[:6]))
    logging_config = _as_dict(map_doc.get("locators"))
    if logging_config:
        lines += ["", "## Locator constants", ""]
        for path, item_list in list(logging_config.items())[:8]:
            lines.append(f"- `{os.path.basename(path)}`: " + "; ".join(item_list[:8]))
    timings = _as_dict(map_doc.get("timings"))
    if timings:
        lines += ["", "## Timeouts, waits and budgets", ""]
        for path, item_list in list(timings.items())[:10]:
            lines.append(f"- `{os.path.basename(path)}`: " + "; ".join(item_list[:10]))
    behave_config = _as_dict(map_doc.get("behave_config"))
    if behave_config:
        lines += ["", "## behave configuration", ""]
        for symbol_name, body_text in behave_config.items():
            first = " · ".join(text_line.strip() for text_line in body_text.splitlines() if text_line.strip())[:300]
            lines.append(f"- `{symbol_name}`: {first}")
    coverage_docs = _as_dict(map_doc.get("coverage_docs"))
    if coverage_docs:
        lines += ["", "## Coverage documents (ticket → scenarios)", ""]
        for path, meta in list(coverage_docs.items())[:6]:
            lines.append(f"- `{path}` — {len(meta['tickets'])} tickets: "
                         + ", ".join(meta["tickets"][:12]))
    env_setup = _as_dict(map_doc.get("env_setup"))
    if env_setup:
        lines += ["", "## Bringing the environment up", ""]
        for path, meta in list(env_setup.items())[:8]:
            lines.append(f"- `{os.path.basename(path)}` — flags: "
                         + ", ".join(meta["flags"][:8])
                         + (" · ports: " + ", ".join(meta["ports"][:6]) if meta["ports"] else ""))
    backend = _as_dict(map_doc.get("backend"))
    if any(backend.values()):
        lines += ["", "## Backend the tests touch", ""]
        if backend.get("endpoints"):
            lines.append("- endpoints: " + ", ".join(backend["endpoints"][:20]))
        if backend.get("tables"):
            lines.append("- tables queried: " + ", ".join(backend["tables"][:20]))
        if backend.get("seed_scripts"):
            lines.append("- seeding: " + ", ".join(f"`{os.path.basename(element)}`" for element in backend["seed_scripts"][:8]))
    api_tests = _as_list(map_doc.get("api_tests"))
    if api_tests:
        lines += ["", "## API-level features (not UI)", "",
                  ", ".join(f"`{os.path.basename(element)}`" for element in api_tests[:20])]
    conventions = _as_dict(map_doc.get("conventions"))
    if conventions:
        lines += ["", "## Repository conventions", ""]
        for symbol_name, body_text in conventions.items():
            heading = " · ".join(text_line.strip("# ").strip() for text_line in body_text.splitlines()
                              if text_line.startswith("#"))[:240]
            lines.append(f"- `{symbol_name}`: {heading}")
    scenario_history = _as_dict(map_doc.get("scenario_history"))
    if scenario_history:
        lines += ["", "## What past runs measured (slowest first)", ""]
        for symbol_name, meta in list(scenario_history.items())[:20]:
            lines.append(f"- {symbol_name[:90]} — ~{meta['avg_s']}s"
                         + (f", failed {meta['failed']}\N{MULTIPLICATION SIGN}" if meta["failed"] else ""))
    dir_readmes = _as_dict(map_doc.get("dir_readmes"))
    if dir_readmes:
        lines += ["", "## What each directory says it is", ""]
        for dir_name, meta in sorted(dir_readmes.items())[:40]:
            lines.append(f"- `{dir_name}` — {meta['summary'] or ', '.join(meta['headings'][:4])}")
    near_duplicates = _as_list(map_doc.get("near_duplicates"))
    if near_duplicates:
        lines += ["", f"## Steps that overlap ({len(near_duplicates)} pairs) — check whether one already does what you need", ""]
        for dir_name in near_duplicates[:20]:
            lines.append(f"- {dir_name['similarity']}: \"{dir_name['a'][:60]}\" (`{os.path.basename(dir_name['a_in'])}`)"
                         f" ≈ \"{dir_name['b'][:60]}\" (`{os.path.basename(dir_name['b_in'])}`)")
    call_graph = _as_dict(map_doc.get("call_graph"))
    if call_graph:
        lines += ["", "## What each step calls", ""]
        for symbol_name, calls in list(call_graph.items())[:25]:
            lines.append(f"- `{symbol_name}` → " + ", ".join(calls[:8]))
    artefacts = _as_dict(map_doc.get("artefacts"))
    if artefacts:
        lines += ["", "## What a run leaves behind", "",
                  ", ".join(f"`{entry_key}`" for entry_key in list(artefacts)[:25])]
    dup = _as_dict(map_doc.get("duplicates"))
    if dup:
        lines += ["", f"## Duplicate step phrases ({len(dup)} collisions) — reuse, do not re-declare", ""]
        for norm, owners in list(dup.items())[:20]:
            where = ", ".join(f"`{os.path.basename(outcome)}`" for outcome, _ in owners[:4])
            lines.append(f"- \"{norm[:80]}\" — {where}")
    unused_steps = _as_dict(map_doc.get("unused_steps"))
    if unused_steps:
        total = sum(len(entry_value) for entry_value in unused_steps.values())
        lines += ["", f"## Step phrases no feature uses ({total}) — dead weight, do not imitate", ""]
        for rel, dead in list(unused_steps.items())[:10]:
            lines.append(f"- `{os.path.basename(rel)}`: " + "; ".join(element[:60] for element in dead[:4]))
    unused_api = _as_dict(map_doc.get("unused_api"))
    if unused_api:
        lines += ["", "## Page-object methods nothing calls", ""]
        for rel, dead in list(unused_api.items())[:8]:
            lines.append(f"- `{os.path.basename(rel)}`: " + ", ".join(dead[:8]))
    db = _as_dict(map_doc.get("debts"))
    if db:
        lines += ["", f"## Admitted debts (TODO/FIXME/skip) in {len(db)} files", ""]
        for rel, item_list in list(db.items())[:12]:
            lines.append(f"- `{os.path.basename(rel)}`: " + " | ".join(item_list[:2]))
    git_history = _as_dict(map_doc.get("git_history"))
    if git_history:
        lines += ["", "## Most-changed files, last 90 days", ""]
        counts = _as_dict(map_doc.get("git_commits"))
        for rel, entry_list in list(git_history.items())[:12]:
            lines.append(f"- `{rel}`: {counts.get(rel) or len(entry_list)} "
                         f"commits, latest: {entry_list[0][:80]}")
    ticket_links = _as_dict(map_doc.get("ticket_links"))
    if ticket_links:
        lines += ["", "## Recent tickets and the files they touched", ""]
        for token_text, meta in list(ticket_links.items())[:12]:
            lines.append(f"- {token_text}: {meta['subject'][:60]} → "
                         + ", ".join(os.path.basename(file_path) for file_path in meta["files"][:4]))
    dependencies = _as_dict(map_doc.get("dependencies"))
    if dependencies:
        lines += ["", "## Dependencies", ""]
        for symbol_name, pins in dependencies.items():
            lines.append(f"- `{symbol_name}`: " + ", ".join(f"{item_a}={byte_block}" for item_a, byte_block in pins[:14]))
    ci_section = _as_dict(map_doc.get("ci"))
    if ci_section:
        lines += ["", "## CI", ""]
        for path, meta in list(ci_section.items())[:6]:
            lines.append(f"- `{path}` — jobs: {', '.join(meta['jobs'][:8])}"
                         + (f" · runs: {meta['runs'][0][:60]}" if meta["runs"] else ""))
    re_env = _as_list(map_doc.get("required_env"))
    if re_env:
        lines += ["", "## Environment that must be set (from .envrc)", "",
                  ", ".join(f"`{element}`" for element in re_env[:40])]
    auth = _as_dict(map_doc.get("auth"))
    if auth:
        lines += ["", "## How a test authenticates", ""]
        for rel, hits in list(auth.items())[:8]:
            lines.append(f"- `{os.path.basename(rel)}`: " + " | ".join(heading_text[:90] for heading_text in hits[:2]))
    cli_commands = _as_dict(map_doc.get("concurrency"))
    if any(cli_commands.values()):
        lines += ["", "## What cannot run beside something else", ""]
        if cli_commands.get("serial_tags"):
            lines.append("- tags demanding isolation: " + ", ".join("@"+token_text for token_text in cli_commands["serial_tags"]))
        if cli_commands.get("shared_state"):
            lines.append("- module-level shared state: " + ", ".join(cli_commands["shared_state"][:12]))
        for number in (cli_commands.get("notes") or [])[:5]:
            lines.append(f"- {number}")
    failure_signatures = _as_dict(map_doc.get("failure_signatures"))
    if failure_signatures:
        lines += ["", "## Failure messages this suite can produce", ""]
        for msg, where in list(failure_signatures.items())[:15]:
            lines.append(f"- \"{msg[:100]}\" — {', '.join(where[:2])}")
    sdks = _as_dict(map_doc.get("safe_data"))
    if sdks:
        lines += ["", "## Test data the suite already uses", ""]
        for rel, ids in list(sdks.items())[:8]:
            lines.append(f"- `{os.path.basename(rel)}`: " + ", ".join(ids[:15]))
    slow_steps = _as_dict(map_doc.get("slow_steps"))
    if slow_steps:
        lines += ["", "## Slow steps (from past runs)", ""]
        for phrase, meta in list(slow_steps.items())[:12]:
            lines.append(f"- {phrase[:70]} — up to {meta['avg_s']}s (`{meta['module']}`)")
    tmn = _as_dict(map_doc.get("tag_meaning"))
    if tmn:
        lines += ["", "## What the tags mean, where it is written down", ""]
        for tag, sense in list(tmn.items())[:15]:
            lines.append(f"- `@{tag}` — {sense[:110]}")
    fragile_locators = _as_dict(map_doc.get("fragile_locators"))
    if fragile_locators:
        lines += ["", "## Locators marked fragile, legacy or fallback", ""]
        for rel, item_list in list(fragile_locators.items())[:8]:
            lines.append(f"- `{os.path.basename(rel)}`: " + "; ".join(element[:80] for element in item_list[:4]))
    testid_owners = _as_dict(map_doc.get("testid_owners"))
    if testid_owners:
        lines += ["", f"## Which component owns which test id ({len(testid_owners)})", ""]
        for tid, owner in list(testid_owners.items())[:25]:
            lines.append(f"- `{tid}` — {owner}")
    rules_corpus = _as_list(map_doc.get("rules_corpus"))
    if rules_corpus:
        lines += ["", f"## The rules this work is held to ({len(rules_corpus)})", "",
                  ", ".join(rules_corpus[:60]) + (" …" if len(rules_corpus) > ROUTES_SHOWN else "")]
    us2 = _as_list(map_doc.get("ui_strings"))
    if us2:
        lines += ["", "## Interface strings assertions can match", "",
                  ", ".join(f"\"{element}\"" for element in us2[:40])]
    inf = _as_dict(map_doc.get("infrastructure"))
    if inf:
        lines += ["", "## Infrastructure the suite talks to", ""]
        for rel, meta in list(inf.items())[:8]:
            lines.append(f"- `{rel}` — services: {', '.join(meta['services'][:8])}"
                         + (f" · ports: {', '.join(meta['ports'][:8])}" if meta["ports"] else "")
                         + (f" · health: {meta['health'][0][:60]}" if meta["health"] else ""))
    schemas = _as_dict(map_doc.get("schemas"))
    if not isinstance(schemas, dict):
        schemas = {}
    if schemas:
        lines += ["", "## Tables and the columns tests read", ""]
        for tbl, cols in list(schemas.items())[:12]:
            lines.append(f"- `{tbl}`: " + ", ".join(cols[:12]))
    owners_section = _as_dict(map_doc.get("owners"))
    if owners_section:
        lines += ["", "## Code owners", ""]
        for path, who in list(owners_section.items())[:12]:
            lines.append(f"- `{path}` — {', '.join(who)}")
    env_differences = _as_dict(map_doc.get("env_differences"))
    if env_differences:
        lines += ["", "## Where the environments differ", ""]
        for rel, hits in list(env_differences.items())[:10]:
            lines.append(f"- `{os.path.basename(rel)}`: " + " | ".join(head_entry[:80] for head_entry in hits[:2]))
    pr2 = _as_list(map_doc.get("past_runs"))
    if pr2:
        lines += ["", "## What earlier runs of this pipeline concluded", ""]
        for outcome in pr2[:10]:
            lines.append(f"- run {outcome['run']} {outcome['ticket']}: {outcome['verdict']} — {outcome['summary'][:100]}")
    visual_baselines = _as_list(map_doc.get("visual_baselines"))
    if visual_baselines:
        lines += ["", "## Visual baselines", "", ", ".join(f"`{element}`" for element in visual_baselines[:15])]
    fst = _as_dict(map_doc.get("feature_style"))
    if fst.get("sample"):
        lines += ["", "## How a feature file is written here", "",
                  f"Sample: `{fst['sample']}`"
                  + (", uses Scenario Outline" if fst.get("uses_outlines") else ""),
                  "", "```gherkin", fst.get("first_scenario", "")[:900], "```"]
    pytest_tests = _as_dict(map_doc.get("pytest_tests"))
    if pytest_tests:
        lines += ["", f"## pytest cases ({sum(len(entry_value) for entry_value in pytest_tests.values())})", ""]
        for rel, cases in list(pytest_tests.items())[:15]:
            lines.append(f"- `{rel}`: " + ", ".join(cases[:8]))
    fixtures_section = _as_dict(map_doc.get("fixtures"))
    if fixtures_section:
        lines += ["", "## Fixtures", ""]
        for rel, fs2 in list(fixtures_section.items())[:12]:
            lines.append(f"- `{rel}`: " + ", ".join(fs2[:12]))
    markers = _as_list(map_doc.get("markers"))
    if markers:
        lines += ["", "## Markers in use", "", ", ".join(markers[:25])]
    js_tests = _as_dict(map_doc.get("js_tests"))
    if js_tests:
        lines += ["", f"## JavaScript/TypeScript tests ({len(js_tests)} files)", ""]
        for rel, names in list(js_tests.items())[:12]:
            lines.append(f"- `{rel}`: " + "; ".join(number[:60] for number in names[:5]))
    test_config = _as_dict(map_doc.get("test_config"))
    if test_config:
        lines += ["", "## Test configuration", ""]
        for symbol_name, hits in test_config.items():
            lines.append(f"- `{symbol_name}`: " + " · ".join(heading[:80] for heading in hits[:4]))
    os2 = _as_dict(map_doc.get("other_suites"))
    if os2:
        lines += ["", "## Other test suites in this repository", ""]
        for kind, files in os2.items():
            number = len(files)
            sample = list(files.items())[:3]
            desc = "; ".join(
                f"`{os.path.basename(file_path)}`: " + (
                    ", ".join(entry_value[:3]) if isinstance(entry_value, list)
                    else ", ".join((entry_value.get("tests") or entry_value.get("keywords") or [])[:3]))
                for file_path, entry_value in sample)
            lines.append(f"- **{kind}** — {number} files. {desc}")
    contracts = _as_dict(map_doc.get("contracts"))
    if any(contracts.values()):
        lines += ["", "## Contracts, schemas and mocks", ""]
        for entry_key, entry_value in contracts.items():
            if entry_value:
                lines.append(f"- **{entry_key}**: " + ", ".join(f"`{element}`" for element in entry_value[:10])
                             + (f" … +{len(entry_value)-10}" if len(entry_value) > VALUES_SHOWN else ""))
    cdet = _as_dict(map_doc.get("contract_details"))
    if any(cdet.values()):
        lines += ["", "## What those contracts actually say", ""]
        if cdet.get("endpoints"):
            lines.append("- endpoints: " + ", ".join(cdet["endpoints"][:25]))
        if cdet.get("graphql"):
            lines.append("- GraphQL types: " + ", ".join(cdet["graphql"][:25]))
        if cdet.get("migration_tables"):
            lines.append("- tables created by migrations: " + "; ".join(cdet["migration_tables"][:10]))
        if cdet.get("i18n_keys"):
            lines.append(f"- {len(cdet['i18n_keys'])} i18n keys, e.g. " + ", ".join(cdet["i18n_keys"][:12]))
        if cdet.get("flags"):
            lines.append("- feature flags: " + ", ".join(cdet["flags"][:15]))
    ctg = _as_dict(map_doc.get("ci_tags"))
    if ctg:
        lines += ["", "## Tags each CI job runs", ""]
        for path, tg2 in list(ctg.items())[:8]:
            lines.append(f"- `{path}`: " + ", ".join(tg2))
    tags = _as_dict(map_doc.get("tags"))
    if tags:
        lines += ["", "## Tags in use", "",
                  ", ".join(f"@{token_text} ({number})" for token_text, number in list(tags.items())[:30])]
    env = _as_dict(map_doc.get("environment"))
    if env:
        lines += ["", "## Environment the suite reads (name — where it is set)", ""]
        for symbol_name, files in list(env.items())[:40]:
            lines.append(f"- `{symbol_name}` — " + ", ".join(f"`{file_path}`" for file_path in files[:3]))
    vocab: dict[str, list] = {}
    phrases = sorted({token_text for texts in (map_doc.get("steps") or {}).values() for token_text in texts})
    if phrases:
        vocab["step phrases"] = phrases
    for kind, files in (map_doc.get("other_suites") or {}).items():
        glue, cases = [], []
        for map_entry in files.values():
            if isinstance(map_entry, dict):
                glue += map_entry.get("step_glue") or map_entry.get("keywords") or []
                cases += map_entry.get("tests") or []
            elif isinstance(map_entry, list):
                cases += map_entry
        if glue:
            vocab[f"{kind} glue"] = sorted(set(glue))
        elif cases:
            vocab[f"{kind} cases"] = sorted(set(cases))
    fixtures = sorted({file_path for failure_signatures in (map_doc.get("fixtures") or {}).values() for file_path in failure_signatures})
    if fixtures:
        vocab["pytest fixtures"] = fixtures
    api_methods = sorted({element for entry_value in (map_doc.get("public_api") or {}).values() for element in entry_value})
    if api_methods:
        vocab["page object methods"] = api_methods

    if vocab:
        cap = VOCAB_CAP
        total = sum(len(entry_value) for entry_value in vocab.values())
        lines += ["", f"## What you can already write with ({total})", "",
                  ("The vocabulary this suite already has. Write from these; adding a "
                  "new one is a last resort, and the overlaps above say which ones "
                  "already say the same thing."), ""]
        share = max(1, cap // max(len(vocab), 1))
        for symbol_name, item_list in vocab.items():
            lines.append(f"**{symbol_name}** ({len(item_list)})")
            lines += [f"- {element}" for element in item_list[:share]]
            if len(item_list) > share:
                lines.append(f"- … {len(item_list) - share} more in framework_map.md")

            lines.append("")

    lines += ["", "## Step modules, largest first", ""]
    for path, texts in sorted(map_doc["steps"].items(), key=lambda pair: -len(pair[1]))[:40]:
        sym = (_as_dict(map_doc.get("symbols"))).get(path, {})
        extra = ""
        if sym.get("constants"):
            extra += " · consts: " + ", ".join(sym["constants"][:6])
        lines.append(f"- `{path}` — {len(texts)} steps{extra}")
    feats = sorted(map_doc["features"].items(), key=lambda key_value: -len(key_value[1]["scenarios"]))[:12]
    if feats:
        lines += ["", "## Biggest feature files (scenario line numbers are in the full map)", ""]
        for path, file_path in feats:
            lines.append(f"- `{path}` — {len(file_path['scenarios'])} scenarios")
    return "\n".join(lines) + "\n"


def changed_since(repo: str, out_dir: str) -> list[str]:
    def _git(*arguments: str) -> str | None:
        try:
            outcome = subprocess.run(["git", "-C", repo, *arguments], capture_output=True,
                               text=True, encoding="utf-8", errors="replace",
                               timeout=15, check=False)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        return outcome.stdout if outcome.returncode == 0 else None

    heading = _git("rev-parse", "HEAD")
    if heading is None:
        return []
    heading = heading.strip()

    head_path = os.path.join(out_dir, ".pointer-head")
    try:
        with open(head_path, encoding="utf-8") as handle:
            previous = handle.read().strip()
    except OSError:
        previous = ""

    try:
        os.makedirs(out_dir, exist_ok=True)
        _write_atomic(head_path, heading + "\n")
    except OSError:
        pass

    if not previous:
        return []

    changed: set[str] = set()
    diff = _git("diff", "--name-only", "-z", f"{previous}..{heading}")
    if diff:
        changed.update(path for path in diff.split("\0") if path)
    status = _git("status", "--porcelain", "-z")
    if status:
        records = status.split("\0")
        index = 0
        while index < len(records):
            map_entry = records[index]
            index += 1
            if not map_entry:
                continue
            code, path = map_entry[:2], map_entry[3:]
            if "R" in code or "C" in code:
                index += 1
            if path:
                changed.add(path)
    return sorted(changed)


def pointer(map_path: str, brief_path: str = "", changed: list[str] | None = None) -> str:
    try:
        heads = [heading[3:].strip() for heading in map_heads(map_path)]
        size = os.path.getsize(map_path)
        brief = os.path.join(os.path.dirname(map_path) or ".", "framework_map_brief.md")
        if os.path.exists(brief):
            size += os.path.getsize(brief)
        size = max(1, size // 1024)
    except OSError as exc:
        return f"(no framework map: {exc})"
    suite = False
    try:
        with open(os.path.join(os.path.dirname(map_path) or ".",
                               "framework_map.json"), encoding="utf-8") as handle:
            counts = (json.load(handle) or {}).get("counts") or {}
        suite = bool(counts.get("step_modules") or counts.get("features"))
    except (OSError, ValueError):
        pass
    what = "this suite and the product it tests" if suite else "this repository"

    lines = [
        "## The framework map",
        "",
        (f"`{map_path}` ({size} KB with its brief) is a generated map of {what}. "
        "It is on disk on purpose: read from it, do not carry "
        "it. Ask it before grepping the repository — it already knows."),
        "",
        f"    where-are-we --out {os.path.dirname(map_path) or '.'} --ask \"the words you need\"",
        "",
        ("That prints only the rows that mention those words, whole, and says how much "
        "of each section it left out. Where it says so it ends with a handle "
        "(`more:rows:...`); `--more HANDLE`, or the `more` tool, returns that part "
        "rather than the part you have already read. "
        f"`--sections` lists what is in it. `grep` on `{map_path}` works too; "
        "reading the whole file does not — it lands in every message after it."),
        "",
        "It has these sections:",
        "",
    ]
    for heading in heads:
        text_line = f"- {heading}"
        if sum(len(element) + 1 for element in lines) + len(text_line) > state.POINTER_MAX:
            lines.append(f"- … and {len(heads) - (len(lines) - 8)} more; "
                         "`--sections` lists them all")
            break
        lines.append(text_line)
    if brief_path:
        lines += ["", f"A shorter brief of the same thing is `{brief_path}`."]
    if changed:
        shown = changed[:10]
        more = len(changed) - len(shown)
        names = ", ".join(shown)
        if more:
            names += f", … and {more} more"
        note = (f"Since the last session {len(changed)} file{'s' if len(changed) != 1 else ''} changed: {names}. "
                "Ask the map about them before reading them whole.")
        if len(("\n".join(lines) + "\n\n" + note + "\n").encode()) <= state.POINTER_MAX:
            lines += ["", note]
    return "\n".join(lines) + "\n"


def meaning_tail(out_dir: str, words: str, already: str, entry_key: int = 4,
                 room: int = 5000) -> str:
    hits = _sem.search(out_dir, words, count=entry_key + 2)
    kept = [heading for heading in hits if heading["title"] not in already][:entry_key]
    if not kept:
        return ""
    collected = "\n\n## Related by meaning\n"
    for heading in kept:
        piece = (f"\n**{heading['title']}** ({heading['source']})\n"
                 + heading["text"][:1200] + "\n")
        if len(collected) + len(piece) > room:
            break
        collected += piece
    return collected


CTAGS_HEADER = (
    "!_TAG_FILE_FORMAT\t2\t/extended format/",
    "!_TAG_FILE_SORTED\t1\t/0=unsorted, 1=sorted, 2=foldcase/",
    "!_TAG_PROGRAM_NAME\twhere-are-we\t//",
)

CTAGS_NAME = "tags"


def _ctags_ok(field: str) -> bool:
    return bool(field) and not (set(field) & {"\t", "\n", "\r"}) \
        and field[0] > "!"


def ctags(map_doc: dict, out_dir: str = "") -> str:
    base = out_dir or (map_doc.get("repo") or "")
    map_rows = set()
    for symbol_name, sites in _as_dict(map_doc.get("spans")).items():
        if not _ctags_ok(symbol_name):
            continue
        for site in sites:
            if not isinstance(site, dict):
                continue
            path, start = site.get("file"), site.get("start")
            kind = site.get("kind") or "unknown"
            if not path or not isinstance(start, int):
                continue
            if base:
                with contextlib.suppress(ValueError):
                    path = os.path.relpath(path, base)
            if not _ctags_ok(path) or not _ctags_ok(kind):
                continue
            end = site.get("end")
            map_row = f'{symbol_name}\t{path}\t{start};"\tkind:{kind}\tline:{start}'
            if isinstance(end, int):
                map_row += f"\tend:{end}"
            map_rows.add(map_row)
    lines = list(CTAGS_HEADER) + sorted(map_rows, key=lambda outcome: outcome.encode("utf-8"))
    return "\n".join(lines) + "\n"


COST_SCHEMA = "where-are-we-cost/1"
EXPORT_SCHEMA = "where-are-we-export/1"

BYTES_PER_TOKEN = 4


def section_costs(content: str) -> tuple[int, list[dict]]:
    header, sections, current = 0, [], None
    for text_line in content.splitlines(keepends=True):
        size = len(text_line.encode("utf-8"))
        if text_line.startswith("## "):
            current = {"section": text_line.strip(), "rows": 0, "bytes": size,
                       "text": text_line}
            sections.append(current)
        elif current is None:
            header += size
        else:
            current["bytes"] += size
            current["rows"] += 1 if is_row(text_line) else 0
            current["text"] += text_line
    return header, sections


def _file_costs(path: str) -> dict:
    with open(path, encoding="utf-8", newline="") as handle:
        content = handle.read()
    header, sections = section_costs(content)
    for map_row in sections:
        map_row["file"] = os.path.basename(path)
    return {"file": path, "bytes": len(content.encode("utf-8")),
            "header_bytes": header, "sections": sections}


def map_costs(map_path: str) -> tuple[list[dict], list[dict]]:
    files = [_file_costs(map_path)]
    counted = list(files[0]["sections"])
    have = {row_cells["section"] for row_cells in counted}
    brief = os.path.join(os.path.dirname(map_path) or ".", BRIEF_NAME)
    if os.path.exists(brief):
        map_entry = _file_costs(brief)
        files.append(map_entry)
        counted += [map_row for map_row in map_entry["sections"]
                    if map_row["section"] not in have]
    return files, counted


def _token_counter():
    try:
        return _sem.token_counter()
    except (ImportError, OSError, RuntimeError, ValueError):
        return None


def cost(map_path: str, threshold: int = 0, *, as_json: bool = False) -> str:
    files, sections = map_costs(map_path)

    counter = _token_counter()
    label = "estimate" if counter is None else counter[0]
    for map_entry in files:
        for map_row in map_entry["sections"]:
            map_row["tokens"] = (map_row["bytes"] // BYTES_PER_TOKEN if counter is None
                             else counter[1](map_row["text"]))
    total_bytes = sum(outcome["bytes"] for outcome in sections)
    total_tokens = sum(outcome["tokens"] for outcome in sections)

    shown = sorted((outcome for outcome in sections if outcome["bytes"] >= threshold),
                   key=lambda outcome: (-outcome["bytes"], outcome["section"]))
    hidden = len(sections) - len(shown)
    total = {"sections": len(sections), "rows": sum(outcome["rows"] for outcome in sections),
             "bytes": total_bytes, "tokens": total_tokens}
    kept = {id(completed) for completed in sections}
    measured = [{"file": error["file"], "bytes": error["bytes"],
                 "header_bytes": error["header_bytes"],
                 "section_bytes": sum(outcome["bytes"] for outcome in error["sections"]),
                 "sections": len(error["sections"]),
                 "counted": sum(1 for outcome in error["sections"] if id(outcome) in kept)}
                for error in files]
    if as_json:
        return json.dumps({
            "schema": COST_SCHEMA,
            "map": map_path,
            "measured": measured,
            "tokens": {"label": label,
                       "bytes_per_token": BYTES_PER_TOKEN if counter is None else None},
            "threshold": threshold,
            "header_bytes": sum(error["header_bytes"] for error in files),
            "hidden": hidden,
            "sections": [{entry_key: entry_value for entry_key, entry_value in reply.items() if entry_key != "text"}
                         for reply in shown],
            "total": total,
        }, indent=2) + "\n"

    how = (f"tokens are an estimate: bytes / {BYTES_PER_TOKEN}, since no "
           "installed extra carries a tokenizer."
           if counter is None else f"tokens are exact, counted by {label}.")
    heads = ("bytes", "tokens", "rows")
    widths = [max([len(heading)] + [len(str(outcome[heading])) for outcome in shown]) for heading in heads]
    where = map_path + (" and the brief beside it" if len(files) > 1 else "")
    lines = [
        f"{len(sections)} sections in {where}, heaviest first.",
        how,
        "",
        (f"{'bytes':>{widths[0]}}  {'tokens':>{widths[1]}}  "
        f"{'rows':>{widths[2]}}  section"),
    ]
    lines.extend(f"{outcome['bytes']:>{widths[0]}}  {outcome['tokens']:>{widths[1]}}  "
                 f"{outcome['rows']:>{widths[2]}}  {outcome['section']}"
                 for outcome in shown)
    lines += ["", (f"total: {total['sections']} sections, {total['bytes']} bytes, "
                  f"{total['tokens']} tokens ({label}), {total['rows']} rows")]
    if hidden:
        lines.append(f"{hidden} section{'' if hidden == 1 else 's'} under "
                     f"{threshold} bytes not shown")
    for error, map_doc in zip(files, measured, strict=False):
        skipped = map_doc["sections"] - map_doc["counted"]
        lines.append(
            f"measured: {error['file']} is {map_doc['bytes']} bytes, "
            f"{map_doc['header_bytes']} of header and {map_doc['section_bytes']} in "
            f"{map_doc['sections']} section{'' if map_doc['sections'] == 1 else 's'}"
            + (f", {skipped} of which the map already has and this does not "
               "count twice" if skipped else ""))
    return "\n".join(lines) + "\n"


def export(map_path: str) -> str:
    out_dir = os.path.dirname(map_path) or "."
    content = map_text(map_path)
    _files, sections = map_costs(map_path)

    incomplete = []
    for heading, body_text in _blocks(content):
        if heading.strip().lower() == "## this map is incomplete":
            incomplete = [text_line for text_line in body_text if text_line.strip()]
            break

    try:
        with open(os.path.join(out_dir, "framework_map.json"), encoding="utf-8") as handle:
            indexed = _as_dict((json.load(handle) or {}).get("indexed"))
    except (OSError, ValueError):
        indexed = {}
    try:
        with open(os.path.join(out_dir, BRIEF_NAME), encoding="utf-8") as handle:
            brief_text = handle.read()
    except OSError:
        brief_text = ""

    lines = [
        "# where-are-we export",
        "",
        (f"`{EXPORT_SCHEMA}`. One file standing on its own: what this map "
        "admits it is missing, what it indexed, what its sections are and "
        "what each of them costs, then the brief. Built from "
        f"`{map_path}`; where that file is readable, ask it instead, since it "
        "holds every row this leaves out."),
        "",
        "## Export",
        "",
        "**Incomplete**",
        "",
    ]
    lines += incomplete or ["- nothing was cut: no bound this build has was reached"]
    lines += ["", "**Indexed**", ""]
    lines += ([f"- {role}: {count} files" for role, count in sorted(indexed.items())]
              or ["- the map on disk records no counts"])
    lines += ["", "**Sections**", ""]
    lines += [f"- `{outcome['section']}` - {outcome['bytes']} bytes, {outcome['rows']} "
              f"row{'' if outcome['rows'] == 1 else 's'}" for outcome in sections]
    lines += ["", (f"- total: {len(sections)} sections, "
                  f"{sum(reply['bytes'] for reply in sections)} bytes"), ""]
    return "\n".join(lines) + "\n" + brief_text
