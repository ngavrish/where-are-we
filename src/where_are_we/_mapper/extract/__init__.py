from where_are_we._mapper.extract import code, data, infra, tests
from where_are_we._mapper.extract.context import Ctx, Read

__all__ = ["EXTRACTORS", "Ctx", "Read", "code", "data", "infra", "tests"]

EXTRACTORS = (
    ("data_flow", code.data_flow),
    ("coverage_by_file", tests.coverage_by_file),
    ("deprecations", code.deprecations),
    ("build_systems", infra.build_systems),
    ("stores", data.datastores),
    ("obs_config", infra.observability_config),
    ("perf_suites", tests.performance_and_factories),
    ("db_constraints", data.db_constraints),
    ("generated", code.generated),
    ("types_declared", code.types_declared),
    ("client_policies", data.client_policies),
    ("transactions", data.transactions),
    ("logging_config", infra.logging_config),
    ("license_headers", code.license_headers),
    ("status_codes", data.status_codes),
    ("outbound", data.outbound_calls),
    ("time_assumptions", infra.time_assumptions),
    ("complexity", code.complexity),
    ("clones", code.clones),
    ("sdks", infra.sdks),
)
