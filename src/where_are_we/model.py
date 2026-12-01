import json
import re
import sqlite3
import subprocess
from collections.abc import Callable, Sequence, Sized
from typing import NotRequired, TextIO, TypedDict

SURVIVABLE_FAILURES = (ArithmeticError, AssertionError, AttributeError, EOFError, ImportError, LookupError,
                       OSError, RuntimeError, subprocess.SubprocessError, TypeError, ValueError)

type JsonValue = str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None
type JsonObject = dict[str, JsonValue]
type SqlValue = str | int | float | bytes | None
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


class PublicApi(TypedDict):
    api: list[str]
    defs: list[tuple[str, str]]
    spans: list[tuple[str, int, int | None, str]]


class SymbolsEntry(TypedDict):
    constants: list[str]
    functions: list[str]


class SuiteFileDetails(TypedDict, total=False):
    tests: list[str]
    keywords: list[str]
    step_glue: list[str]


type SuiteFile = list[str] | SuiteFileDetails
type SuitesByRunner = dict[str, dict[str, SuiteFile]]


class HookInfo(TypedDict):
    doc: str
    calls: list[str]


class ScenarioRuns(TypedDict):
    runs: int
    avg_s: int
    failed: int


class ScenarioTally(TypedDict):
    runs: int
    total_s: float
    failed: int


class PytestAst(TypedDict):
    cases: list[str]
    fixs: list[str]
    markers: list[str]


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
    angular: NotRequired[list[str]]
    storybook: NotRequired[list[str]]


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


class MapDocument(TypedDict, total=False):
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
    behave_config: TextByName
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
    other_suites: SuitesByRunner
    contracts: LinesByFile
    contract_details: ContractDetails
    languages: CountByName
    entry: dict[str, list[str] | list[StringPair]]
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
    license_headers: CountByName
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
    lines: NotRequired[LinesByFile]


class SourceDocument(TypedDict, total=False):
    files: list[str]
    lines: LinesByFile
    repo: str
    content_root: str
    spans: SpansByName


class ImportRef(TypedDict):
    module: str
    level: int


class AliasRef(TypedDict):
    qualified: str
    level: int
    module: str


class ClassFacts(TypedDict):
    bases: list[list[str]]
    methods: list[str]


class PythonFileFacts(TypedDict):
    defs: list[str]
    calls: LinesByFile
    names: LinesByFile
    imports: dict[str, ImportRef]
    mods: dict[str, dict[str, list[AliasRef]]]
    refrom: dict[str, list[ImportRef]]
    aliases: dict[str, AliasRef]
    recv: dict[str, LinesByFile]
    made: dict[str, LinesByFile]
    classes: dict[str, ClassFacts]
    owner: TextByName
    at: dict[str, CountByName]


class Extracted(TypedDict, total=False):
    data_flow: dict[str, DataFlowEntry]
    coverage_by_file: TextByName
    deprecations: LinesByFile
    api_versions: set[str]
    build_systems: LinesByFile
    stores: LinesByFile
    obs_config: LinesByFile
    perf_suites: LinesByFile
    factories: LinesByFile
    db_constraints: LinesByFile
    generated: TextByName
    types_declared: LinesByFile
    client_policies: LinesByFile
    transactions: LinesByFile
    logging_config: LinesByFile
    license_headers: CountByName
    status_codes: LinesByFile
    outbound: LinesByFile
    time_assumptions: LinesByFile
    complexity: list[str]
    clones: LinesByFile
    sdks: LinesByFile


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


class Chunk(TypedDict):
    source: str
    path: str
    title: str
    text: str


class ScoredChunk(Chunk):
    score: float


class SpecMap(TypedDict):
    roots: list[str]
    depth: int
    tickets: dict[str, JsonValue]
    links: dict[str, list[str]]
    not_fetched: list[str]
    invalid_roots: list[str]


class QueryDocument(TypedDict, total=False):
    files: list[str]
    lines: LinesByFile
    repo: str
    content_root: str
    spans: SpansByName
    definitions: TextByName
    indexed: CountByName
    call_graph: LinesByFile
    call_graph_files: LinesByFile
    xrefs: list[XrefRow]


