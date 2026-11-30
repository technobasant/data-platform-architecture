"""Staging logic on a small in-memory DuckDB: Type 2 history, deletes, deduplication."""

import json

import pytest

duckdb = pytest.importorskip("duckdb")

from cdc import staging  # noqa: E402

T0, T1, T2, T3 = (
    "2026-11-01 10:00:00+00",
    "2026-11-01 11:00:00+00",
    "2026-11-01 12:00:00+00",
    "2026-11-01 13:00:00+00",
)
USER = {"user_id": 1, "account_id": 5, "email": "a@x.example", "full_name": "Ann", "role": "admin",
        "created_at": "2024-01-01 00:00:00+00"}  # fmt: skip
ACCOUNT = {"account_id": 5, "account_name": "Acme", "domain": "acme.example", "industry": "retail",
           "country": "US", "plan_id": 1, "status": "active", "signup_at": "2024-01-01 00:00:00+00",
           "updated_at": "2026-09-01 00:00:00+00"}  # fmt: skip


@pytest.fixture
def con():
    con = duckdb.connect()
    con.execute("""create table raw_changes (commit_lsn bigint, xid bigint, seq_in_txn bigint,
        commit_ts timestamptz, captured_at timestamptz, tbl varchar, op varchar, key json, "row" json)""")
    return con


def add(con, lsn, seq, ts, tbl, op, row, key_col, captured="2026-11-01 14:00:00+00"):
    key = {key_col: row[key_col]}
    con.execute("insert into raw_changes values (?, 1, ?, ?, ?, ?, ?, ?, ?)",
                [lsn, seq, ts, captured, tbl, op, json.dumps(key), json.dumps(row)])  # fmt: skip


def user(con, lsn, ts, op, seq=0, **changes):
    row = {**USER, **changes}
    add(con, lsn, seq, ts, "users", op, row if op != "D" else {"user_id": 1}, "user_id")


def versions(con, table, key, value):
    return con.execute(
        f"select valid_from::varchar, valid_to::varchar, is_current from {table}"
        f" where {key} = ? order by valid_from",
        [value],
    ).fetchall()


def test_update_closes_the_row_and_opens_the_next_at_the_commit_time(con):
    user(con, 10, T0, "S")
    user(con, 20, T1, "U", full_name="Ann B")
    staging.build(con)
    rows = con.execute(
        "select full_name, valid_from::varchar, valid_to::varchar from stg_users order by valid_from"
    ).fetchall()
    assert rows == [("Ann", "2026-11-01 10:00:00+00", "2026-11-01 11:00:00+00"),
                    ("Ann B", "2026-11-01 11:00:00+00", None)]  # fmt: skip


def test_delete_closes_the_current_row_and_keeps_personal_columns(con):
    user(con, 10, T0, "S")
    user(con, 20, T2, "D")
    staging.build(con)
    assert con.execute(
        "select email, full_name, valid_to::varchar, is_current from stg_users"
    ).fetchall() == [("a@x.example", "Ann", "2026-11-01 12:00:00+00", False)]


def test_a_row_inserted_again_after_a_delete_is_a_new_version(con):
    user(con, 10, T0, "S")
    user(con, 20, T1, "D")
    user(con, 30, T2, "I")
    staging.build(con)
    assert versions(con, "stg_users", "user_id", 1) == [
        ("2026-11-01 10:00:00+00", "2026-11-01 11:00:00+00", False),
        ("2026-11-01 12:00:00+00", None, True),
    ]


def test_update_that_changes_no_tracked_column_opens_no_version(con):
    user(con, 10, T0, "S")
    user(con, 20, T1, "U")  # same values: what an unpublished column's update looks like
    staging.build(con)
    assert versions(con, "stg_users", "user_id", 1) == [("2026-11-01 10:00:00+00", None, True)]


def test_account_plan_change_is_a_version_but_updated_at_alone_is_not(con):
    add(con, 10, 0, T0, "accounts", "S", ACCOUNT, "account_id")
    add(con, 20, 0, T1, "accounts", "U", {**ACCOUNT, "updated_at": "2026-11-01 11:00:00+00"}, "account_id")
    add(con, 30, 0, T2, "accounts", "U", {**ACCOUNT, "plan_id": 3, "updated_at": T2}, "account_id")
    staging.build(con)
    rows = con.execute(
        "select plan_id, valid_from::varchar, valid_to::varchar from stg_accounts order by valid_from"
    ).fetchall()
    assert rows == [
        (1, "2026-11-01 10:00:00+00", "2026-11-01 12:00:00+00"),
        (3, "2026-11-01 12:00:00+00", None),
    ]


def test_a_change_raw_holds_twice_is_kept_once(con):
    user(con, 10, T0, "S")
    user(con, 20, T1, "U", full_name="Ann B")
    user(con, 20, T1, "U", full_name="Ann B")  # replayed after a crash: same (commit_lsn, seq_in_txn)
    stats = staging.build(con)
    assert stats["streamed_rows_in_raw"] == 2 and stats["streamed_rows_after_dedup"] == 1
    assert stats["duplicates_removed"] == 1
    assert con.execute("select count(*) from stg_users").fetchone()[0] == 2


def test_two_changes_in_one_transaction_are_not_duplicates(con):
    user(con, 10, T0, "S")
    user(con, 20, T1, "U", seq=0, full_name="Ann B")
    user(con, 20, T1, "U", seq=1, full_name="Ann C")
    staging.build(con)
    assert con.execute("select full_name from stg_users where is_current").fetchone() == ("Ann C",)


def test_event_deletes_from_the_purge_are_ignored(con):
    for event_id, day in ((1, "2026-07-02"), (2, "2026-07-02"), (3, "2026-07-03")):
        row = {"event_id": event_id, "account_id": 5, "user_id": 1, "event_type": "login", "platform": "web",
               "event_at": f"{day} 08:00:00+00", "received_at": f"{day} 08:00:30+00"}  # fmt: skip
        add(con, 10, event_id, T0, "events", "S", row, "event_id")
    add(con, 20, 0, T2, "events", "D", {"event_id": 1}, "event_id")
    add(con, 20, 1, T2, "events", "D", {"event_id": 2}, "event_id")
    stats = staging.build(con)
    assert stats["event_deletes_ignored"] == 2
    per_day = "select event_day::varchar, count(*) from stg_events group by 1 order by 1"
    assert con.execute(per_day).fetchall() == [
        ("2026-07-02", 2), ("2026-07-03", 1)
    ]  # fmt: skip


def test_plans_keep_the_latest_version(con):
    add(
        con,
        10,
        0,
        T0,
        "plans",
        "S",
        {"plan_id": 2, "plan_name": "team", "monthly_price_usd": "49.00"},
        "plan_id",
    )
    add(
        con,
        20,
        0,
        T1,
        "plans",
        "U",
        {"plan_id": 2, "plan_name": "team", "monthly_price_usd": "59.00"},
        "plan_id",
    )
    staging.build(con)
    assert [
        (p, str(price))
        for p, price in con.execute("select plan_id, monthly_price_usd from stg_plans").fetchall()
    ] == [(2, "59.00")]
