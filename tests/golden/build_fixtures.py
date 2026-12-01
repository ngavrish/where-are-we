
import json
import os
import sys

from where_are_we import mapper

FIXTURES = ("suite", "code", "poly")

MAP_FILES = ("framework_map.md", "framework_map_brief.md", "framework_map.json")


def normalised_map(out_dir: str, filename: str, root: str) -> str:
    content = open(os.path.join(out_dir, filename), encoding="utf-8").read()
    content = content.replace(root, "<root>")
    if filename.endswith(".json"):
        map_doc = json.loads(content)
        for lookup_key in ("fingerprint", "repo"):
            if lookup_key in map_doc:
                map_doc[lookup_key] = "<" + lookup_key + ">"
        content = json.dumps(map_doc, indent=2)
    return content

_STEP_COUNT = 40
_CLICK_COUNT = 40


def _write(path: str, content: str) -> None:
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
            os.environ["PRODUCT_SRC"] = "none"
            os.environ["WAWE_JUNIT_DIRS"] = os.path.join(repo, ".no-junit-dirs")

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
