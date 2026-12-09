"""Contracts, required filters and approved joins are read in the database's SQL dialect."""

from __future__ import annotations

import pytest
from verdict.engine.contracts import ContractError, parse_contracts, validate_contract
from verdict.trust.engine import TrustInputs, assess
from verdict.trust.policy import DataPolicy, parse_join

MEMBER = frozenset({"member"})
SCHEMA = {"orders": ["order_id", "customer_id", "status", "amount"], "customers": ["customer_id", "city"]}
KEYS = {"orders": (frozenset({"order_id"}),), "customers": (frozenset({"customer_id"}),)}

PG = {"metric_id": "revenue", "description": "Paid revenue", "expression": "SUM(orders.amount::numeric)",
      "required_filters": ["orders.status = 'paid'"], "grain": "orders.order_id", "owner": "Finance"}
BQ = {"metric_id": "revenue", "description": "Paid revenue", "expression": "SUM(`orders`.`amount`)",
      "required_filters": ['`orders`.`status` = "paid"'], "dimensions": ["`customers`.`city`"],
      "grain": "`orders`.`order_id`", "owner": "Finance"}


def semantic(sql, contract, dialect, policy=None):
    ins = TrustInputs.from_policy(SCHEMA, policy or DataPolicy(), MEMBER, [contract], dialect, unique_keys=KEYS)
    return {c.name: c for c in assess(sql, ins, ["revenue"]).checks}


# -- PostgreSQL ------------------------------------------------------------------------------------

def test_a_postgres_cast_contract_validates_and_keeps_its_dialect():
    c = validate_contract(PG, SCHEMA, "postgres")
    assert c.dialect == "postgres" and c.grain_key() == [("orders", "order_id")]


@pytest.mark.parametrize("sql", [
    "SELECT SUM(o.amount::numeric) FROM orders o WHERE o.status = 'paid'",
    "SELECT SUM(CAST(o.amount AS NUMERIC)) AS revenue FROM orders AS o WHERE 'paid' = o.status",
])
def test_a_postgres_contract_matches_equivalent_postgres_queries(sql):
    by = semantic(sql, validate_contract(PG, SCHEMA, "postgres"), "postgres")
    assert {n: by[n].status for n in ("contract_expression", "contract_filters", "grain")} == \
        {"contract_expression": "passed", "contract_filters": "passed", "grain": "passed"}


def test_a_postgres_contract_still_refuses_a_different_formula():
    by = semantic("SELECT SUM(o.amount) FROM orders o WHERE o.status = 'paid'",
                  validate_contract(PG, SCHEMA, "postgres"), "postgres")
    assert by["contract_expression"].status == "failed"


# -- BigQuery --------------------------------------------------------------------------------------

def test_backticks_are_refused_in_the_generic_dialect_and_accepted_in_bigquery():
    with pytest.raises(ContractError, match="could not be parsed"):
        validate_contract(BQ, SCHEMA)
    c = validate_contract(BQ, SCHEMA, "bigquery")
    # in BigQuery "paid" is a string, not a column: the generic-dialect guard does not apply
    assert c.parsed_filters()[0].sql("bigquery") == "`orders`.`status` = 'paid'"
    assert c.grain_key() == [("orders", "order_id")]


def test_a_bigquery_contract_and_join_match_an_equivalent_bigquery_query():
    policy = DataPolicy.model_validate(
        {"approved_joins": ["`orders`.`customer_id` = `customers`.`customer_id`"]}, context={"dialect": "bigquery"})
    sql = ("SELECT c.city, SUM(o.amount) FROM `orders` AS o JOIN `customers` AS c ON o.customer_id = c.customer_id "
           "WHERE o.status = 'paid' GROUP BY c.city")
    by = semantic(sql, validate_contract(BQ, SCHEMA, "bigquery"), "bigquery", policy)
    assert all(by[n].status == "passed" for n in
               ("joins", "contract_expression", "contract_filters", "contract_dimensions", "grain")), by


def test_a_bigquery_contract_still_catches_a_missing_filter():
    by = semantic("SELECT SUM(o.amount) FROM `orders` AS o", validate_contract(BQ, SCHEMA, "bigquery"), "bigquery")
    assert by["contract_filters"].status == "failed"


def test_approved_joins_parse_in_the_given_dialect():
    assert parse_join("`orders`.`customer_id` = `customers`.`customer_id`", "bigquery") == \
        frozenset({("orders", "customer_id"), ("customers", "customer_id")})
    with pytest.raises(ValueError):
        parse_join("`orders`.`customer_id` = `customers`.`customer_id`")
    with pytest.raises(ValueError):
        DataPolicy.model_validate({"approved_joins": ["`a`.`x` = `b`.`y`"]})


def test_import_reads_contracts_in_the_database_dialect():
    text = ("verdict_contracts: 1\ncontracts:\n  - metric_id: revenue\n    description: Paid revenue\n"
            "    expression: SUM(orders.amount::numeric)\n    grain: orders.order_id\n    owner: Finance\n")
    [c] = parse_contracts(text, "yaml", SCHEMA, "postgres")
    assert c.dialect == "postgres"


# -- SQLite stays as it was -----------------------------------------------------------------------

def test_sqlite_contracts_keep_their_old_behaviour():
    c = validate_contract({**PG, "expression": "SUM(orders.amount)", "grain": "order_line"}, SCHEMA)
    assert c.dialect is None and c.grain_key() is None
    with pytest.raises(ContractError, match="names a column"):
        validate_contract({**PG, "required_filters": ['orders.status = "paid"']}, SCHEMA, "sqlite")


@pytest.mark.parametrize("grain", ["orders.order_id, customers.customer_id", "order_id", "orders.*", "Order Line"])
def test_a_grain_is_a_label_or_columns_of_one_table(grain):
    if grain == "order_id":                       # a bare word is a label
        assert validate_contract({**PG, "grain": grain}, SCHEMA, "postgres").grain_key() is None
        return
    with pytest.raises(ContractError, match="grain"):
        validate_contract({**PG, "grain": grain}, SCHEMA, "postgres")


def test_a_grain_key_column_must_exist():
    with pytest.raises(ContractError, match=r"unknown column: orders\.nope"):
        validate_contract({**PG, "grain": "orders.nope"}, SCHEMA, "postgres")
