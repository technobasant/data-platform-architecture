"""Staging from the raw change log, in DuckDB.

    uv run --group cdc python -m cdc.staging       # reads out/raw.duckdb, writes out/staging.duckdb

Reads `raw_changes` (capture must not be running: DuckDB allows one writer) and builds:

  stg_events    every insert, snapshot or streamed; the product's 90-day purge arrives as
                deletes and is ignored on purpose (0002): the platform keeps its own history
  stg_users     Type 2 history (0007): one row per version with valid_from and valid_to taken
  stg_accounts  from the commit time of the change; a delete closes the current row; personal
                columns stay as they were, erasure is a separate job (0012)
  stg_plans     the current plan list (Type 1)

Deduplication comes first: a change that raw holds twice (capture crashed between its write
and its confirmation) is kept once, by (commit_lsn, seq_in_txn). Snapshot rows ('S') get a
unique sequence number as they are copied and are not compared.

A record that changes no tracked column (the update of a column the table does not track, or
a rewrite of the same values) does not open a new version.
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


def field(col: str, typ: str) -> str:
    return f"cast(json_extract_string(\"row\", '$.{col}') as {typ}) as {col}"


def build_type2(con, name: str, table: str, key: str, columns: dict, untracked: tuple = ()) -> None:
    attrs = {c: t for c, t in columns.items() if c != key}
    tracked = [c for c in attrs if c not in untracked]
    select_attrs = ", ".join(field(c, t) for c, t in attrs.items())
    hashed = ", ".join(f"coalesce(cast({c} as varchar), '')" for c in tracked)
    con.execute(f"""
        create or replace table {name} as
        with changes as (
            select cast(json_extract_string(key, '$.{key}') as bigint) as {key},
                   op, commit_lsn, seq_in_txn, commit_ts, {select_attrs}
            from raw_all where tbl = '{table}'
        ), hashed as (
            select *, md5(concat_ws('|', {hashed})) as h from changes
        ), marked as (
            select *, lag(h) over w as prev_h, lag(op) over w as prev_op from hashed
            window w as (partition by {key} order by commit_lsn, seq_in_txn)
        ), versions as (
            select *, lead(commit_ts) over w as next_ts from marked
            where op = 'D' or prev_op is null or prev_op = 'D' or h <> prev_h
            window w as (partition by {key} order by commit_lsn, seq_in_txn)
        )
        select {key}, {", ".join(attrs)}, commit_ts as valid_from, next_ts as valid_to,
               next_ts is null as is_current
        from versions where op <> 'D'
    """)


def build(con, raw: str = "raw_changes") -> dict:
    """Build the staging tables in `con` from the table or view `raw`; return what was done."""
    con.execute("set TimeZone = 'UTC'")
    started = time.time()
    con.execute(f"""
        create or replace table raw_unique as
        select * from {raw} where op <> 'S'
        qualify row_number() over (partition by commit_lsn, seq_in_txn order by captured_at) = 1
    """)
    con.execute(
        f"create or replace view raw_all as select * from {raw} where op = 'S' "
        "union all select * from raw_unique"
    )
    streamed = con.execute(f"select count(*) from {raw} where op <> 'S'").fetchone()[0]
    unique = con.execute("select count(*) from raw_unique").fetchone()[0]

    build_type2(con, "stg_users", "users", "user_id", USERS)
    build_type2(con, "stg_accounts", "accounts", "account_id", ACCOUNTS, untracked=("updated_at",))
    types = json.dumps(EVENTS).replace(" ", "")
    con.execute(f"""
        create or replace table stg_events as
        with parsed as (
            select unnest(json_transform("row", '{types}')) from raw_all
            where tbl = 'events' and op in ('S', 'I')
        )
        select *, cast(event_at as date) as event_day from parsed
    """)
    con.execute(f"""
        create or replace table stg_plans as
        select * exclude (op, rn) from (
            select {", ".join(field(c, t) for c, t in PLANS.items())}, op,
                   row_number() over (partition by cast(json_extract_string(key, '$.plan_id') as int)
                                      order by commit_lsn desc, seq_in_txn desc) as rn
            from raw_all where tbl = 'plans'
        ) where rn = 1 and op <> 'D'
    """)
    ignored = con.execute("select count(*) from raw_all where tbl = 'events' and op = 'D'").fetchone()[0]
    return {
        "streamed_rows_in_raw": streamed,
        "streamed_rows_after_dedup": unique,
        "duplicates_removed": streamed - unique,
        "event_deletes_ignored": ignored,
        "seconds": round(time.time() - started, 1),
    }


def main() -> None:
    argparse.ArgumentParser(description=__doc__.split("\n")[0]).parse_args()
    STAGING.unlink(missing_ok=True)
    con = duckdb.connect(str(STAGING))
    con.execute(f"attach '{RAW}' as raw (read_only)")
    con.execute(f"set temp_directory = '{OUT / 'tmp'}'")
    print(json.dumps(build(con, "raw.raw_changes"), indent=2))


if __name__ == "__main__":
    main()
