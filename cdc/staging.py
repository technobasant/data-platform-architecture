"""Staging from the raw change log, in DuckDB.

    uv run --group cdc python -m cdc.staging       # reads out/raw.duckdb, writes out/staging.duckdb

Reads `raw_changes` (capture must not be running: DuckDB allows one writer) and builds:

  stg_events    every insert, snapshot or streamed; the product's 90-day purge arrives as
                deletes and is ignored on purpose (0002): the platform keeps its own history
  stg_users     Type 2 history (0007): one row per version with valid_from and valid_to taken
  stg_accounts  from the commit time of the change; a delete closes the current row. `email` and
                `full_name` of stg_users open no version: they are overwritten in place (0017),
                so every version of a user carries the values of the user's latest change, and
                after a delete (it carries only the key) they stay as they were until the
                erasure job (0012, cdc/erase.py)
  stg_plans     the current plan list (Type 1)

Deduplication comes first: a change that raw holds twice (capture crashed between its write
and its confirmation) is kept once, by (commit_lsn, seq_in_txn). Snapshot rows ('S') get a
unique sequence number as they are copied and are not compared.

A record that changes no tracked column (the update of a column the table does not track, or
a rewrite of the same values) does not open a new version.

Two things come from capture beyond the change stream:

  quarantine   `contract_decisions` (contract_check.py) holds a table's breaking schema change
               with the position of its first change. Rows of that table from that position on
               are not applied (raw keeps them); the other tables are built as before.
  re-snapshot  after a lost slot capture copies the tables again as 'R' rows at a new position.
               Each 'R' set is reconciled against the state staging holds just before it: a row
               the snapshot lacks is closed, a row that differs opens a new version, a row the
               stream never delivered is opened, all at the snapshot's time. What happened
               between is not recoverable: a row changed twice in the gap shows one version, and
               a delete shows at the snapshot's time, not its commit time.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import duckdb

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
RAW = OUT / "raw.duckdb"
STAGING = OUT / "staging.duckdb"

USERS = {
    "user_id": "BIGINT", "account_id": "BIGINT", "email": "VARCHAR", "full_name": "VARCHAR",
    "role": "VARCHAR", "created_at": "TIMESTAMPTZ",
}  # fmt: skip
ACCOUNTS = {
    "account_id": "BIGINT", "account_name": "VARCHAR", "domain": "VARCHAR", "industry": "VARCHAR",
    "country": "VARCHAR", "plan_id": "INTEGER", "status": "VARCHAR", "signup_at": "TIMESTAMPTZ",
    "updated_at": "TIMESTAMPTZ",
}  # fmt: skip
EVENTS = {
    "event_id": "BIGINT", "account_id": "BIGINT", "user_id": "BIGINT", "event_type": "VARCHAR",
    "platform": "VARCHAR", "event_at": "TIMESTAMPTZ", "received_at": "TIMESTAMPTZ",
}  # fmt: skip
PLANS = {"plan_id": "INTEGER", "plan_name": "VARCHAR", "monthly_price_usd": "DECIMAL(10,2)"}
PERSONAL_USERS = ("email", "full_name")  # overwritten in place, never historized (docs/06, 0017)


def field(col: str, typ: str) -> str:
    return f"cast(json_extract_string(\"row\", '$.{col}') as {typ}) as {col}"


def hashed(tracked: list[str]) -> str:
    return ", ".join(f"coalesce(cast({c} as varchar), '')" for c in tracked)


def events_for(
    con, name: str, table: str, key: str, attrs: dict, tracked: list[str], overwritten: tuple = ()
) -> list[dict]:
    """Table `ev_<name>`: every change to the table, then the reconciliation of each 'R' snapshot.
    Returns what each reconciliation did. A snapshot row that differs only in an overwritten
    column still adds an event (it carries the new value; no version opens, `h` is unchanged)."""
    select_attrs = ", ".join(field(c, t) for c, t in attrs.items())
    con.execute(f"""
        create or replace table ev_{name} as
        with changes as (
            select cast(json_extract_string(key, '$.{key}') as bigint) as {key},
                   op, commit_lsn, seq_in_txn, commit_ts, {select_attrs}
            from raw_all where tbl = '{table}'
        )
        select *, md5(concat_ws('|', {hashed(tracked)})) as h from changes
    """)
    done = []
    differs = ""
    if overwritten:
        mine, theirs = hashed([f"p.{c}" for c in overwritten]), hashed([f"s.{c}" for c in overwritten])
        differs = f" or md5(concat_ws('|', {mine})) <> md5(concat_ws('|', {theirs}))"
    snaps = con.execute(
        "select distinct commit_lsn, commit_ts from raw_snap where tbl = ? order by 1", [table]
    ).fetchall()
    for lsn, taken in snaps:
        con.execute(f"""
            create or replace temp table snap_rows as
            with s as (
                select cast(json_extract_string(key, '$.{key}') as bigint) as {key}, {select_attrs}
                from raw_snap where tbl = '{table}' and commit_lsn = {lsn}
            )
            select *, md5(concat_ws('|', {hashed(tracked)})) as h from s
        """)
        con.execute(f"""
            create or replace temp table prior as
            select * from ev_{name} where commit_lsn < {lsn}
            qualify row_number() over (partition by {key} order by commit_lsn desc, seq_in_txn desc) = 1
        """)
        con.execute(f"""
            insert into ev_{name}
            select s.{key}, case when p.{key} is null or p.op = 'D' then 'I' else 'U' end,
                   {lsn}, 0, ?, {", ".join("s." + c for c in attrs)}, s.h
            from snap_rows s left join prior p on s.{key} = p.{key}
            where p.{key} is null or p.op = 'D' or p.h <> s.h{differs}
            union all
            select p.{key}, 'D', {lsn}, 0, ?, {", ".join("p." + c for c in attrs)}, p.h
            from prior p
            where p.op <> 'D' and not exists (select 1 from snap_rows s where s.{key} = p.{key})
        """, [taken, taken])  # fmt: skip
        counts = dict(con.execute(f"select op, count(*) from ev_{name} where commit_lsn = {lsn} group by op")
                      .fetchall())  # fmt: skip
        record = {"table": table, "snapshot_lsn": lsn, "snapshot_at": str(taken),
                  "rows_in_snapshot": con.execute("select count(*) from snap_rows").fetchone()[0],
                  "opened_new_row": counts.get("I", 0), "opened_new_version": counts.get("U", 0),
                  "closed_missing_row": counts.get("D", 0)}  # fmt: skip
        if overwritten:  # an update that changed only overwritten columns opens no version
            only = con.execute(f"""
                select count(*) from ev_{name} e join prior p on e.{key} = p.{key}
                where e.commit_lsn = {lsn} and e.op = 'U' and e.h = p.h
            """).fetchone()[0]
            record["opened_new_version"] -= only
            record["updated_overwritten_columns_only"] = only
        done.append(record)
    return done


def build_type2(
    con, name: str, table: str, key: str, columns: dict, untracked: tuple = (), overwritten: tuple = ()
) -> list[dict]:
    """Table `<name>`: Type 2 versions of `table`. `untracked` columns open no version but each
    version keeps its own value. `overwritten` columns (untracked as well) are set on every
    version to the value of the key's latest change that carries one: a delete record carries
    only the key, so after a delete they stay as they were."""
    attrs = {c: t for c, t in columns.items() if c != key}
    untracked = tuple(untracked) + tuple(overwritten)
    tracked = [c for c in attrs if c not in untracked]
    reconciled = events_for(con, name, table, key, attrs, tracked, tuple(overwritten))
    shown = ", ".join(f"l.{c} as {c}" if c in overwritten else f"v.{c} as {c}" for c in attrs)
    latest = join = ""
    if overwritten:
        latest = f""", latest as (
            select {key}, {", ".join(overwritten)} from ev_{name} where op <> 'D'
            qualify row_number() over (partition by {key} order by commit_lsn desc, seq_in_txn desc) = 1
        )"""
        join = f"left join latest l on v.{key} = l.{key}"
    con.execute(f"""
        create or replace table {name} as
        with marked as (
            select *, lag(h) over w as prev_h, lag(op) over w as prev_op from ev_{name}
            window w as (partition by {key} order by commit_lsn, seq_in_txn)
        ), versions as (
            select *, lead(commit_ts) over w as next_ts from marked
            where op = 'D' or prev_op is null or prev_op = 'D' or h <> prev_h
            window w as (partition by {key} order by commit_lsn, seq_in_txn)
        ){latest}
        select v.{key}, {shown}, v.commit_ts as valid_from, v.next_ts as valid_to,
               v.next_ts is null as is_current
        from versions v {join} where v.op <> 'D'
    """)
    return reconciled


def quarantine(con, raw: str) -> dict:
    """Table `quarantine`: where each breaking schema change started, from capture's decisions."""
    prefix = raw.rpartition(".")[0]
    decisions = f"{prefix}.contract_decisions" if prefix else "contract_decisions"
    try:
        con.execute(f"""
            create or replace table quarantine as
            select tbl, min(first_dml_commit_lsn) as from_lsn, min(decided_at) as decided_at
            from {decisions} where verdict = 'quarantine' group by tbl
        """)
    except duckdb.CatalogException:  # no decisions recorded: nothing in quarantine
        con.execute(
            "create or replace table quarantine (tbl varchar, from_lsn bigint, decided_at timestamptz)"
        )
    return {r[0]: {"from_lsn": r[1], "decided_at": str(r[2])}
            for r in con.execute("select * from quarantine").fetchall()}  # fmt: skip


