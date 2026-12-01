
import contextlib
import json
import os
import subprocess

from where_are_we import semantic as _sem
from where_are_we._mapper import state
from where_are_we._mapper.state import TRUNCATED
from where_are_we._mapper.walk import _write_atomic
from where_are_we.ask import BRIEF_NAME, _blocks, fit_lines, is_row, map_heads, map_text
from where_are_we.model import (
    CountByName,
    FeatureEntry,
    FeatureLink,
    FileCost,
    JsonObject,
    MapDocument,
    MeasuredFile,
    SectionCost,
    TokenCounter,
    descending_value_length,
    load_json,
)

VOCAB_CAP = int(os.getenv("WAWE_VOCAB", "0")) or 10 ** 9

FILES_SHOWN = 20
METHODS_SHOWN = 16
ROUTES_SHOWN = 60
VALUES_SHOWN = 10


def _located_files(map_doc: MapDocument) -> list[tuple[str, list[str]]]:
    return [("Page objects", map_doc["page_objects"]), ("Drivers", map_doc["drivers"]),
            ("behave environment", map_doc["behave_environment_files"]), ("Scripts", map_doc["scripts"])]


def digest(map_doc: MapDocument) -> str:
    counts_section = map_doc["counts"]
    lines = [
        "# Framework map",
        "",
        (f"Built from `{map_doc['repo']}` at the start of this run: "
        f"{counts_section['step_modules']} step modules, {counts_section['steps']} step phrases, "
        f"{counts_section['features']} feature files, {counts_section['scenarios']} scenarios."),
        "",
    ]
    if TRUNCATED:
        lines += ["## This map is incomplete", ""]
        lines += [f"- {note}" for note in TRUNCATED]
        lines += [""]
    lines += ["## Where things are"]
    for label, located in _located_files(map_doc):
        if located:
            lines.append(f"- **{label}**: " + ", ".join(f"`{path_item}`" for path_item in located[:8]))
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


