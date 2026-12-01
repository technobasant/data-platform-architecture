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
    user(con, 20, T1, "U", role="owner")
    staging.build(con)
    rows = con.execute(
        "select role, valid_from::varchar, valid_to::varchar from stg_users order by valid_from"
    ).fetchall()
    assert rows == [("admin", "2026-11-01 10:00:00+00", "2026-11-01 11:00:00+00"),
                    ("owner", "2026-11-01 11:00:00+00", None)]  # fmt: skip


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
    user(con, 20, T1, "U", role="owner")
    user(con, 20, T1, "U", role="owner")  # replayed after a crash: same (commit_lsn, seq_in_txn)
    stats = staging.build(con)
    assert stats["streamed_rows_in_raw"] == 2 and stats["streamed_rows_after_dedup"] == 1
    assert stats["duplicates_removed"] == 1
    assert con.execute("select count(*) from stg_users").fetchone()[0] == 2


def test_two_changes_in_one_transaction_are_not_duplicates(con):
    user(con, 10, T0, "S")
    user(con, 20, T1, "U", seq=0, role="owner")
    user(con, 20, T1, "U", seq=1, role="viewer")
    staging.build(con)
    assert con.execute("select role from stg_users where is_current").fetchone() == ("viewer",)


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


# ---- personal columns: overwritten in place, never historized (0017) -------------------------


def test_a_changed_name_opens_no_version_and_every_version_carries_the_latest_personal_values(con):
    user(con, 10, T0, "S")
    user(con, 20, T1, "U", full_name="Ann B", email="ann@y.example")  # only personal columns change
    user(con, 30, T2, "U", role="owner", full_name="Ann C", email="ann@y.example")  # a tracked one too
    staging.build(con)
    assert con.execute(
        "select role, email, full_name, valid_to::varchar from stg_users order by valid_from"
    ).fetchall() == [
        ("admin", "ann@y.example", "Ann C", "2026-11-01 12:00:00+00"),
        ("owner", "ann@y.example", "Ann C", None),
    ]
    assert con.execute("select count(distinct full_name) from stg_users").fetchone()[0] == 1


def test_after_a_delete_the_personal_columns_stay_as_they_were_not_the_deletes_key_only_row(con):
    user(con, 10, T0, "S")
    user(con, 20, T1, "U", full_name="Ann B")
    user(con, 30, T2, "D")  # the stream's delete record carries the key and nothing else
    staging.build(con)
    assert con.execute("select email, full_name, is_current from stg_users").fetchall() == [
        ("a@x.example", "Ann B", False)
    ]


def test_a_user_is_overwritten_with_their_own_latest_values_only(con):
    user(con, 10, T0, "S")
    add(
        con,
        10,
        1,
        T0,
        "users",
        "S",
        {**USER, "user_id": 2, "email": "b@x.example", "full_name": "Bo"},
        "user_id",
    )
    user(con, 20, T1, "U", full_name="Ann B")
    staging.build(con)
    assert con.execute("select user_id, email, full_name from stg_users order by 1").fetchall() == [
        (1, "a@x.example", "Ann B"),
        (2, "b@x.example", "Bo"),
    ]


def test_a_resnapshot_that_differs_only_in_a_personal_column_updates_it_without_a_version(con):
    user(con, 10, T0, "S")
    snapshot_user(con, 100, 0, 1, full_name="Ann Renamed")  # renamed in the gap, nothing else
    stats = staging.build(con)
    assert con.execute("select full_name from stg_users").fetchall() == [("Ann Renamed",)]
    users = next(r for r in stats["reconciled_snapshots"] if r["table"] == "users")
    assert (users["opened_new_version"], users["updated_overwritten_columns_only"]) == (0, 1)


def test_build_type2_overwritten_columns_are_generic(con):
    cols = {"k": "BIGINT", "a": "VARCHAR", "b": "VARCHAR"}
    for lsn, ts, op, row in (
        (10, T0, "S", {"k": 1, "a": "x", "b": "p"}),
        (20, T1, "U", {"k": 1, "a": "y", "b": "p"}),
        (30, T2, "U", {"k": 1, "a": "y", "b": "q"}),
    ):
        add(con, lsn, 0, ts, "things", op, row, "k")
    con.execute("set TimeZone = 'UTC'")
    con.execute("create view raw_all as select * from raw_changes")
    con.execute("create view raw_snap as select * from raw_changes where op = 'R'")
    staging.build_type2(con, "things_hist", "things", "k", cols, overwritten=("a",))
    assert con.execute("select a, b from things_hist order by valid_from").fetchall() == [
        ("y", "p"),
        ("y", "q"),
    ]


