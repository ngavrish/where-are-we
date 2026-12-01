from collections.abc import Sequence
from typing import NotRequired, TypedDict

type JsonValue = str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None
type JsonObject = dict[str, JsonValue]
type ToolArguments = dict[str, str | int | list[str] | None]

type StringPair = Sequence[str]
type LinesByFile = dict[str, list[str]]
type CountByName = dict[str, int]
type TextByName = dict[str, str]
type PairsByFile = dict[str, list[StringPair]]
type CasesByRunner = dict[str, LinesByFile]


class Span(TypedDict):
    file: str
    start: int
    end: int | None
    kind: str


type SpansByName = dict[str, list[Span]]


class RankRow(TypedDict):
    name: str
    file: str
    line: int
    score: float


class XrefRow(TypedDict):
    subject: str
    edge: str
    object: str
    file: str | None
    candidates: list[str]
    line: int
    resolution: str


class ScenarioEntry(TypedDict):
    line: int
    name: str


class FeatureEntry(TypedDict):
    scenarios: list[ScenarioEntry]
    tags: list[str]


class FeatureLink(TypedDict):
    step_modules: list[str]
    page_objects: list[str]


class SymbolsEntry(TypedDict):
    constants: list[str]
    functions: list[str]


class HookInfo(TypedDict):
    doc: str
    calls: list[str]


class ScenarioRuns(TypedDict):
    runs: int
    avg_s: int
    failed: int


class SlowStep(TypedDict):
    avg_s: int
    seen: int
    module: str


class NearDuplicate(TypedDict):
    a: str
    a_in: str
    b: str
    b_in: str
    similarity: float


class DirReadme(TypedDict):
    path: str
    summary: str
    headings: list[str]


class DocEntry(TypedDict):
    headings: list[str]
    bytes: int


class CoverageDoc(TypedDict):
    tickets: list[str]
    headings: list[str]


class EnvSetup(TypedDict):
    flags: list[str]
    urls: list[str]
    ports: list[str]


class InfrastructureEntry(TypedDict):
    services: list[str]
    ports: list[str]
    health: list[str]


class CiWorkflow(TypedDict):
    jobs: list[str]
    runs: list[str]


class TicketLink(TypedDict):
    subject: str
    files: list[str]


class PastRun(TypedDict):
    run: JsonValue
    ticket: JsonValue
    verdict: JsonValue
    summary: str


class FeatureStyle(TypedDict, total=False):
    sample: str
    first_scenario: str
    uses_outlines: bool
    example_headers: list[str]


class K8sManifest(TypedDict):
    kinds: list[str]
    names: list[str]


class K8sRuntime(TypedDict):
    probes: list[str]
    resources: list[str]
    replicas: list[str]
    images: list[str]


class TopicSchema(TypedDict):
    topics: list[str]
    schemas: list[str]


class DataFlowEntry(TypedDict):
    paths: list[str]
    tables: list[str]


class Product(TypedDict):
    routes: list[str]
    storage_keys: list[str]
    api_paths: list[str]


class Backend(TypedDict):
    endpoints: list[str]
    tables: list[str]
    seed_scripts: list[str]


class Testids(TypedDict):
    suite: list[str]
    product: list[str]


class Concurrency(TypedDict):
    shared_state: list[str]
    serial_tags: list[str]
    notes: list[str]


class Observability(TypedDict):
    metrics: list[str]
    spans: list[str]
    log_fields: list[str]


class Frontend(TypedDict):
    components: list[str]
    stores: list[str]
    hooks: list[str]


class ContractDetails(TypedDict):
    endpoints: list[str]
    graphql: list[str]
    migration_tables: list[str]
    i18n_keys: list[str]
    flags: list[str]


class DataStack(TypedDict):
    dbt_models: list[str]
    airflow_dags: LinesByFile
    spark_jobs: list[str]
    notebooks: list[str]


class EnvParity(TypedDict):
    in_ci_only: list[str]
    in_example_only: list[str]


class TestRatio(TypedDict):
    code_files: int
    test_files: int
    share: str


class CallStats(TypedDict):
    sites: int
    resolved: int
    ambiguous: int
    edges: int
    marked: int


class Counts(TypedDict):
    step_modules: int
    steps: int
    features: int
    scenarios: int