def brief(map_doc: MapDocument) -> str:
    counts_section = map_doc["counts"]
    lines = [
        "# Framework map (brief)",
        "",
        (f"{counts_section['step_modules']} step modules / {counts_section['steps']} step phrases, "
        f"{counts_section['features']} feature files / {counts_section['scenarios']} scenarios. "
        "Full map with every step phrase: `framework_map.md` in this run's "
        "directory — grep that file instead of grepping the repository."),
        "",
    ]
    if TRUNCATED:
        lines += ["## This map is incomplete", ""]
        lines += [f"- {note}" for note in TRUNCATED]
        lines += [""]
    stated = map_doc["stated"]
    if stated:
        lines += ["## What this repository says it is", ""]
        if stated.get("name"):
            lines.append(f"- **{stated['name']}**" + (f" — {stated.get('purpose','')}" if stated.get("purpose") else ""))
        conventions_stated = stated.get("conventions")
        if isinstance(conventions_stated, list):
            lines += [f"- {convention}" for convention in conventions_stated[:12]]
        entry_points_stated = stated.get("entry_points")
        if isinstance(entry_points_stated, dict):
            lines += [f"- `{cmd}` — {what}" for cmd, what in entry_points_stated.items()]
        if stated.get("notes"):
            lines.append(f"- {stated['notes']}")
        lines.append("")
    languages = map_doc["languages"]
    if languages:
        lines += ["## What this codebase is made of", "",
                  ", ".join(f"{entry_key} ({number})" for entry_key, number in list(languages.items())[:10]), ""]
    entry_section = map_doc["entry"]
    if entry_section:
        lines += ["## Where it starts", ""]
        for entry_key, entry_value in list(entry_section.items())[:10]:
            if entry_key == "package.json scripts":
                lines.append("- npm scripts: " + ", ".join(f"`{first_item}` → {block[:40]}" for first_item, block in entry_value[:8]))
            elif isinstance(entry_value, list):
                lines.append(f"- {entry_key}: " + ", ".join(str(element)[:60] for element in entry_value[:8]))
        lines.append("")
    workspaces = map_doc["workspaces"]
    if workspaces:
        lines += ["## Monorepo layout", "", ", ".join(f"`{element}`" for element in workspaces[:12]), ""]
    routes_served = map_doc["routes_served"]
    if routes_served:
        lines += [f"## HTTP routes this codebase serves ({len(routes_served)})", ""]
        for outcome in routes_served[:30]:
            lines.append(f"- {outcome}")
        lines.append("")
    md2 = map_doc["models"]
    if md2:
        lines += ["## Data model", ""]
        for symbol_name, fields in list(md2.items())[:15]:
            lines.append(f"- `{symbol_name}`: " + ", ".join(fields[:12]))
        lines.append("")
    exports = map_doc["exports"]
    if exports:
        lines += ["## Public surface of the code", ""]
        for rel, names in list(exports.items())[:20]:
            lines.append(f"- `{rel}`: " + ", ".join(names[:10]))
        lines.append("")
    import_graph = map_doc["import_graph"]
    if import_graph:
        lines += ["## How the top-level packages depend on each other", ""]
        for top, deps in import_graph.items():
            lines.append(f"- `{top}` → " + ", ".join(deps))
        lines.append("")
    def _sect(title: str, map_rows: list[str]) -> None:
        if map_rows:
            lines.extend(["## " + title, "", *map_rows, ""])

    messaging = map_doc["messaging"]
    _sect("Queues, topics and subjects",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:10]) for entry_key, entry_value in list(messaging.items())[:12]])
    grpc = map_doc["grpc"]
    _sect("gRPC services", [f"- `{entry_key}`: " + ", ".join(entry_value[:12]) for entry_key, entry_value in list(grpc.items())[:12]])
    sch = map_doc["schedules"]
    _sect("Scheduled work",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:6]) for entry_key, entry_value in list(sch.items())[:12]])
    kubernetes = map_doc["kubernetes"]
    _sect("Kubernetes and Helm",
          [f"- `{entry_key}` — {', '.join(entry_value['kinds'][:6])}: {', '.join(entry_value['names'][:6])}"
           for entry_key, entry_value in list(kubernetes.items())[:12]])
    iac = map_doc["iac"]
    _sect("Infrastructure as code",
          [f"- `{entry_key}`: " + ", ".join(f"{first_item}.{block}" for first_item, block in entry_value[:10]) for entry_key, entry_value in list(iac.items())[:10]])
    cache_keys = map_doc["cache_keys"]
    _sect("Cache keys", ["- " + ", ".join(f"`{element}`" for element in cache_keys[:25])] if cache_keys else [])
    permissions = map_doc["permissions"]
    _sect("Permissions and roles",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:10]) for entry_key, entry_value in list(permissions.items())[:12]])
    observability = map_doc["observability"]
    observed = [("metrics", observability["metrics"]), ("log_fields", observability["log_fields"]),
                ("spans", observability["spans"])]
    _sect("Observability", [f"- {entry_key}: " + ", ".join(entry_value[:15]) for entry_key, entry_value in observed if entry_value])
    error_types = map_doc["error_types"]
    _sect("Error types", ["- " + ", ".join(f"`{entry_key}` ({entry_value})" for entry_key, entry_value in list(error_types.items())[:20])] if error_types else [])
    cli_commands = map_doc["cli_commands"]
    _sect("Command line",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:12]) for entry_key, entry_value in list(cli_commands.items())[:10]])
    frontend = map_doc["frontend"]
    frontend_parts = [("components", frontend["components"]), ("stores", frontend["stores"]),
                      ("hooks", frontend["hooks"])]
    _sect("Frontend", [f"- {entry_key}: " + ", ".join(str(element) for element in entry_value[:15]) for entry_key, entry_value in frontend_parts if entry_value])
    adrs = map_doc["adrs"]
    _sect("Architecture decisions", [f"- {element}" for element in adrs[:15]])
    cov = map_doc["coverage_reports"]
    _sect("Coverage reports", [f"- `{entry_key}`: " + ", ".join(entry_value) for entry_key, entry_value in list(cov.items())[:6]])
    hotspots = map_doc["hotspots"]
    _sect("Largest files", ["- " + ", ".join(hotspots[:12])] if hotspots else [])
    dependency_licenses = map_doc["dependency_licenses"]
    _sect("Declared licenses", [f"- `{entry_key}`: " + ", ".join(entry_value[:6]) for entry_key, entry_value in list(dependency_licenses.items())[:6] if entry_value])

    call_graph_files = map_doc["call_graph_files"]
    _sect("Who calls whom, across files",
          [f"- `{entry_key}` → " + ", ".join(entry_value[:6]) for entry_key, entry_value in list(call_graph_files.items())[:20]])
    data_flow = map_doc["data_flow"]
    _sect("Which code touches which table",
          [f"- `{os.path.basename(entry_key)}`: {', '.join(entry_value['paths'][:4])} ↔ {', '.join(entry_value['tables'][:5])}"
           for entry_key, entry_value in list(data_flow.items())[:15]])
    blame_owners = map_doc["blame_owners"]
    _sect("Who has been touching what (last year)",
          [f"- `{entry_key}` — {', '.join(entry_value)}" for entry_key, entry_value in list(blame_owners.items())[:15]])
    cbf = map_doc["coverage_by_file"]
    _sect("Coverage by file",
          [f"- `{entry_key}` — {entry_value}" for entry_key, entry_value in list(cbf.items())[:20]])
    dep2 = map_doc["deprecations"]
    _sect("Deprecations",
          [f"- `{os.path.basename(entry_key)}`: " + " | ".join(entry_value[:2]) for entry_key, entry_value in list(dep2.items())[:12]])
    api_versions = map_doc["api_versions"]
    _sect("API versions in use", ["- " + ", ".join(api_versions)] if api_versions else [])
    doc_drift = map_doc["doc_drift"]
    _sect("Documentation pointing at things that are not there",
          [f"- {member}" for member in doc_drift[:15]])

    mss = map_doc["more_suites"]
    _sect("More test suites",
          [f"- **{entry_key}** — {len(entry_value)} files: " + ", ".join(os.path.basename(element) for element in list(entry_value)[:4])
           for entry_key, entry_value in mss.items()])
    data_stack = map_doc["data_stack"]
    _sect("Data engineering",
          ([f"- dbt models: {len(data_stack['dbt_models'])}"] if data_stack.get("dbt_models") else [])
          + (["- Airflow: " + ", ".join(f"`{os.path.basename(entry_key)}` ({len(entry_value)} tasks)"
                                        for entry_key, entry_value in list(data_stack["airflow_dags"].items())[:6])]
             if data_stack.get("airflow_dags") else [])
          + ([f"- Spark jobs: {len(data_stack['spark_jobs'])}"] if data_stack.get("spark_jobs") else [])
          + ([f"- notebooks: {len(data_stack['notebooks'])}"] if data_stack.get("notebooks") else []))
    build_systems = map_doc["build_systems"]
    _sect("Build systems", [f"- **{entry_key}**: " + "; ".join(entry_value[:4]) for entry_key, entry_value in build_systems.items()])
    stores = map_doc["stores"]
    _sect("Datastores and brokers", [f"- {entry_key}: " + ", ".join(entry_value[:12]) for entry_key, entry_value in stores.items()])
    obs_config = map_doc["obs_config"]
    _sect("Observability and policy configuration",
          [f"- {entry_key}: " + ", ".join(str(element)[:70] for element in entry_value[:5]) for entry_key, entry_value in obs_config.items()])
    perf_suites = map_doc["perf_suites"]
    _sect("Load testing", [f"- {entry_key}: " + ", ".join(os.path.basename(element) for element in entry_value[:8])
                           for entry_key, entry_value in perf_suites.items()])
    fac = map_doc["factories"]
    _sect("Test data factories",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(element for element in entry_value[:8] if element)
           for entry_key, entry_value in list(fac.items())[:10]])

    dbc = map_doc["db_constraints"]
    _sect("Indexes and constraints",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:10]) for entry_key, entry_value in list(dbc.items())[:12]])
    gen = map_doc["generated"]
    _sect("Generated code — do not edit by hand",
          [f"- `{entry_key}` — {entry_value}" for entry_key, entry_value in list(gen.items())[:15]])
    types_declared = map_doc["types_declared"]
    _sect("Types declared",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:12]) for entry_key, entry_value in list(types_declared.items())[:15]])
    defs = map_doc["definitions"]
    if defs:
        _cap = 80
        map_rows = [f"- `{symbol_name}` — {loc}" for symbol_name, loc in sorted(defs.items())[:_cap]]
        if len(defs) > _cap:
            map_rows.append(f"… {len(defs) - _cap} more declared names; ask `defines`")
        _sect("Defined here", map_rows)
    ebs = map_doc["env_by_service"]
    _sect("Environment by service",
          [f"- `{entry_key}`: " + ", ".join(entry_value[:12]) for entry_key, entry_value in list(ebs.items())[:15]])
    client_policies = map_doc["client_policies"]
    _sect("Retries, timeouts, breakers and limits",
          [f"- `{os.path.basename(entry_key)}`: " + " | ".join(entry_value[:2]) for entry_key, entry_value in list(client_policies.items())[:12]])
    transactions = map_doc["transactions"]
    _sect("Transactions and idempotency",
          [f"- `{os.path.basename(entry_key)}`: " + " | ".join(entry_value[:2]) for entry_key, entry_value in list(transactions.items())[:10]])
    logging_config = map_doc["logging_config"]
    _sect("Logging configuration", [f"- `{entry_key}`: " + ", ".join(entry_value) for entry_key, entry_value in list(logging_config.items())[:8]])
    tpl = map_doc["templates"]
    _sect("What the repository asks contributors for",
          [f"- `{entry_key}`: " + ", ".join(str(element)[:60] for element in entry_value[:8]) for entry_key, entry_value in tpl.items() if entry_value])
    license_headers = map_doc["license_headers"]
    _sect("License headers", ["- " + ", ".join(f"{entry_key} ({number})" for entry_key, number in license_headers.items())] if license_headers else [])

    locked = map_doc["locked"]
    _sect("What is actually installed",
          [f"- `{entry_key}`: " + ", ".join(entry_value[:12]) for entry_key, entry_value in locked.items()])
    scd = map_doc["status_codes"]
    _sect("Status codes the code returns",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:10]) for entry_key, entry_value in list(scd.items())[:12]])
    outbound = map_doc["outbound"]
    _sect("Services this code calls",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:6]) for entry_key, entry_value in list(outbound.items())[:12]])
    k8s_runtime = map_doc["k8s_runtime"]
    _sect("How pods are kept alive",
          [f"- `{os.path.basename(entry_key)}` — probes: {', '.join(entry_value['probes'][:3]) or 'none'}"
           f" · resources: {', '.join(entry_value['resources'][:4]) or 'unset'}"
           f" · replicas: {', '.join(entry_value['replicas'][:2]) or '—'}"
           for entry_key, entry_value in list(k8s_runtime.items())[:10]])
    ast_ = map_doc["assets"]
    _sect("Assets", ["- " + ", ".join(f"{entry_key} ({number})" for entry_key, number in ast_.items())] if ast_ else [])
    ts2 = map_doc["topic_schemas"]
    _sect("Which schema belongs to which topic",
          [f"- `{os.path.basename(entry_key)}`: {', '.join(entry_value['topics'][:4])} ↔ {', '.join(entry_value['schemas'][:4])}"
           for entry_key, entry_value in list(ts2.items())[:10]])
    flag_uses = map_doc["flag_uses"]
    _sect("Where flags are branched on",
          [f"- `{os.path.basename(entry_key)}`: " + ", ".join(entry_value[:8]) for entry_key, entry_value in list(flag_uses.items())[:12]])
    time_assumptions = map_doc["time_assumptions"]
    _sect("Assumptions about time and locale",
          [f"- `{os.path.basename(entry_key)}`: " + " | ".join(entry_value[:2]) for entry_key, entry_value in list(time_assumptions.items())[:10]])
    complexity = map_doc["complexity"]
    _sect("The functions that carry the complexity", [f"- {entry_item}" for entry_item in complexity[:15]])
    clones = map_doc["clones"]
    _sect("Blocks that appear more than once",
          [f"- `{entry_key}` ≈ " + ", ".join(entry_value[:3]) for entry_key, entry_value in list(clones.items())[:12]])

    loc_section = map_doc["loc"]
    _sect("Lines of code", ["- " + ", ".join(f"{entry_key}: {entry_value:,}" for entry_key, entry_value in list(loc_section.items())[:10])] if loc_section else [])
    test_ratio = map_doc["test_ratio"]
    _sect("How much of this is tests",
          [f"- {test_ratio.get('test_files')} test files of {test_ratio.get('code_files')} ({test_ratio.get('share')})"] if test_ratio else [])
    dfl = map_doc["dead_files"]
    _sect("Files nothing imports", ["- " + ", ".join(f"`{element}`" for element in dfl[:20])] if dfl else [])
    cycles = map_doc["cycles"]
    _sect("Circular dependencies", [f"- {element}" for element in cycles[:12]])
    sdks = map_doc["sdks"]
    _sect("Third-party services this code talks to",
          [f"- **{entry_key}** — {', '.join(entry_value[:5])}" for entry_key, entry_value in list(sdks.items())[:15]])
    quality_tools = map_doc["quality_tools"]
    _sect("What polices this repository",
          [f"- `{entry_key}`: " + ", ".join(str(element)[:50] for element in entry_value[:8]) for entry_key, entry_value in list(quality_tools.items())[:10]])
    releases = map_doc["releases"]
    _sect("Releases", ["- " + ", ".join(releases[:12])] if releases else [])
    changelog_entries = map_doc["changelog_entries"]
    _sect("Changelog",
          ["- " + ", ".join(f"{left_item}{' (' + block_text + ')' if block_text else ''}" for left_item, block_text in changelog_entries[:12])] if changelog_entries else [])
    dsi = map_doc["docs_site"]
    _sect("Documentation site",
          [f"- `{entry_key}`: " + ", ".join(str(element)[:40] for element in entry_value[:8]) for entry_key, entry_value in dsi.items()])
    env_parity = map_doc["env_parity"]
    _sect("Environment parity",
          (["- set in CI only: " + ", ".join(env_parity["in_ci_only"][:15])] if env_parity.get("in_ci_only") else [])
          + (["- in the example only: " + ", ".join(env_parity["in_example_only"][:15])]
             if env_parity.get("in_example_only") else []))
    binaries_routes = map_doc["binaries_routes"]
    _sect("Which binary serves what",
          [f"- `{entry_key}`: " + ", ".join(entry_value[:6]) for entry_key, entry_value in list(binaries_routes.items())[:8]])

    lines += ["## How this suite is built", ""]
    for layer_name, layer_description in map_doc["layers"].items():
        lines.append(f"- **{layer_name}** — {layer_description}")
    lines.append("")
    for label, located in _located_files(map_doc):
        if located:
            lines.append(f"- **{label}**: " + ", ".join(f"`{path_item}`" for path_item in located[:6]))
    entry_points = map_doc["entry_points"]
    if entry_points:
        lines += ["", "## How a scenario is run", ""]
        for path, usage in list(entry_points.items())[:5]:
            lines.append(f"- `{path}`: " + "; ".join(usage))
    api = map_doc["public_api"]
    if api:
        lines += ["", "## What a step may call", ""]
        for path, methods in api.items():
            lines.append(f"- `{path}`: " + ", ".join(methods[:16])
                         + (f" … +{len(methods)-16} more in the full map" if len(methods) > METHODS_SHOWN else ""))
    module_docs = map_doc["module_docs"]
    if module_docs:
        lines += ["", "## What each module says it is for", ""]
        for path, document in list(module_docs.items())[:20]:
            lines.append(f"- `{path}` — {document.splitlines()[0][:180]}")
    docs = map_doc["docs"]
    if docs:
        lines += ["", "## The suite's own documentation", ""]
        for path, doc_entry in list(docs.items())[:12]:
            lines.append(f"- `{path}` — " + ", ".join(doc_entry["headings"][:6]))
    feature_links = map_doc["feature_links"]
    if feature_links:
        lines += ["", "## Which feature is served by which modules", ""]
        for path, link in sorted(feature_links.items(), key=_step_module_count)[:20]:
            if not link["step_modules"]:
                continue
            lines.append(f"- `{os.path.basename(path)}` → steps: "
                         + ", ".join(os.path.basename(element) for element in link["step_modules"][:6])
                         + (" · pages: " + ", ".join(os.path.basename(element) for element in link["page_objects"][:4])
                            if link["page_objects"] else ""))
    helpers = map_doc["helpers"]
    if helpers:
        lines += ["", "## Shared helpers outside steps and page objects", ""]
        for path, methods in list(helpers.items())[:12]:
            lines.append(f"- `{path}`: " + ", ".join(methods[:10]))
    hooks = map_doc["hooks"]
    if isinstance(hooks, dict) and hooks:
        lines += ["", "## behave hooks and what they do", ""]
        for symbol_name, hook_info in list(hooks.items())[:12]:
            lines.append(f"- `{symbol_name}` — {hook_info['doc'] or 'no docstring'}"
                         + (f" · calls: {', '.join(hook_info['calls'][:8])}" if hook_info["calls"] else ""))
    product = map_doc["product"]
    if any(product.values()):
        lines += ["", "## The product under test", ""]
        if product.get("routes"):
            lines.append("- routes: " + ", ".join(product["routes"][:20]))
        if product.get("storage_keys"):
            lines.append("- localStorage keys: " + ", ".join(product["storage_keys"][:20]))
        if product.get("api_paths"):
            lines.append("- API: " + ", ".join(product["api_paths"][:20]))
    testids = map_doc["testids"]
    if testids.get("product") or testids.get("suite"):
        lines += ["", "## Test ids", ""]
        if testids.get("product"):
            lines.append(f"- product exposes {len(testids['product'])}: "
                         + ", ".join(testids["product"][:25]) + " … (full list in the full map)")
        if testids.get("suite"):
            lines.append(f"- suite drives {len(testids['suite'])}: " + ", ".join(testids["suite"][:15]))
    data_files = map_doc["data_files"]
    if data_files:
        lines += ["", "## Test data and fixtures", "",
                  ", ".join(f"`{element}`" for element in data_files[:20])
                  + (f" … +{len(data_files)-20}" if len(data_files) > FILES_SHOWN else "")]
    reporting = map_doc["reporting"]
    if reporting:
        lines += ["", "## Reporting and artefacts", ""]
        for keyword, files in reporting.items():
            lines.append(f"- {keyword}: " + ", ".join(f"`{os.path.basename(file_path)}`" for file_path in files))
    quarantine = map_doc["quarantine"]
    if quarantine:
        lines += ["", "## Quarantined / known-unstable", ""]
        for path, marks in list(quarantine.items())[:15]:
            lines.append(f"- `{os.path.basename(path)}` — " + ", ".join("@"+element for element in marks[:6]))
    locators = map_doc["locators"]
    if locators:
        lines += ["", "## Locator constants", ""]
        for path, item_list in list(locators.items())[:8]:
            lines.append(f"- `{os.path.basename(path)}`: " + "; ".join(item_list[:8]))
    timings = map_doc["timings"]
    if timings:
        lines += ["", "## Timeouts, waits and budgets", ""]
        for path, item_list in list(timings.items())[:10]:
            lines.append(f"- `{os.path.basename(path)}`: " + "; ".join(item_list[:10]))
    behave_config = map_doc["behave_config"]
    if behave_config:
        lines += ["", "## behave configuration", ""]
        for symbol_name, body_text in behave_config.items():
            first = " · ".join(text_line.strip() for text_line in body_text.splitlines() if text_line.strip())[:300]
            lines.append(f"- `{symbol_name}`: {first}")
    coverage_docs = map_doc["coverage_docs"]
    if coverage_docs:
        lines += ["", "## Coverage documents (ticket → scenarios)", ""]
        for path, coverage_doc in list(coverage_docs.items())[:6]:
            lines.append(f"- `{path}` — {len(coverage_doc['tickets'])} tickets: "
                         + ", ".join(coverage_doc["tickets"][:12]))
    env_setup = map_doc["env_setup"]
    if env_setup:
        lines += ["", "## Bringing the environment up", ""]
        for path, setup_entry in list(env_setup.items())[:8]:
            lines.append(f"- `{os.path.basename(path)}` — flags: "
                         + ", ".join(setup_entry["flags"][:8])
                         + (" · ports: " + ", ".join(setup_entry["ports"][:6]) if setup_entry["ports"] else ""))
    backend = map_doc["backend"]
    if any(backend.values()):
        lines += ["", "## Backend the tests touch", ""]
        if backend.get("endpoints"):
            lines.append("- endpoints: " + ", ".join(backend["endpoints"][:20]))
        if backend.get("tables"):
            lines.append("- tables queried: " + ", ".join(backend["tables"][:20]))
        if backend.get("seed_scripts"):
            lines.append("- seeding: " + ", ".join(f"`{os.path.basename(element)}`" for element in backend["seed_scripts"][:8]))
    api_tests = map_doc["api_tests"]
    if api_tests:
        lines += ["", "## API-level features (not UI)", "",
                  ", ".join(f"`{os.path.basename(element)}`" for element in api_tests[:20])]
    conventions = map_doc["conventions"]
    if conventions:
        lines += ["", "## Repository conventions", ""]
        for symbol_name, body_text in conventions.items():
            heading = " · ".join(text_line.strip("# ").strip() for text_line in body_text.splitlines()
                              if text_line.startswith("#"))[:240]
            lines.append(f"- `{symbol_name}`: {heading}")
    scenario_history = map_doc["scenario_history"]
    if scenario_history:
        lines += ["", "## What past runs measured (slowest first)", ""]
        for symbol_name, scenario_runs in list(scenario_history.items())[:20]:
            lines.append(f"- {symbol_name[:90]} — ~{scenario_runs['avg_s']}s"
                         + (f", failed {scenario_runs['failed']}\N{MULTIPLICATION SIGN}" if scenario_runs["failed"] else ""))
    dir_readmes = map_doc["dir_readmes"]
    if dir_readmes:
        lines += ["", "## What each directory says it is", ""]
        for dir_name, readme in sorted(dir_readmes.items())[:40]:
            lines.append(f"- `{dir_name}` — {readme['summary'] or ', '.join(readme['headings'][:4])}")
    near_duplicates = map_doc["near_duplicates"]
    if near_duplicates:
        lines += ["", f"## Steps that overlap ({len(near_duplicates)} pairs) — check whether one already does what you need", ""]
        for overlap in near_duplicates[:20]:
            lines.append(f"- {overlap['similarity']}: \"{overlap['a'][:60]}\" (`{os.path.basename(overlap['a_in'])}`)"
                         f" ≈ \"{overlap['b'][:60]}\" (`{os.path.basename(overlap['b_in'])}`)")
    call_graph = map_doc["call_graph"]
    if call_graph:
        lines += ["", "## What each step calls", ""]
        for symbol_name, calls in list(call_graph.items())[:25]:
            lines.append(f"- `{symbol_name}` → " + ", ".join(calls[:8]))
    artefacts = map_doc["artefacts"]
    if artefacts:
        lines += ["", "## What a run leaves behind", "",
                  ", ".join(f"`{entry_key}`" for entry_key in list(artefacts)[:25])]
    dup = map_doc["duplicates"]
    if dup:
        lines += ["", f"## Duplicate step phrases ({len(dup)} collisions) — reuse, do not re-declare", ""]
        for norm, owners in list(dup.items())[:20]:
            where = ", ".join(f"`{os.path.basename(outcome)}`" for outcome, _ in owners[:4])
            lines.append(f"- \"{norm[:80]}\" — {where}")
    unused_steps = map_doc["unused_steps"]
    if unused_steps:
        total = sum(len(entry_value) for entry_value in unused_steps.values())
        lines += ["", f"## Step phrases no feature uses ({total}) — dead weight, do not imitate", ""]
        for rel, dead in list(unused_steps.items())[:10]:
            lines.append(f"- `{os.path.basename(rel)}`: " + "; ".join(element[:60] for element in dead[:4]))
    unused_api = map_doc["unused_api"]
    if unused_api:
        lines += ["", "## Page-object methods nothing calls", ""]
        for rel, dead in list(unused_api.items())[:8]:
            lines.append(f"- `{os.path.basename(rel)}`: " + ", ".join(dead[:8]))
    db = map_doc["debts"]
    if db:
        lines += ["", f"## Admitted debts (TODO/FIXME/skip) in {len(db)} files", ""]
        for rel, item_list in list(db.items())[:12]:
            lines.append(f"- `{os.path.basename(rel)}`: " + " | ".join(item_list[:2]))
    git_history = map_doc["git_history"]
    if git_history:
        lines += ["", "## Most-changed files, last 90 days", ""]
        counts = map_doc["git_commits"]
        for rel, entry_list in list(git_history.items())[:12]:
            lines.append(f"- `{rel}`: {counts.get(rel) or len(entry_list)} "
                         f"commits, latest: {entry_list[0][:80]}")
    ticket_links = map_doc["ticket_links"]
    if ticket_links:
        lines += ["", "## Recent tickets and the files they touched", ""]
        for token_text, ticket_link in list(ticket_links.items())[:12]:
            lines.append(f"- {token_text}: {ticket_link['subject'][:60]} → "
                         + ", ".join(os.path.basename(file_path) for file_path in ticket_link["files"][:4]))
    dependencies = map_doc["dependencies"]
    if dependencies:
        lines += ["", "## Dependencies", ""]
        for symbol_name, pins in dependencies.items():
            lines.append(f"- `{symbol_name}`: " + ", ".join(f"{item_a}={byte_block}" for item_a, byte_block in pins[:14]))
    ci_section = map_doc["ci"]
    if ci_section:
        lines += ["", "## CI", ""]
        for path, ci_workflow in list(ci_section.items())[:6]:
            lines.append(f"- `{path}` — jobs: {', '.join(ci_workflow['jobs'][:8])}"
                         + (f" · runs: {ci_workflow['runs'][0][:60]}" if ci_workflow["runs"] else ""))
    re_env = map_doc["required_env"]
    if re_env:
        lines += ["", "## Environment that must be set (from .envrc)", "",
                  ", ".join(f"`{element}`" for element in re_env[:40])]
    auth = map_doc["auth"]
    if auth:
        lines += ["", "## How a test authenticates", ""]
        for rel, hits in list(auth.items())[:8]:
            lines.append(f"- `{os.path.basename(rel)}`: " + " | ".join(heading_text[:90] for heading_text in hits[:2]))
    concurrency = map_doc["concurrency"]
    if any(concurrency.values()):
        lines += ["", "## What cannot run beside something else", ""]
        if concurrency.get("serial_tags"):
            lines.append("- tags demanding isolation: " + ", ".join("@"+token_text for token_text in concurrency["serial_tags"]))
        if concurrency.get("shared_state"):
            lines.append("- module-level shared state: " + ", ".join(concurrency["shared_state"][:12]))
        for note_text in (concurrency.get("notes") or [])[:5]:
            lines.append(f"- {note_text}")
    failure_signatures = map_doc["failure_signatures"]
    if failure_signatures:
        lines += ["", "## Failure messages this suite can produce", ""]
        for msg, sources in list(failure_signatures.items())[:15]:
            lines.append(f"- \"{msg[:100]}\" — {', '.join(sources[:2])}")
    safe_data = map_doc["safe_data"]
    if safe_data:
        lines += ["", "## Test data the suite already uses", ""]
        for rel, ids in list(safe_data.items())[:8]:
            lines.append(f"- `{os.path.basename(rel)}`: " + ", ".join(ids[:15]))
    slow_steps = map_doc["slow_steps"]
    if slow_steps:
        lines += ["", "## Slow steps (from past runs)", ""]
        for phrase, slow_step in list(slow_steps.items())[:12]:
            lines.append(f"- {phrase[:70]} — up to {slow_step['avg_s']}s (`{slow_step['module']}`)")
    tmn = map_doc["tag_meaning"]
    if tmn:
        lines += ["", "## What the tags mean, where it is written down", ""]
        for tag, sense in list(tmn.items())[:15]:
            lines.append(f"- `@{tag}` — {sense[:110]}")
    fragile_locators = map_doc["fragile_locators"]
    if fragile_locators:
        lines += ["", "## Locators marked fragile, legacy or fallback", ""]
        for rel, item_list in list(fragile_locators.items())[:8]:
            lines.append(f"- `{os.path.basename(rel)}`: " + "; ".join(element[:80] for element in item_list[:4]))
    testid_owners = map_doc["testid_owners"]
    if testid_owners:
        lines += ["", f"## Which component owns which test id ({len(testid_owners)})", ""]
        for tid, owner in list(testid_owners.items())[:25]:
            lines.append(f"- `{tid}` — {owner}")
    rules_corpus = map_doc["rules_corpus"]
    if rules_corpus:
        lines += ["", f"## The rules this work is held to ({len(rules_corpus)})", "",
                  ", ".join(rules_corpus[:60]) + (" …" if len(rules_corpus) > ROUTES_SHOWN else "")]
    us2 = map_doc["ui_strings"]
    if us2:
        lines += ["", "## Interface strings assertions can match", "",
                  ", ".join(f"\"{element}\"" for element in us2[:40])]
    inf = map_doc["infrastructure"]
    if inf:
        lines += ["", "## Infrastructure the suite talks to", ""]
        for rel, infrastructure_entry in list(inf.items())[:8]:
            lines.append(f"- `{rel}` — services: {', '.join(infrastructure_entry['services'][:8])}"
                         + (f" · ports: {', '.join(infrastructure_entry['ports'][:8])}" if infrastructure_entry["ports"] else "")
                         + (f" · health: {infrastructure_entry['health'][0][:60]}" if infrastructure_entry["health"] else ""))
    schemas = map_doc["schemas"]
    if not isinstance(schemas, dict):
        schemas = {}
    if schemas:
        lines += ["", "## Tables and the columns tests read", ""]
        for tbl, cols in list(schemas.items())[:12]:
            lines.append(f"- `{tbl}`: " + ", ".join(cols[:12]))
    owners_section = map_doc["owners"]
    if owners_section:
        lines += ["", "## Code owners", ""]
        for path, who in list(owners_section.items())[:12]:
            lines.append(f"- `{path}` — {', '.join(who)}")
    env_differences = map_doc["env_differences"]
    if env_differences:
        lines += ["", "## Where the environments differ", ""]
        for rel, hits in list(env_differences.items())[:10]:
            lines.append(f"- `{os.path.basename(rel)}`: " + " | ".join(head_entry[:80] for head_entry in hits[:2]))
    pr2 = map_doc["past_runs"]
    if pr2:
        lines += ["", "## What earlier runs of this pipeline concluded", ""]
        for past_run in pr2[:10]:
            lines.append(f"- run {past_run['run']} {past_run['ticket']}: {past_run['verdict']} — {past_run['summary'][:100]}")
    visual_baselines = map_doc["visual_baselines"]
    if visual_baselines:
        lines += ["", "## Visual baselines", "", ", ".join(f"`{element}`" for element in visual_baselines[:15])]
    fst = map_doc["feature_style"]
    if fst.get("sample"):
        lines += ["", "## How a feature file is written here", "",
                  f"Sample: `{fst['sample']}`"
                  + (", uses Scenario Outline" if fst.get("uses_outlines") else ""),
                  "", "```gherkin", fst.get("first_scenario", "")[:900], "```"]
    pytest_tests = map_doc["pytest_tests"]
    if pytest_tests:
        lines += ["", f"## pytest cases ({sum(len(entry_value) for entry_value in pytest_tests.values())})", ""]
        for rel, cases in list(pytest_tests.items())[:15]:
            lines.append(f"- `{rel}`: " + ", ".join(cases[:8]))
    fixtures_section = map_doc["fixtures"]
    if fixtures_section:
        lines += ["", "## Fixtures", ""]
        for rel, fs2 in list(fixtures_section.items())[:12]:
            lines.append(f"- `{rel}`: " + ", ".join(fs2[:12]))
    markers = map_doc["markers"]
    if markers:
        lines += ["", "## Markers in use", "", ", ".join(markers[:25])]
    js_tests = map_doc["js_tests"]
    if js_tests:
        lines += ["", f"## JavaScript/TypeScript tests ({len(js_tests)} files)", ""]
        for rel, names in list(js_tests.items())[:12]:
            lines.append(f"- `{rel}`: " + "; ".join(number[:60] for number in names[:5]))
    test_config = map_doc["test_config"]
    if test_config:
        lines += ["", "## Test configuration", ""]
        for symbol_name, hits in test_config.items():
            lines.append(f"- `{symbol_name}`: " + " · ".join(heading[:80] for heading in hits[:4]))
    os2 = map_doc["other_suites"]
    if os2:
        lines += ["", "## Other test suites in this repository", ""]
        for kind, suite_files in os2.items():
            file_count = len(suite_files)
            sample = list(suite_files.items())[:3]
            desc = "; ".join(
                f"`{os.path.basename(file_path)}`: " + (
                    ", ".join(suite_file[:3]) if isinstance(suite_file, list)
                    else ", ".join((suite_file.get("tests") or suite_file.get("keywords") or [])[:3]))
                for file_path, suite_file in sample)
            lines.append(f"- **{kind}** — {file_count} files. {desc}")
    contracts = map_doc["contracts"]
    if any(contracts.values()):
        lines += ["", "## Contracts, schemas and mocks", ""]
        for entry_key, entry_value in contracts.items():
            if entry_value:
                lines.append(f"- **{entry_key}**: " + ", ".join(f"`{element}`" for element in entry_value[:10])
                             + (f" … +{len(entry_value)-10}" if len(entry_value) > VALUES_SHOWN else ""))
    cdet = map_doc["contract_details"]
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
    ctg = map_doc["ci_tags"]
    if ctg:
        lines += ["", "## Tags each CI job runs", ""]
        for path, tg2 in list(ctg.items())[:8]:
            lines.append(f"- `{path}`: " + ", ".join(tg2))
    tags = map_doc["tags"]
    if tags:
        lines += ["", "## Tags in use", "",
                  ", ".join(f"@{token_text} ({number})" for token_text, number in list(tags.items())[:30])]
    env = map_doc["environment"]
    if env:
        lines += ["", "## Environment the suite reads (name — where it is set)", ""]
        for symbol_name, files in list(env.items())[:40]:
            lines.append(f"- `{symbol_name}` — " + ", ".join(f"`{file_path}`" for file_path in files[:3]))
    vocab: dict[str, list[str]] = {}
    phrases = sorted({token_text for texts in map_doc["steps"].values() for token_text in texts})
    if phrases:
        vocab["step phrases"] = phrases
    for kind, suite_files in map_doc["other_suites"].items():
        suite_glue: list[str] = []
        suite_cases: list[str] = []
        for suite_file in suite_files.values():
            if isinstance(suite_file, dict):
                suite_glue += suite_file.get("step_glue") or suite_file.get("keywords") or []
                suite_cases += suite_file.get("tests") or []
            else:
                suite_cases += suite_file
        if suite_glue:
            vocab[f"{kind} glue"] = sorted(set(suite_glue))
        elif suite_cases:
            vocab[f"{kind} cases"] = sorted(set(suite_cases))
    fixtures = sorted({file_path for fixture_files in map_doc["fixtures"].values() for file_path in fixture_files})
    if fixtures:
        vocab["pytest fixtures"] = fixtures
    api_methods = sorted({element for entry_value in map_doc["public_api"].values() for element in entry_value})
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
    for path, texts in sorted(map_doc["steps"].items(), key=descending_value_length)[:40]:
        symbols_entry = map_doc["symbols"].get(path)
        extra = ""
        if symbols_entry and symbols_entry["constants"]:
            extra += " · consts: " + ", ".join(symbols_entry["constants"][:6])
        lines.append(f"- `{path}` — {len(texts)} steps{extra}")
    feats = sorted(map_doc["features"].items(), key=_scenario_count)[:12]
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
            loaded_map = load_json(handle)
        counts = loaded_map.get("counts") if isinstance(loaded_map, dict) else None
        suite = isinstance(counts, dict) and bool(counts.get("step_modules") or counts.get("features"))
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


