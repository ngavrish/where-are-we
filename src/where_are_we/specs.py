
from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from where_are_we.model import JsonValue, SpecMap

DEFAULT_DEPTH = int(os.getenv("WAWE_SPEC_DEPTH", "2"))

DEFAULT_LIMIT = int(os.getenv("WAWE_SPEC_LIMIT", "60"))

TICKET_KEY = re.compile(r"\b[A-Z][A-Z0-9_]{1,9}-\d+\b")

GITHUB_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

GITHUB_KEY = re.compile(r"(?<![\w/])#(\d+)\b")

LINEAR_QUERY = (
    '{"query":"{ issue(id: \\"{key}\\") { identifier title description '
    'state { name } url parent { identifier } children { nodes { identifier } } '
    'relations { nodes { relatedIssue { identifier } } } '
    'comments { nodes { body } } } }"}'
)


def fetch(command: str, lookup_key: str, timeout: int = 60,
          stdin: str | None = None) -> JsonValue:
    full_command = command.replace("{key}", shlex.quote(lookup_key))
    try:
        proc = subprocess.Popen(
            ["sh", "-c", full_command], start_new_session=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.PIPE, text=True)
    except OSError as exc:
        return {"key": lookup_key, "error": str(exc)}
    try:
        stdout, stderr = proc.communicate(input=stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        proc.communicate()
        return {"key": lookup_key, "error": f"the tracker did not answer in {timeout}s"}
    exit_status: int = proc.returncode
    if exit_status != 0:
        return {"key": lookup_key, "error": (stderr or stdout).strip()[:300]}
    try:
        fetched: JsonValue = json.loads(stdout)
    except ValueError:
        return {"key": lookup_key, "error": "the fetcher did not return JSON"}
    return fetched


def links_of(ticket: JsonValue, key_re: re.Pattern[str] = TICKET_KEY) -> list[str]:
    content = json.dumps(ticket, ensure_ascii=False)
    return sorted({map_doc.group(0) for map_doc in key_re.finditer(content)})


def command_for(source: str, repo: str) -> tuple[str, re.Pattern[str]]:
    if source == "github":
        owner_repo = _github_owner_repo(repo)
        cmd = (f"gh issue view {{key}} --repo {shlex.quote(owner_repo)} "
               "--json number,title,body,state,labels,url,comments")
        return cmd, GITHUB_KEY
    if source == "linear":
        cmd = ('[ -n "$LINEAR_API_KEY" ] || '
               '{ echo "LINEAR_API_KEY is not set" >&2; exit 1; }\n'
               'curl -sS -H "Authorization: $LINEAR_API_KEY" '
               '-H "Content-Type: application/json" '
               'https://api.linear.app/graphql -d @-')
        return cmd, TICKET_KEY
    raise ValueError(f"unknown spec source: {source!r} (want github or linear)")


def linear_query(lookup_key: str) -> str:
    return LINEAR_QUERY.replace("{key}", lookup_key)


def _github_owner_repo(repo: str) -> str:
    collected = subprocess.run(["git", "-C", repo, "remote", "get-url", "origin"],
                         capture_output=True, text=True, timeout=10, check=False)
    url = collected.stdout.strip()
    match = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", url)
    if not match or not GITHUB_NAME.match(match.group(1)) or not GITHUB_NAME.match(match.group(2)):
        raise ValueError("origin is not a github remote: "
                          f"{url or collected.stderr.strip() or '(no origin set)'}")
    return f"{match.group(1)}/{match.group(2)}"


def walk(command: str, roots: list[str], depth: int = DEFAULT_DEPTH,
         limit: int = DEFAULT_LIMIT, say: Callable[[str], None] | None = None, *,
         key_re: re.Pattern[str] = TICKET_KEY,
         stdin: str | Callable[[str], str] | None = None) -> SpecMap:
    visited: dict[str, JsonValue] = {}
    edges: dict[str, list[str]] = {}
    invalid_roots = [entry_key for entry_key in roots if not key_re.fullmatch(entry_key)]
    frontier = [(key_item, 0) for key_item in roots if key_re.fullmatch(key_item)]
    if invalid_roots and say:
        say(f"  ignoring root(s) that do not look like a ticket key: "
            f"{', '.join(invalid_roots)}")
    dropped: list[str] = []

    while frontier:
        lookup_key, hop = frontier.pop(0)
        if lookup_key in visited:
            continue
        if len(visited) >= limit:
            dropped.append(lookup_key)
            continue
        fetch_key = lookup_key
        if key_re.groups:
            match = key_re.match(lookup_key)
            if match:
                fetch_key = match.group(1)
        one_stdin = stdin(lookup_key) if callable(stdin) else stdin
        ticket = fetch(command, fetch_key, stdin=one_stdin)
        if ticket is None:
            continue
        if isinstance(ticket, dict) and key_re.groups:
            ticket["key"] = lookup_key
        visited[lookup_key] = ticket
        if say:
            say(f"  {lookup_key} ({len(visited)} so far)")
        matches = [entry_key for entry_key in links_of(ticket, key_re) if entry_key != lookup_key]
        edges[lookup_key] = matches
        if hop < depth:
            frontier += [(entry_key, hop + 1) for entry_key in matches if entry_key not in visited]

    return {"roots": roots, "depth": depth, "tickets": visited, "links": edges,
            "not_fetched": sorted(set(dropped)),
            "invalid_roots": sorted(set(invalid_roots))}


def digest(spec: SpecMap) -> str:
    tickets = spec["tickets"]
    lines = [
        "# Spec map",
        "",
        (f"{len(tickets)} ticket(s) from {', '.join(spec['roots'])}, "
        f"{spec['depth']} hop(s) out. Fetched once — read from here rather than "
        "asking the tracker again."),
        "",
    ]
    if spec.get("not_fetched"):
        lines += [(f"Not fetched (the walk stopped at its limit): "
                  f"{', '.join(spec['not_fetched'][:20])}"), ""]
    if spec.get("invalid_roots"):
        lines += [(f"Ignored (does not look like a ticket key): "
                  f"{', '.join(spec['invalid_roots'][:20])}"), ""]

    lines += ["## Tickets", ""]
    for lookup_key, ticket in tickets.items():
        if not isinstance(ticket, dict):
            continue
        if ticket.get("error"):
            lines.append(f"- `{lookup_key}` — could not be read: {ticket['error']}")
            continue
        nested_fields = ticket.get("fields")
        fields = nested_fields if isinstance(nested_fields, dict) else ticket
        summary = str(fields.get("summary") or ticket.get("summary") or "").strip()
        status = fields.get("status")
        if isinstance(status, dict):
            status = status.get("name")
        kind = fields.get("issuetype")
        if isinstance(kind, dict):
            kind = kind.get("name")
        bits = " · ".join(str(element) for element in (kind, status) if element)
        lines.append(f"- `{lookup_key}` — {summary}" + (f" ({bits})" if bits else ""))
    lines.append("")

    lines += ["## What links to what", ""]
    for lookup_key, matches in spec["links"].items():
        if matches:
            lines.append(f"- `{lookup_key}` → {', '.join(f'`{entry_key}`' for entry_key in matches)}")
    lines += ["", "## The text, ticket by ticket", "",
              ("Everything the tracker returned, so a requirement can cite the "
              "paragraph it came from instead of a memory of it."), ""]
    for lookup_key, ticket in tickets.items():
        lines.append(f"### {lookup_key}")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(ticket, ensure_ascii=False, indent=2)[:20000])
        lines.append("```")
        lines.append("")
    return "\n".join(lines) + "\n"
