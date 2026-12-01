"""Three small, fully deterministic repositories, mapped the same way
`mapper.main()` maps a real checkout: `build()` then `digest()` and `brief()`
written to `framework_map.json/.md/_brief.md` under an `--out` directory.

No dates, no random data, no absolute path baked into any file's content: two
calls with two different roots produce byte-identical maps once the root
itself is stripped out, which is what `test_map_is_deterministic` checks.

Three fixtures:
- `suite`: a behave suite (features, steps, a page object).
- `code`: a plain repository with no test framework at all.
- `poly`: two languages and a migration, to exercise more than Python.
"""

import json
import os
import sys

from where_are_we import mapper

FIXTURES = ("suite", "code", "poly")

# The three files `build_all()` writes per fixture, and the only three
# `check.py` pins byte for byte against `tests/golden/maps/`.
MAP_FILES = ("framework_map.md", "framework_map_brief.md", "framework_map.json")


def normalised_map(out_dir: str, filename: str, root: str) -> str:
    """One map file's text with everything run-specific taken out of it.

    Two things move between runs and mean nothing: the temporary root the
    fixture was built under (it lands inside absolute paths, the same way
    `check.py` strips it out of an `ask()` answer), and the JSON's own
    `fingerprint` and `repo`, which record which checkout was mapped and
    when. Both are replaced by fixed markers so a map built here and a map
    built by `regen.py` a month ago compare byte for byte.
    """
    content = open(os.path.join(out_dir, filename), encoding="utf-8").read()
    content = content.replace(root, "<root>")
    if filename.endswith(".json"):
        map_doc = json.loads(content)
        for lookup_key in ("fingerprint", "repo"):
            if lookup_key in map_doc:
                map_doc[lookup_key] = "<" + lookup_key + ">"
        content = json.dumps(map_doc, indent=2)
    return content

_STEP_COUNT = 40  # steps/pay_steps.py: step_pay_1..40, each calling page.click_N()
_CLICK_COUNT = 40  # pages/checkout.py: CheckoutPage.click_1..40


def _write(path: str, content: str) -> None:
    # Skips the write, and so the mtime bump, when the content already
    # matches: `build_all()` regenerates a fixture's repo on every call, and
    # a real, unchanged tree does not get every file rewritten between two
    # builds of it either. Without this, calling `build_all()` twice on the
    # same root looks cold to the parse cache both times - every file's
    # mtime moved even though nothing in it did - and a "warm rebuild"
    # check built on top of that would never actually be warm.
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(path, encoding="utf-8") as handle:
            if handle.read() == content:
                return
    except OSError:
        pass
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)


def _build_suite(repo: str) -> None:
    _write(os.path.join(repo, "features", "checkout", "pay.feature"), """\
Feature: Pay for an order

  Scenario: Customer pays with a saved card
    Given a customer with a saved card
    When they pay for the invoice
    Then the payment is charged
    And a receipt is emailed

  Scenario: Customer pays and the charge is declined
    Given a customer with a card that will be declined
    When they pay for the invoice
    Then the charge is declined
    And they see a retry prompt

  Scenario: Customer pays with a new card
    Given a customer with no saved card
    When they add a new card and pay for the invoice
    Then the payment is charged
""")
    _write(os.path.join(repo, "features", "login.feature"), """\
Feature: Log in

  Scenario: Successful login
    Given a registered user
    When they log in with valid credentials
    Then they land on the dashboard

  Scenario: Failed login
    Given a registered user
    When they log in with the wrong password
    Then they see an error message
""")

    pay_lines = [
        '"""Step definitions for paying at checkout."""',
        "",
        "from behave import step",
        "",
        "from pages.checkout import CheckoutPage",
        "",
        "page = CheckoutPage()",
        "",
    ]
    for index in range(1, _STEP_COUNT + 1):
        pay_lines += [
            "",
            f'@step("pay step {index}")',
            f"def step_pay_{index}(context):",
            f"    page.click_{index}()",
        ]
    _write(os.path.join(repo, "steps", "pay_steps.py"), "\n".join(pay_lines) + "\n")

    _write(os.path.join(repo, "steps", "login_steps.py"), '''\
"""Step definitions for logging in."""

from behave import given, then, when


@given("a registered user")
def step_registered_user(context):
    pass


@when("they log in with valid credentials")
def step_login_valid(context):
    pass


@when("they log in with the wrong password")
def step_login_invalid(context):
    pass


@then("they land on the dashboard")
def step_on_dashboard(context):
    pass


@then("they see an error message")
def step_login_error(context):
    pass
''')

    page_lines = [
        '"""The checkout page: every element pay_steps.py clicks through."""',
        "",
        "",
        "class CheckoutPage:",
        '    """Page object for the checkout flow."""',
    ]
    for index in range(1, _CLICK_COUNT + 1):
        page_lines += [
            "",
            f"    def click_{index}(self):",
            "        pass",
        ]
    _write(os.path.join(repo, "pages", "checkout.py"), "\n".join(page_lines) + "\n")


