"""The contract check's pieces: types, the observed contract, the decision record, the decoder hook.
The tool itself (`datacontract breaking`) runs in the lab, not here."""

from datetime import UTC, datetime

import pytest

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("yaml")

from cdc import contract_check, pgoutput  # noqa: E402
from tests.test_cdc_pgoutput import BEGIN, COMMIT, RELATION  # noqa: E402


def relation(*columns):
    return pgoutput.Relation(1, "public", "users", "d", [pgoutput.Column(*c) for c in columns])


def test_column_types_follow_the_oid_and_the_numeric_type_modifier():
    assert contract_check.column_type(20, -1) == ("integer", "bigint")
    assert contract_check.column_type(1184, -1) == ("timestamp", "timestamptz")
    assert contract_check.column_type(1700, ((10 << 16) | 2) + 4) == ("number", "numeric(10,2)")
    assert contract_check.column_type(1700, -1) == ("number", "numeric")
    assert contract_check.column_type(999999, -1) == ("string", "oid:999999")


def test_the_committed_contract_is_cut_to_one_table_and_to_the_carried_columns():
    doc = contract_check.committed("users", ["user_id", "email"])
    assert [t["name"] for t in doc["schema"]] == ["users"]
    assert [p["name"] for p in doc["schema"][0]["properties"]] == ["user_id", "email"]


def test_the_observed_contract_comes_from_the_relation_message():
    rel = relation(("user_id", True, 20, -1), ("email_address", False, 25, -1))
    doc = contract_check.observed("users", rel, {"email_address"})
    props = {p["name"]: p for p in doc["schema"][0]["properties"]}
    assert list(props) == ["user_id", "email_address"]
    assert props["user_id"]["primaryKey"] and props["user_id"]["required"]
    assert props["email_address"]["required"] and props["email_address"]["physicalType"] == "text"
    assert "primaryKey" not in props["email_address"]


def test_the_tools_change_table_is_read_by_level_kind_path_and_message():
    out = "│ ERROR │ breaking │ users.email │ x │ y │ Removed property email │\n│ INFO │ x │ p │ a │ b │ m │"
    rows = contract_check.parse(out)
    assert [(r["level"], r["path"], r["message"]) for r in rows] == [
        ("ERROR", "users.email", "Removed property email"),
        ("INFO", "p", "m"),
    ]


def test_the_signature_changes_with_a_rename():
    a = contract_check.signature(relation(("user_id", True, 20, -1), ("email", False, 25, -1)))
    b = contract_check.signature(relation(("user_id", True, 20, -1), ("email_address", False, 25, -1)))
    assert a != b


def test_the_decoder_hands_each_relation_message_to_the_hook_before_its_changes():
    seen = []
    decoder = pgoutput.Decoder(
        on_relation=lambda rel: seen.append((rel.table, [c.name for c in rel.columns]))
    )
    for m in (BEGIN, RELATION):
        decoder.feed(m)
    assert seen == [("users", ["user_id", "email"])]
    assert decoder.feed(COMMIT) is not None


class Catalog:
    """Stands in for the control connection that reads NOT NULL flags."""

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *args):
        pass

    def fetchall(self):
        return [("user_id",)]


def test_a_decision_is_recorded_once_per_column_list_with_the_carrying_transactions_position(monkeypatch):
    calls = []

    def decide(table, rel, notnull, carried):
        calls.append(table)
        return {"verdict": "quarantine", "breaking": True, "exit_code": 1, "seconds": 0.5,
                "breaking_changes": ["x"], "info_changes": 0, "stderr": ""}  # fmt: skip

    monkeypatch.setattr(contract_check, "decide", decide)
    con = duckdb.connect()
    con.execute(contract_check.SCHEMA)
    watch = contract_check.Watch(con, Catalog(), {"users": ["user_id"]})
    rel = relation(("user_id", True, 20, -1))
    watch.on_relation(rel)
    watch.on_relation(rel)  # the same list again: no second check
    txn = pgoutput.Transaction(77, 78, 5, datetime(2026, 11, 1, tzinfo=UTC))
    watch.commit(txn)
    assert calls == ["users"]
    assert con.execute(
        "select tbl, verdict, breaking, first_dml_commit_lsn from contract_decisions"
    ).fetchall() == [("users", "quarantine", True, 77)]
    assert contract_check.Watch(con, Catalog(), {}).known["users"] == contract_check.signature(rel)
