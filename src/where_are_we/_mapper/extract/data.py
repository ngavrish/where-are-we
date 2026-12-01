"""The data layer and what crosses the wire: constraints and indexes, the
datastores and brokers in use, transaction boundaries, the status codes a route
answers with, and the services this code calls out to.
"""

import os
import re

from where_are_we._mapper.walk import _lines_matching, _slurp


def datastores(ctx) -> dict:
    """Datastores and brokers beyond SQL and Kafka."""
    code_files = ctx.code_files
    repo = ctx.repo
    stores = {}
    for rel in code_files:
        body_text = _slurp(os.path.join(repo, rel))
        if not body_text:
            continue
        for keyword, pat in (("mongodb", r"(?:db|database)\.(\w{3,40})\.(?:find|insert|update|aggregate)"),
                        ("elasticsearch", r"(?:index|indices)\W{1,4}[\"\']([\w.-]{3,40})[\"\']"),
                        ("dynamodb", r"TableName\W{1,4}[\"\']([\w.-]{3,40})[\"\']"),
                        ("cassandra", r"(?:KEYSPACE|keyspace)\W{1,4}[\"\']?([\w.-]{3,40})"),
                        ("clickhouse", r"clickhouse[^\n]{0,40}?[\"\']([\w.-]{3,40})[\"\']"),
                        ("nats", r"(?:nats|subject)\.(?:publish|subscribe)\(\s*[\"\']([\w.>*-]{3,40})"),
                        ("pulsar", r"(?:persistent|non-persistent)://([\w./-]{3,60})"),
                        ("mqtt", r"(?:publish|subscribe)\(\s*[\"\']([\w/+#-]{3,40})")):
            hits = re.findall(pat, body_text)[:8]
            if hits:
                stores.setdefault(keyword, set()).update(hits)
    stores = {entry_key: sorted(entry_value)[:20] for entry_key, entry_value in stores.items()}
    return {"stores": stores}


def db_constraints(ctx) -> dict:
    """Indexes and constraints: a table is not its columns alone, and a test
    that asserts uniqueness wants to know where uniqueness is declared."""
    code_files = ctx.code_files
    repo = ctx.repo
    db_constraints: dict[str, list] = {}
    for rel in code_files:
        body_text = _slurp(os.path.join(repo, rel))
        if not body_text:
            continue
        matches = re.findall(
            r"(?:CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF NOT EXISTS\s+)?([\w.]+)"
            r"|CONSTRAINT\s+([\w.]+)|(?:PRIMARY|FOREIGN)\s+KEY\s*\(([^)]{1,60})\)"
            r"|UNIQUE\s*\(([^)]{1,60})\))", body_text, re.IGNORECASE)[:20]
        names = [next(element for element in token_text if element) for token_text in matches]
        if names:
            db_constraints[rel] = sorted(set(names))[:15]
    db_constraints = dict(list(db_constraints.items())[:20])
    return {"db_constraints": db_constraints}


def client_policies(ctx) -> dict:
    """Retries, timeouts, circuit breakers, rate limits: the behaviour a flaky
    test is usually arguing with."""
    code_files = ctx.code_files
    repo = ctx.repo
    client_policies: dict[str, list] = {}
    for rel in code_files:
        body_text = _slurp(os.path.join(repo, rel))
        if not body_text:
            continue
        hits = _lines_matching(body_text, ('backoff', 'breaker', 'circuitw', 'connect_timeout', 'max_retries', 'rate_limit', 'ratelimiter', 'read_timeout"\n            r"', 'retries', 'throttlw', 'timeout'), 5)
        if hits:
            client_policies[rel] = [heading.strip()[:110] for heading in hits]
    client_policies = dict(list(client_policies.items())[:25])
    return {"client_policies": client_policies}


def transactions(ctx) -> dict:
    """Transaction boundaries and idempotency, where the code marks them."""
    code_files = ctx.code_files
    repo = ctx.repo
    transactions: dict[str, list] = {}
    for rel in code_files:
        body_text = _slurp(os.path.join(repo, rel))
        if not body_text:
            continue
        hits = _lines_matching(body_text, ('@transactional', 'atomic', 'begin', 'commit', 'idempotencw', 'idempotency-key', 'rollback', 'transaction"\n                          r"'), 4)
        if hits:
            transactions[rel] = [heading.strip()[:110] for heading in hits]
    transactions = dict(list(transactions.items())[:20])
    return {"transactions": transactions}


def status_codes(ctx) -> dict:
    """Which status codes a route can answer with."""
    code_files = ctx.code_files
    repo = ctx.repo
    status_codes: dict[str, list] = {}
    for rel in code_files:
        body_text = _slurp(os.path.join(repo, rel))
        if not body_text:
            continue
        codes = re.findall(r"(?:status_code\s*=\s*|status\(|WriteHeader\(|HttpStatus\.|"
                           r"res\.status\(|abort\()\s*(\d{3})", body_text)[:20]
        codes += re.findall(r"\b(?:return|raise)[^\n]{0,40}?\b(\d{3})\b[^\n]{0,20}(?:Error|Response)",
                            body_text)[:10]
        codes = [candidate for candidate in codes if candidate.startswith(("2", "3", "4", "5"))]
        if codes:
            status_codes[rel] = sorted(set(codes))[:12]
    status_codes = dict(sorted(status_codes.items(), key=lambda pair: -len(pair[1]))[:25])
    return {"status_codes": status_codes}


def outbound_calls(ctx) -> dict:
    """Calls out to other services: the URLs of things this codebase does not own."""
    code_files = ctx.code_files
    repo = ctx.repo
    outbound = {}
    for rel in code_files:
        body_text = _slurp(os.path.join(repo, rel))
        if not body_text:
            continue
        urls = re.findall(r"[\"\'`](https?://(?!localhost|127\.0\.0\.1)[\w.:%-]+)(?:/[\w./{}-]*)?[\"\'`]",
                          body_text)[:12]
        hosts = re.findall(r"(?:host|HOST|BASE_URL|_URL)\W{1,4}[\"\']([\w.-]+\.[a-z]{2,})", body_text)[:8]
        both = sorted(set(urls + hosts))
        if both:
            outbound[rel] = both[:10]
    outbound = dict(sorted(outbound.items(), key=lambda pair: -len(pair[1]))[:25])
    return {"outbound": outbound}