def _build_code(repo: str) -> None:
    _write(os.path.join(repo, "app", "api.py"), '''\
"""HTTP routes for invoices."""

from fastapi import FastAPI

app = FastAPI()


@app.get("/invoice")
def list_invoices():
    """Return every invoice."""
    return []


@app.get("/invoice/{id}")
def get_invoice(id: str):
    """Return one invoice by id."""
    return {"id": id}


@app.get("/health")
def health():
    """Liveness check."""
    return {"status": "ok"}
''')

    _write(os.path.join(repo, "app", "models.py"), '''\
"""The billing data model."""

from sqlalchemy import Column, Integer, String
from sqlalchemy.orm import declarative_base

Base = declarative_base()


class Invoice(Base):
    """An invoice raised for a customer."""

    __tablename__ = "invoices"

    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer)
    amount = Column(Integer)


class Customer(Base):
    """A billed customer."""

    __tablename__ = "customers"

    id = Column(Integer, primary_key=True)
    name = Column(String)
''')

    _write(os.path.join(repo, "app", "billing.py"), '''\
"""Charging and refunding a customer's card."""


def charge(customer_id: int, amount: int) -> str:
    """Charge a customer's card for an invoice."""
    return "charged"


def refund(customer_id: int, amount: int) -> str:
    """Refund a customer's card."""
    return "refunded"
''')

    _write(os.path.join(repo, "app", "cli.py"), '''\
"""Command line entry point for billing operations."""

import argparse


def main() -> int:
    """Send or retry a billing job, picked from the command line."""
    parser = argparse.ArgumentParser(prog="billing")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("send")
    sub.add_parser("retry")
    parser.parse_args()
    return 0


if __name__ == "__main__":
    main()
''')

    _write(os.path.join(repo, "Makefile"), """\
test:
\tpytest

lint:
\truff check .
""")


def _build_poly(repo: str) -> None:
    _write(os.path.join(repo, "a.ts"), """\
export function charge(amount: number): string {
  return `charged ${amount}`;
}
""")

    _write(os.path.join(repo, "b.ts"), """\
import { charge } from "./a";

export function payInvoice(amount: number): string {
  return charge(amount);
}
""")

    _write(os.path.join(repo, "main.go"), """\
package main

func Serve() {
	// starts the HTTP server
}

func TestServe() {
	// exercises Serve directly, with no test file
	Serve()
}

func main() {
	Serve()
}
""")

    _write(os.path.join(repo, "migrations", "V1__init.sql"), """\
CREATE TABLE customers (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);
""")


_BUILDERS = {"suite": _build_suite, "code": _build_code, "poly": _build_poly}