def ctags(map_doc: MapDocument, out_dir: str = "") -> str:
    base = out_dir or map_doc["repo"]
    map_rows = set()
    for symbol_name, sites in map_doc["spans"].items():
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
    lines = list(CTAGS_HEADER) + sorted(map_rows, key=_utf8_bytes)
    return "\n".join(lines) + "\n"


COST_SCHEMA = "where-are-we-cost/1"
EXPORT_SCHEMA = "where-are-we-export/1"

BYTES_PER_TOKEN = 4


def section_costs(content: str) -> tuple[int, list[SectionCost]]:
    header = 0
    sections: list[SectionCost] = []
    current: SectionCost | None = None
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


def _file_costs(path: str) -> FileCost:
    with open(path, encoding="utf-8", newline="") as handle:
        content = handle.read()
    header, sections = section_costs(content)
    for map_row in sections:
        map_row["file"] = os.path.basename(path)
    return {"file": path, "bytes": len(content.encode("utf-8")),
            "header_bytes": header, "sections": sections}


def map_costs(map_path: str) -> tuple[list[FileCost], list[SectionCost]]:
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


def _token_counter() -> TokenCounter | None:
    try:
        return _sem.token_counter()
    except (ImportError, OSError, RuntimeError, ValueError):
        return None


def _utf8_bytes(map_row: str) -> bytes:
    return map_row.encode("utf-8")