class MapDocument(TypedDict):
    schema: str
    repo: str
    content_root: str
    stated: JsonObject
    layers: TextByName
    public_api: LinesByFile
    definitions: TextByName
    spans: SpansByName
    rank: list[RankRow]
    indexed: CountByName
    files: list[str]
    feature_links: dict[str, FeatureLink]
    data_files: list[str]
    testids: Testids
    helpers: LinesByFile
    reporting: LinesByFile
    hooks: list[str] | dict[str, HookInfo]
    quarantine: LinesByFile
    product: Product
    locators: LinesByFile
    timings: LinesByFile
    behave_config: LinesByFile
    coverage_docs: dict[str, CoverageDoc]
    env_setup: dict[str, EnvSetup]
    backend: Backend
    api_tests: list[str]
    conventions: TextByName
    scenario_history: dict[str, ScenarioRuns]
    dir_readmes: dict[str, DirReadme]
    duplicates: PairsByFile
    near_duplicates: list[NearDuplicate]
    call_graph: LinesByFile
    artefacts: LinesByFile
    unused_steps: LinesByFile
    unused_api: LinesByFile
    debts: LinesByFile
    git_history: LinesByFile
    git_commits: CountByName
    ticket_links: dict[str, TicketLink]
    dependencies: PairsByFile
    ci: dict[str, CiWorkflow]
    required_env: list[str]
    auth: LinesByFile
    concurrency: Concurrency
    failure_signatures: LinesByFile
    safe_data: LinesByFile
    slow_steps: dict[str, SlowStep]
    tag_meaning: TextByName
    fragile_locators: LinesByFile
    testid_owners: TextByName
    rules_corpus: list[str]
    ui_strings: list[str]
    infrastructure: dict[str, InfrastructureEntry]
    schemas: list[str] | LinesByFile
    owners: LinesByFile
    env_differences: LinesByFile
    past_runs: list[PastRun]
    visual_baselines: list[str]
    feature_style: FeatureStyle
    pytest_tests: LinesByFile
    fixtures: LinesByFile
    markers: list[str]
    js_tests: LinesByFile
    test_config: LinesByFile
    other_suites: CasesByRunner
    contracts: LinesByFile
    contract_details: ContractDetails
    languages: CountByName
    entry: dict[str, list[JsonValue]]
    exports: LinesByFile
    routes_served: list[str]
    models: LinesByFile
    import_graph: LinesByFile
    workspaces: list[JsonValue]
    messaging: LinesByFile
    grpc: LinesByFile
    schedules: LinesByFile
    kubernetes: dict[str, K8sManifest]
    iac: PairsByFile
    cache_keys: list[str]
    permissions: LinesByFile
    observability: Observability
    error_types: TextByName
    cli_commands: LinesByFile
    frontend: Frontend
    adrs: list[str]
    coverage_reports: LinesByFile
    hotspots: list[str]
    dependency_licenses: LinesByFile
    call_graph_files: LinesByFile
    call_graph_stats: dict[str, CallStats]
    xrefs: list[XrefRow]
    data_flow: dict[str, DataFlowEntry]
    blame_owners: LinesByFile
    coverage_by_file: TextByName
    deprecations: LinesByFile
    api_versions: list[str]
    doc_drift: list[str]
    more_suites: CasesByRunner
    data_stack: DataStack
    build_systems: LinesByFile
    stores: LinesByFile
    obs_config: LinesByFile
    perf_suites: LinesByFile
    factories: LinesByFile
    db_constraints: LinesByFile
    generated: TextByName
    types_declared: LinesByFile
    env_by_service: LinesByFile
    client_policies: LinesByFile
    transactions: LinesByFile
    logging_config: LinesByFile
    templates: LinesByFile
    license_headers: TextByName
    locked: LinesByFile
    status_codes: LinesByFile
    outbound: LinesByFile
    k8s_runtime: dict[str, K8sRuntime]
    assets: CountByName
    topic_schemas: dict[str, TopicSchema]
    flag_uses: LinesByFile
    time_assumptions: LinesByFile
    complexity: list[str]
    clones: LinesByFile
    loc: CountByName
    comment_lines: CountByName
    dead_files: list[str]
    cycles: list[str]
    sdks: LinesByFile
    quality_tools: LinesByFile
    releases: list[str]
    changelog_entries: list[StringPair]
    docs_site: LinesByFile
    env_parity: EnvParity
    test_ratio: TestRatio
    binaries_routes: LinesByFile
    ci_tags: LinesByFile
    entry_points: LinesByFile
    docs: dict[str, DocEntry]
    module_docs: TextByName
    tags: CountByName
    environment: LinesByFile
    symbols: dict[str, SymbolsEntry]
    steps: LinesByFile
    features: dict[str, FeatureEntry]
    page_objects: list[str]
    drivers: list[str]
    behave_environment_files: list[str]
    scripts: list[str]
    counts: Counts
    fingerprint: NotRequired[str]
    also: NotRequired[dict[str, "MapDocument"]]


class IndexDocument(TypedDict, total=False):
    schema: str
    repo: str
    content_root: str
    fingerprint: str
    features: dict[str, FeatureEntry]
    steps: LinesByFile
    feature_links: dict[str, FeatureLink]
    testids: Testids
    helpers: LinesByFile


class ParseCacheEntry(TypedDict):
    sha: str
    value: JsonValue


class FileHashEntry(TypedDict):
    mtime: int
    size: int
    ctime: int
    sha: str


class ParseCacheDocument(TypedDict):
    schema: int | str
    version: str
    entries: dict[str, ParseCacheEntry]
    empty: TextByName
    hashes: dict[str, FileHashEntry]


class AskLogRow(TypedDict):
    ts: str
    tool: str
    words: str
    chars: int
    tokens: int
    room: int


class AskLogSummary(TypedDict):
    n: int
    median_tokens: int
    p95_tokens: int
    max_tokens: int
    by_tool: CountByName


class SessionSummary(TypedDict):
    session: str
    turns: int
    searches: int
    map_calls: int
    reads: int
    first_map_call_turn: int | None
    orientation_turns: int