def build_all(root: str) -> dict:
    """Build the three fixtures under `root`, map each the way `main()` maps a
    repository, and return `{fixture: out_dir}`.

    Mirrors `main()`'s three writes (read there: `build()`, then `digest()`
    and `brief()` written to `framework_map.json`, `.md` and `_brief.md`)
    without the parts `main()` adds around them that do not affect those
    three files: the CLI's `--only`/`--skip`/`--max-lines` trimming (all off
    by default) and the git/mtime fingerprint (recorded in the JSON for cache
    invalidation, never read back out of it here).

    Nothing here resets the mapper's module-level indexes between fixtures.
    It used to, through a private `_reset_state()` that reached into
    `mapper.DEFINITIONS` and six siblings by hand, because three unrelated
    fixtures in one process would otherwise each carry the previous one's
    names, counts and truncation notes. `build()` now clears them itself, so
    every in-process caller gets what a fresh process would, not only this
    one.

    `redact(m)`, which `main()` also calls, is deliberately skipped: it
    replaces anything shaped like a credential with `[redacted]`, and its
    generic base64-like pattern occasionally matches a long, separator-free
    stretch of a real temporary directory name, redacting part of a path
    unpredictably depending on what that run's OS-assigned temp name happens
    to be. A fixture never carries a real secret, so there is nothing here
    for `redact()` to protect, and skipping it keeps the absolute paths that
    land in `## Defined here` intact and equally easy to normalise away in
    `check.py`/`regen.py`.

    `redact_lines=False` says the same thing one layer in. `build()` now
    redacts each file's lines as it records them, so that what it returns is
    what the published map holds and anything computed over `lines` inside
    the build is computed over that same text. A fixture wants the raw lines
    for the reason above, and says so here rather than being an exception the
    default quietly makes for it.
    """
    saved_env = {entry_key: os.environ.get(entry_key)
                 for entry_key in ("AGENT_REPO", "PRODUCT_SRC", "WAWE_JUNIT_DIRS")}
    outs = {}
    try:
        for symbol_name in FIXTURES:
            repo = os.path.join(root, symbol_name, "repo")
            out_dir = os.path.join(root, symbol_name, "out")
            os.makedirs(repo, exist_ok=True)
            _BUILDERS[symbol_name](repo)

            os.environ["AGENT_REPO"] = repo
            # A fixture has no product checked out beside it; without this,
            # `_product_roots()` would look for an `src` sibling of `repo` and,
            # given three fixtures living under one `root`, could see another
            # fixture's directory and index it as "the product".
            os.environ["PRODUCT_SRC"] = "none"
            # `build()`'s default junit roots include `/runs` when it exists,
            # which a machine set up for real scoped runs (this project's own)
            # may well have. A fixture has no scenario history of its own, so
            # it points at a directory that never exists rather than at
            # nothing: an empty `WAWE_JUNIT_DIRS` is treated as unset, and
            # falls back to that same default.
            os.environ["WAWE_JUNIT_DIRS"] = os.path.join(repo, ".no-junit-dirs")

            # Before the build, not after: build() saves its parse cache into
            # out_dir itself, and only into a directory that already exists
            # (main() creates out_dir the same way, before its own build()
            # call, for the same reason).
            os.makedirs(out_dir, exist_ok=True)
            map_doc = mapper.build(repo, out_dir=out_dir, redact_lines=False)
            with open(os.path.join(out_dir, "framework_map.json"), "w",
                      encoding="utf-8") as handle:
                json.dump(map_doc, handle, indent=2)
            with open(os.path.join(out_dir, "framework_map.md"), "w",
                      encoding="utf-8") as handle:
                handle.write(mapper.digest(map_doc))
            with open(os.path.join(out_dir, "framework_map_brief.md"), "w",
                      encoding="utf-8") as handle:
                handle.write(mapper.brief(map_doc))
            outs[symbol_name] = out_dir
    finally:
        for entry_key, entry_value in saved_env.items():
            if entry_value is None:
                os.environ.pop(entry_key, None)
            else:
                os.environ[entry_key] = entry_value
    return outs