def build(con, raw: str = "raw_changes") -> dict:
    """Build the staging tables in `con` from the table or view `raw`; return what was done."""
    con.execute("set TimeZone = 'UTC'")
    started = time.time()
    held = quarantine(con, raw)
    con.execute(f"""
        create or replace view raw_ok as
        select r.* from {raw} r
        where not exists (select 1 from quarantine q where q.tbl = r.tbl and r.commit_lsn >= q.from_lsn)
    """)
    con.execute("""
        create or replace table raw_unique as
        select * from raw_ok where op not in ('S', 'R')
        qualify row_number() over (partition by commit_lsn, seq_in_txn order by captured_at) = 1
    """)
    con.execute(
        "create or replace view raw_all as select * from raw_ok where op = 'S' "
        "union all select * from raw_unique"
    )
    con.execute("create or replace view raw_snap as select * from raw_ok where op = 'R'")
    streamed = con.execute(f"select count(*) from {raw} where op not in ('S', 'R')").fetchone()[0]
    unique = con.execute("select count(*) from raw_unique").fetchone()[0]
    for tbl in held:
        held[tbl]["rows_held_back"] = con.execute(
            f"select count(*) from {raw} where tbl = ? and commit_lsn >= ?", [tbl, held[tbl]["from_lsn"]]
        ).fetchone()[0]

    reconciled = build_type2(con, "stg_users", "users", "user_id", USERS, overwritten=PERSONAL_USERS)
    reconciled += build_type2(
        con, "stg_accounts", "accounts", "account_id", ACCOUNTS, untracked=("updated_at",)
    )
    reconciled += build_type2(con, "plans_history", "plans", "plan_id", PLANS)
    con.execute("""
        create or replace table stg_plans as
        select plan_id, plan_name, monthly_price_usd from plans_history where is_current
    """)
    types = json.dumps(EVENTS).replace(" ", "")
    snapshot_events = ""
    if con.execute("select count(*) from raw_snap where tbl = 'events'").fetchone()[0]:
        # rows the stream never delivered (the gap) arrive with the snapshot; the rest are repeats
        snapshot_events = f"""
            union all
            select * from (
                select unnest(json_transform("row", '{types}')) from raw_snap where tbl = 'events'
            ) s where not exists (select 1 from parsed p where p.event_id = s.event_id)
            qualify row_number() over (partition by event_id order by event_id) = 1"""
    con.execute(f"""
        create or replace table stg_events as
        with parsed as (
            select unnest(json_transform("row", '{types}')) from raw_all
            where tbl = 'events' and op in ('S', 'I')
        ), merged as (select * from parsed {snapshot_events})
        select *, cast(event_at as date) as event_day from merged
    """)
    ignored = con.execute("select count(*) from raw_all where tbl = 'events' and op = 'D'").fetchone()[0]
    return {
        "streamed_rows_in_raw": streamed,
        "streamed_rows_after_dedup": unique,
        "duplicates_removed": streamed - unique,
        "event_deletes_ignored": ignored,
        "quarantine": held,
        "reconciled_snapshots": reconciled,
        "seconds": round(time.time() - started, 1),
    }


def rebuild(raw_path: Path = RAW, staging_path: Path = STAGING) -> dict:
    """Build `staging_path` from the file `raw_path`, from nothing: the old file and its WAL go first
    (an erasure relies on that). Nothing may hold `raw_path` for writing. Returns what `build` did."""
    staging_path.unlink(missing_ok=True)
    Path(f"{staging_path}.wal").unlink(missing_ok=True)
    con = duckdb.connect(str(staging_path))
    try:
        con.execute(f"attach '{raw_path}' as raw (read_only)")
        con.execute(f"set temp_directory = '{OUT / 'tmp'}'")
        return build(con, "raw.raw_changes")
    finally:
        con.close()


def main() -> None:
    argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0]).parse_args()
    print(json.dumps(rebuild(), indent=2))


if __name__ == "__main__":
    main()
