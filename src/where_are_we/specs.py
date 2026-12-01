"""Map the specifications the way the code is mapped: once, to a file.

A codebase is not the only thing an agent gropes around in. The other is the
tracker — the ticket, its parents, the tickets it links to and the ones that
mention it — and it gropes there the same way, for the same reason: it has no
map, so it asks, and asks again.

Measured on one run of a real pipeline: sixteen tickets, fetched over and over.
One agent pulled fourteen neighbours to understand the task; the next agent
pulled the same fourteen again, because a session cannot see another session's
memory. Three of them were fetched three times inside a single session, since
finding an answer already in a conversation costs more than asking for it fresh.
Every one of those answers — full JSON, comments included — then sat in the
context for ever, and every later turn paid to re-read it.

So: walk the tracker once, write what was found to a file, and let sessions carry
the path.

This module knows nothing about any tracker. It is handed a command that turns a
ticket key into JSON and it walks from there, which is the same contract as the
rest of this project: the tool indexes, the caller supplies the source.

    where-are-we --specs APF-1934 --spec-cmd 'python3 fetch.py {key}'
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

# How far from the starting ticket to walk. Two hops reaches a parent's other
# children — the sibling work that explains why a ticket is worded as it is —
# and stops before the whole project arrives.
DEFAULT_DEPTH = int(os.getenv("WAWE_SPEC_DEPTH", "2"))

# How many tickets to fetch at most. A stop, not a target: a tracker is a graph
# and a graph will hand over a thousand tickets if asked, each one a document
# with comments. Whatever is left out is named in the map, because a map that
# quietly ends is worse than a small one — a small one that says so can be asked
# to grow.
DEFAULT_LIMIT = int(os.getenv("WAWE_SPEC_LIMIT", "60"))

# Keys look like PROJ-123 in every tracker worth the name; a bare number is not
# a key and matching one turns every "fixed 42 tests" into a fetch.
TICKET_KEY = re.compile(r"\b[A-Z][A-Z0-9_]{1,9}-\d+\b")

# What a GitHub owner or repo name is allowed to look like. `_github_owner_repo`
# reads both off the `origin` remote and hands them straight to a `shell=True`
# command; without this check, an origin crafted to fail the pattern below
# would instead smuggle shell syntax into that command.
GITHUB_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# GitHub spells a key "#12", never as a bare number: a bare number is as
# common in a body as a test count, but nothing else writes "#12" on purpose.
# The captured group is the part `gh issue view` actually wants; walk() reads
# it back out to build the fetch, and writes the whole match ("#12") onto the
# ticket so links_of and digest see the same shape as every other source.
GITHUB_KEY = re.compile(r"(?<![\w/])#(\d+)\b")

# The GraphQL body Linear's API takes on stdin, one ticket at a time. `{key}`
# is substituted the same way the command's own `{key}` would be, just kept
# out of the command line because a query this shaped does not belong there.
LINEAR_QUERY = (
    '{"query":"{ issue(id: \\"{key}\\") { identifier title description '
    'state { name } url parent { identifier } children { nodes { identifier } } '
    'relations { nodes { relatedIssue { identifier } } } '
    'comments { nodes { body } } } }"}'
)


def fetch(command: str, lookup_key: str, timeout: int = 60,
          stdin: str | None = None) -> dict[str, Any] | None:
    """One ticket, through whatever the caller uses to reach its tracker.

    `stdin` is fed to the command as-is (Linear's GraphQL body goes this way,
    since it does not belong on a command line). `key` is shell-quoted before
    it replaces `{key}`: `walk()` already refuses a root that does not match
    the source's key pattern, this is the second layer for a key that reaches
    here some other way.

    Runs in its own process group (`start_new_session=True`) so a timeout can
    kill the whole tree, not just the `sh` this starts: `command` is commonly
    a pipeline (`curl … | jq`), and `sh -c` forks for that rather than execing
    into it, so killing only the top process orphans the pipeline's children.
    """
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
        proc.communicate()  # reap, now that the group is dead
        return {"key": lookup_key, "error": f"the tracker did not answer in {timeout}s"}
    if proc.returncode != 0:
        return {"key": lookup_key, "error": (stderr or stdout).strip()[:300]}
    try:
        return json.loads(stdout)
    except ValueError:
        return {"key": lookup_key, "error": "the fetcher did not return JSON"}


def links_of(ticket: dict[str, Any], key_re: re.Pattern = TICKET_KEY) -> list[str]:
    """Every ticket key this one points at, however the tracker spells it.

    Read out of the whole document rather than out of the fields a particular
    tracker happens to use: a key mentioned in a comment is a link somebody made
    on purpose, and no schema records it. The whole match is the key, even when
    `key_re` also captures a group for its own use (GitHub's does, for the
    fetch); a group changes what `findall` returns, so this walks matches
    instead and keeps `group(0)`.
    """
    content = json.dumps(ticket, ensure_ascii=False)
    return sorted({map_doc.group(0) for map_doc in key_re.finditer(content)})


def command_for(source: str, repo: str) -> tuple[str, re.Pattern]:
    """A ready-made command for a tracker this tool already knows how to reach.

    `source` is "github" or "linear". `repo` is a local checkout; for github
    it supplies the `origin` remote that names the repository, since `gh`
    needs owner/name and this tool otherwise has no notion of "the repo".
    Returns the same `(command, key_re)` shape a caller would otherwise write
    by hand for `--spec-cmd`, so `walk` never has to know which source it is.
    """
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
    """The GraphQL body for one Linear issue, ready for `curl -d @-`."""
    return LINEAR_QUERY.replace("{key}", lookup_key)


def _github_owner_repo(repo: str) -> str:
    """The `owner/name` a `gh --repo` flag wants, read off `origin`.

    Handles both remote forms git actually hands out: `git@github.com:o/n.git`
    and `https://github.com/o/n`.
    """
    collected = subprocess.run(["git", "-C", repo, "remote", "get-url", "origin"],
                         capture_output=True, text=True, timeout=10, check=False)
    url = collected.stdout.strip()
    match = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", url)
    if not match or not GITHUB_NAME.match(match.group(1)) or not GITHUB_NAME.match(match.group(2)):
        raise ValueError("origin is not a github remote: "
                          f"{url or collected.stderr.strip() or '(no origin set)'}")
    return f"{match.group(1)}/{match.group(2)}"


def walk(command: str, roots: list[str], depth: int = DEFAULT_DEPTH,
         limit: int = DEFAULT_LIMIT, say=None, *, key_re: re.Pattern = TICKET_KEY,
         stdin: str | Callable[[str], str] | None = None) -> dict[str, Any]:
    """Everything within `depth` hops of the roots, fetched once each.

    The limit is a stop, not a target: a tracker is a graph and a graph is
    happy to hand over a thousand tickets. Whatever it stops at is said out
    loud — a map that quietly ends is worse than a small one.

    `key_re` is the pattern a key matches. Most trackers fetch by the same
    string a key is written as, but not every one does: GitHub's key is
    written "#12" and fetched as "12", so a source like that captures the part
    to fetch with in group 1, and this reads it back out and writes the whole
    key onto the ticket afterwards, so links_of and digest never have to know.

    `stdin` feeds the fetcher's standard input, for a tracker whose query does
    not belong on a command line (Linear's GraphQL body). It is a string sent
    to every fetch as-is, or a callable of the key that builds one per ticket.

    A root that does not match `key_re` is dropped before it ever reaches
    `fetch` and named in the result's `invalid_roots`, rather than sent
    through: roots come from `--specs` / `$SPEC_ROOTS`, which a CI job fills
    from a branch name or a PR title, not from the operator's own typing.
    Keys discovered while walking are safe without this check -- they are
    read out of `key_re` itself, so they cannot contain a character the
    pattern does not allow.
    """
    visited: dict[str, Any] = {}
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


def digest(spec: dict[str, Any]) -> str:
    """The map as something to read and to grep.

    Text as well as JSON for the same reason the code map is: a reader wants the
    shape, and grep wants lines.
    """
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
        fields = ticket.get("fields") if isinstance(ticket.get("fields"), dict) else ticket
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