def _largest_first(section_cost: SectionCost) -> tuple[int, str]:
    return -section_cost["bytes"], section_cost["section"]


def _step_module_count(pair: tuple[str, FeatureLink]) -> int:
    return -len(pair[1]["step_modules"])


def _scenario_count(pair: tuple[str, FeatureEntry]) -> int:
    return -len(pair[1]["scenarios"])


def _measured_json(measured_file: MeasuredFile) -> JsonObject:
    return {"file": measured_file["file"], "bytes": measured_file["bytes"],
            "header_bytes": measured_file["header_bytes"], "section_bytes": measured_file["section_bytes"],
            "sections": measured_file["sections"], "counted": measured_file["counted"]}


def _section_json(section_cost: SectionCost) -> JsonObject:
    section_json: JsonObject = {"section": section_cost["section"], "rows": section_cost["rows"],
                                "bytes": section_cost["bytes"]}
    if "file" in section_cost:
        section_json["file"] = section_cost["file"]
    if "tokens" in section_cost:
        section_json["tokens"] = section_cost["tokens"]
    return section_json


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
                   key=_largest_first)
    hidden = len(sections) - len(shown)
    total: JsonObject = {"sections": len(sections), "rows": sum(outcome["rows"] for outcome in sections),
             "bytes": total_bytes, "tokens": total_tokens}
    kept = {id(completed) for completed in sections}
    measured = [MeasuredFile(file=error["file"], bytes=error["bytes"],
                             header_bytes=error["header_bytes"],
                             section_bytes=sum(outcome["bytes"] for outcome in error["sections"]),
                             sections=len(error["sections"]),
                             counted=sum(1 for outcome in error["sections"] if id(outcome) in kept))
                for error in files]
    if as_json:
        payload: JsonObject = {
            "schema": COST_SCHEMA,
            "map": map_path,
            "measured": [_measured_json(measured_file) for measured_file in measured],
            "tokens": {"label": label,
                       "bytes_per_token": BYTES_PER_TOKEN if counter is None else None},
            "threshold": threshold,
            "header_bytes": sum(error["header_bytes"] for error in files),
            "hidden": hidden,
            "sections": [_section_json(reply) for reply in shown],
            "total": total,
        }
        return json.dumps(payload, indent=2) + "\n"

    how = (f"tokens are an estimate: bytes / {BYTES_PER_TOKEN}, since no "
           "installed extra carries a tokenizer."
           if counter is None else f"tokens are exact, counted by {label}.")
    widths = [max([len("bytes")] + [len(str(outcome["bytes"])) for outcome in shown]),
              max([len("tokens")] + [len(str(outcome["tokens"])) for outcome in shown]),
              max([len("rows")] + [len(str(outcome["rows"])) for outcome in shown])]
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
            exported_map = load_json(handle)
    except (OSError, ValueError):
        exported_map = None
    indexed: CountByName = {}
    exported_indexed = exported_map.get("indexed") if isinstance(exported_map, dict) else None
    if isinstance(exported_indexed, dict):
        indexed = {role: count for role, count in exported_indexed.items() if isinstance(count, int)}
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