# ---- quarantine: a breaking schema change stops one table in staging -------------------------


def decision(con, tbl, verdict, lsn):
    con.execute(
        "create table if not exists contract_decisions"
        " (tbl varchar, verdict varchar, first_dml_commit_lsn bigint, decided_at timestamptz)"
    )
    con.execute("insert into contract_decisions values (?, ?, ?, ?)", [tbl, verdict, lsn, T2])


def test_a_quarantined_table_stops_at_the_first_change_after_the_schema_change(con):
    user(con, 10, T0, "S")
    user(con, 20, T1, "U", role="owner")
    user(con, 30, T2, "U", role="viewer")  # the first change after the rename
    add(con, 40, 0, T3, "accounts", "U", {**ACCOUNT, "plan_id": 2}, "account_id")
    decision(con, "users", "quarantine", 30)
    stats = staging.build(con)
    assert [r[0] for r in con.execute("select role from stg_users order by valid_from").fetchall()] == [
        "admin",
        "owner",
    ]
    assert stats["quarantine"]["users"]["rows_held_back"] == 1
    assert con.execute("select plan_id from stg_accounts where is_current").fetchall() == [(2,)]


def test_an_accepted_schema_change_holds_nothing_back(con):
    user(con, 10, T0, "S")
    user(con, 20, T1, "U", role="owner")
    decision(con, "users", "accept", 20)
    stats = staging.build(con)
    assert stats["quarantine"] == {}
    assert con.execute("select role from stg_users where is_current").fetchall() == [("owner",)]


# ---- a re-snapshot is reconciled against what staging already holds --------------------------


def snapshot_user(con, lsn, seq, uid, **changes):
    add(con, lsn, seq, T3, "users", "R", {**USER, "user_id": uid, **changes}, "user_id")


def test_a_resnapshot_closes_missing_rows_and_opens_changed_and_new_ones_at_the_snapshot_time(con):
    add(con, 10, 0, T0, "users", "S", {**USER, "user_id": 1}, "user_id")
    add(con, 10, 1, T0, "users", "S", {**USER, "user_id": 2, "email": "b@x.example"}, "user_id")
    snapshot_user(con, 100, 0, 1, role="owner")  # changed in the gap
    snapshot_user(con, 100, 1, 3, email="c@x.example")  # new in the gap; user 2 was deleted
    stats = staging.build(con)
    assert versions(con, "stg_users", "user_id", 1) == [
        ("2026-11-01 10:00:00+00", "2026-11-01 13:00:00+00", False),
        ("2026-11-01 13:00:00+00", None, True),
    ]
    assert versions(con, "stg_users", "user_id", 2) == [
        ("2026-11-01 10:00:00+00", "2026-11-01 13:00:00+00", False)
    ]
    assert versions(con, "stg_users", "user_id", 3) == [("2026-11-01 13:00:00+00", None, True)]
    users = next(r for r in stats["reconciled_snapshots"] if r["table"] == "users")
    assert (users["opened_new_row"], users["opened_new_version"], users["closed_missing_row"]) == (1, 1, 1)


def test_a_resnapshot_of_an_unchanged_row_adds_no_version(con):
    user(con, 10, T0, "S")
    snapshot_user(con, 100, 0, 1)
    staging.build(con)
    assert len(versions(con, "stg_users", "user_id", 1)) == 1


def test_a_resnapshot_adds_the_events_the_stream_never_delivered(con):
    event = {"event_id": 1, "account_id": 5, "user_id": 1, "event_type": "login", "platform": "web",
             "event_at": "2026-11-01 09:00:00+00", "received_at": "2026-11-01 09:00:00+00"}  # fmt: skip
    add(con, 10, 0, T0, "events", "S", event, "event_id")
    add(con, 100, 0, T3, "events", "R", event, "event_id")
    add(con, 100, 1, T3, "events", "R", {**event, "event_id": 2}, "event_id")
    staging.build(con)
    assert con.execute("select event_id from stg_events order by 1").fetchall() == [(1,), (2,)]