class EvalLoss(TypedDict):
    budget: int
    words: str
    recall: float
    missing: int
    reference_rows: int
    rows_that_fit: int
    rows_over_budget: int


class EvalBudget(TypedDict):
    budget: int
    questions: int
    first_answer_recall: float
    pooled_recall: float
    top5_recall: float
    recall_with_handles: float | None
    rows_over_budget: int
    rows_over_budget_by_question: CountByName
    mean_bytes: float
    max_more_calls: int | None
    chains_cut_short: int | None


class EvalReport(TypedDict):
    map: str
    tool: str
    seed: int
    pool: int
    pool_by_kind: CountByName
    questions: int
    questions_by_kind: CountByName
    skipped_no_rows: int
    handles: bool
    budgets: list[EvalBudget]
    losses: list[EvalLoss]


class GraphRow(TypedDict):
    language: str
    sites: int
    resolved: int
    ambiguous: int
    edges: int
    marked: int
    resolution_rate: float
    ambiguous_share: float


class GraphComparison(TypedDict):
    language: str
    regex: GraphRow
    tree_sitter: GraphRow
    delta_sites: int
    delta_resolved: int
    delta_resolution_rate: float


class GraphTreeSitter(TypedDict, total=False):
    skipped: str
    languages: list[GraphComparison]


class GraphReport(TypedDict):
    map: str
    repo: str
    has_call_graph_stats: bool
    languages: list[GraphRow]
    tree_sitter: GraphTreeSitter


class AgentQuestion(TypedDict):
    kind: str
    key: str
    question: str
    expected: list[str]


class AgentOutcome(TypedDict):
    answer: str
    correct: bool
    tokens_in: int
    tokens_out: int
    tool_calls: int


class AgentRow(TypedDict):
    answer: str
    correct: bool
    tokens_in: int
    tokens_out: int
    tool_calls: int
    arm: str
    kind: str
    key: str
    question: str
    expected: list[str]


class ArmSummary(TypedDict):
    arm: str
    questions: int
    correct: int
    accuracy: float
    tokens_in: int
    tokens_out: int
    tool_calls: int


class SectionCost(TypedDict):
    section: str
    rows: int
    bytes: int
    text: str
    file: NotRequired[str]
    tokens: NotRequired[int]


class FileCost(TypedDict):
    file: str
    bytes: int
    header_bytes: int
    sections: list[SectionCost]


class MeasuredFile(TypedDict):
    file: str
    bytes: int
    header_bytes: int
    section_bytes: int
    sections: int
    counted: int


type TokenCounter = tuple[str, Callable[[str], int]]


def group_text(match: re.Match[str], group_index: int) -> str:
    group_start = match.start(group_index)
    if group_start < 0:
        return ""
    return match.string[group_start:match.end(group_index)]


def match_groups(match: re.Match[str]) -> tuple[str, ...]:
    return tuple(group_text(match, group_index) for group_index in range(1, match.re.groups + 1))


def findall_texts(pattern: str | re.Pattern[str], searched: str, flags: int = 0) -> list[str]:
    compiled = re.compile(pattern, flags)
    group_index = 1 if compiled.groups else 0
    return [group_text(match, group_index) for match in compiled.finditer(searched)]


def findall_groups(pattern: str | re.Pattern[str], searched: str, flags: int = 0) -> list[tuple[str, ...]]:
    compiled = re.compile(pattern, flags)
    return [tuple(group_text(match, group_index) for group_index in range(1, compiled.groups + 1))
            for match in compiled.finditer(searched)]


def parse_json(json_text: str) -> JsonValue:
    parsed: JsonValue = json.loads(json_text)
    return parsed


def load_json(handle: TextIO) -> JsonValue:
    loaded: JsonValue = json.load(handle)
    return loaded


def descending_value_length(pair: tuple[str, Sized]) -> int:
    return -len(pair[1])


def query_rows(connection: sqlite3.Connection, statement: str, parameters: tuple[str, ...]) -> list[tuple[SqlValue, ...]]:
    fetched: list[tuple[SqlValue, ...]] = connection.execute(statement, parameters).fetchall()
    return fetched
