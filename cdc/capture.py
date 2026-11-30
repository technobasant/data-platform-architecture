"""Stand-in for the managed CDC service (0002): reads the product database's logical
replication stream and writes every change to an append-only table in DuckDB.

    uv run --group cdc python -m cdc.capture

First start: creates the slot `platform_slot` over the replication protocol with an exported
snapshot, copies the four published tables (published columns only) under that snapshot
while the replication connection stays open, then streams from the slot's consistent point.
Later starts resume from the slot's confirmed position.

Delivery is at least once. A batch of transactions is written to DuckDB and committed there;
only then is its end position confirmed to Postgres (every --confirm-interval seconds), so a
crash between the two repeats changes in `raw_changes` and never loses one. A change is
identified by (commit_lsn, seq_in_txn); staging removes the repeats.

`captured_at` is the host's clock moved onto the primary's clock by the offset measured
against `clock_timestamp()` on the primary, so `captured_at - commit_ts` is not distorted by
the Docker VM's clock. SIGTERM stops cleanly (flush, confirm); SIGKILL is the crash test.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import select
import signal
import time
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import psycopg2
from psycopg2.extras import LogicalReplicationConnection

from cdc import contract_check, pgoutput

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
RAW = OUT / "raw.duckdb"
STATUS = OUT / "capture.status.json"
DSN = os.environ.get("CDC_DSN", "host=127.0.0.1 port=55442 user=postgres dbname=postgres")
SLOT, PUBLICATION = "platform_slot", "platform"
TABLES = ["accounts", "users", "plans", "events"]

SCHEMA = (
    """
create table if not exists raw_changes (
    commit_lsn bigint, xid bigint, seq_in_txn bigint, commit_ts timestamptz,
    captured_at timestamptz, tbl varchar, op varchar, key json, "row" json);
create table if not exists capture_log (ts timestamptz, event varchar, detail varchar);
create table if not exists capture_state (k varchar primary key, v varchar);
"""
    + contract_check.SCHEMA
)

stop = False


def log(con, event: str, **detail) -> None:
    con.execute("insert into capture_log values (now(), ?, ?)", [event, json.dumps(detail)])
    print(event, detail, flush=True)


def insert_rows(con, rows: list[tuple], chunk: int = 1000) -> None:
    for i in range(0, len(rows), chunk):
        part = rows[i : i + chunk]
        sql = "insert into raw_changes values " + ",".join(["(?,?,?,?,?,?,?,?,?)"] * len(part))
        con.execute(sql, [v for row in part for v in row])


def clock_offset(ctl) -> float:
    """Seconds to add to the host clock to get the primary's clock (smallest round trip of 9)."""
    best = None
    for _ in range(9):
        t0 = time.time()
        with ctl.cursor() as c:
            c.execute("select extract(epoch from clock_timestamp())")
            server = float(c.fetchone()[0])
        t1 = time.time()
        sample = (t1 - t0, server - (t0 + t1) / 2)
        best = min(best, sample) if best else sample
    return best[1]


def write_status(state: str, **extra) -> None:
    tmp = STATUS.with_suffix(".tmp")
    tmp.write_text(json.dumps({"state": state, "updated": time.time(), **extra}))
    os.replace(tmp, STATUS)


def slot_exists(ctl) -> bool:
    with ctl.cursor() as c:
        c.execute("select 1 from pg_replication_slots where slot_name = %s", [SLOT])
        return c.fetchone() is not None


def drop_slot(cur) -> None:
    for _ in range(30):  # a crashed capture's walsender can take a moment to notice
        try:
            cur.drop_replication_slot(SLOT)
            return
        except psycopg2.Error:
            time.sleep(1)
    raise SystemExit("could not drop the slot")


def published_columns(sc, table: str) -> tuple[list[tuple[str, int]], list[str]]:
    sc.execute(
        """select a.attname, a.atttypid from pg_publication_tables p
             join pg_class c on c.relname = p.tablename and c.relnamespace = p.schemaname::regnamespace
             join pg_attribute a on a.attrelid = c.oid and a.attname = any (p.attnames)
            where p.pubname = %s and p.tablename = %s order by a.attnum""",
        [PUBLICATION, table],
    )
    cols = sc.fetchall()
    sc.execute(
        """select a.attname from pg_index i
             join pg_attribute a on a.attrelid = i.indrelid and a.attnum = any (i.indkey)
            where i.indrelid = %s::regclass and i.indisprimary order by a.attnum""",
        [f"public.{table}"],
    )
    return cols, [r[0] for r in sc.fetchall()]


def initial_copy(con, cur, op: str = "S") -> int:
    """Create the slot with an exported snapshot and copy the tables under it. The replication
    connection must not run another command until the copy is done, or the snapshot goes.
    `op` marks the copied rows: 'S' for the first snapshot, 'R' for a re-snapshot after the slot
    was lost; staging reconciles 'R' rows against what it already holds."""
    log(con, "snapshot_start", op=op)
    if op == "R":  # until resnapshot_done, a restart must copy every table again (see main)
        con.execute("insert or replace into capture_state values ('resnapshot_pending', '')")
    cur.execute(f"CREATE_REPLICATION_SLOT {SLOT} LOGICAL pgoutput (SNAPSHOT 'export')")
    _slot, consistent_point, snapshot_name, _plugin = cur.fetchone()
    lsn = pgoutput.parse_lsn(consistent_point)
    if op == "R":
        con.execute(
            "insert or replace into capture_state values ('resnapshot_pending', ?)", [consistent_point]
        )
    src = psycopg2.connect(DSN)
    src.autocommit = True
    sc = src.cursor()
    sc.execute("begin isolation level repeatable read read only")
    sc.execute(f"set transaction snapshot '{snapshot_name}'")
    sc.execute("select clock_timestamp()")
    taken_at = sc.fetchone()[0]
    seq = 0
    published: dict[str, list[str]] = {}
    for table in TABLES:
        started = time.time()
        cols, keys = published_columns(sc, table)
        published[table] = [n for n, _ in cols]
        names = ", ".join(f'"{n}"' for n, _ in cols)
        path = OUT / f"snapshot-{table}.csv"
        with open(path, "w") as f:
            sc.copy_expert(
                f"copy (select {names} from public.{table}) to stdout with (format csv, header true)", f
            )
        types = ", ".join(
            f"'{n}': '{'BIGINT' if oid in pgoutput.INT_OIDS else 'VARCHAR'}'" for n, oid in cols
        )
        row_obj = ", ".join(f"'{n}', \"{n}\"" for n, _ in cols)
        key_obj = ", ".join(f"'{k}', \"{k}\"" for k in keys)
        con.execute("begin")
        con.execute(
            f"""insert into raw_changes
                select ?, 0, ? + row_number() over (), ?, ?, ?, ?,
                       json_object({key_obj}), json_object({row_obj})
                from read_csv('{path}', header = true, delim = ',', quote = '"', escape = '"',
                              auto_detect = false, columns = {{{types}}})""",
            [lsn, seq, taken_at, taken_at, table, op],
        )
        copied = con.execute(
            "select count(*) from raw_changes where tbl = ? and op = ? and commit_lsn = ?", [table, op, lsn]
        ).fetchone()[0]
        con.execute("commit")
        sc.execute(f"select count(*) from public.{table}")
        expected = sc.fetchone()[0]
        if copied != expected:
            raise SystemExit(f"{table}: copied {copied}, source has {expected} under the snapshot")
        seq += copied
        path.unlink()
        log(con, "snapshot_table", table=table, rows=copied, columns=[n for n, _ in cols],
            seconds=round(time.time() - started, 1))  # fmt: skip
    sc.execute("commit")
    src.close()
    if op == "S":  # the columns the stream carries from here: the contract check compares against them
        con.execute("insert or replace into capture_state values ('published', ?)", [json.dumps(published)])
    state = "snapshot_done" if op == "S" else "resnapshot_done"
    con.execute("insert or replace into capture_state values (?, ?)", [state, consistent_point])
    con.execute("delete from capture_state where k = 'resnapshot_pending'")
    log(con, state, consistent_point=consistent_point, rows=seq, taken_at=taken_at.isoformat())
    return lsn


def stream(con, cur, ctl, flush_interval: float, confirm_interval: float) -> None:
    row = con.execute("select v from capture_state where k = 'published'").fetchone()
    carried = json.loads(row[0]) if row else {}
    offset, offset_at = clock_offset(ctl), time.monotonic()
    log(con, "clock_offset", seconds=round(offset, 4))
    watch = contract_check.Watch(con, ctl, carried, offset)
    log(con, "contract_tool_ready", seconds=contract_check.warm())
    decoder = pgoutput.Decoder(on_relation=watch.on_relation)
    buf: list[pgoutput.Transaction] = []
    buf_since = 0.0
    confirmed = sent = 0
    recent_xids: collections.deque = collections.deque(maxlen=1000)
    rows_flushed = 0
    last_confirm = last_status = time.monotonic()

    def flush() -> None:
        nonlocal buf, confirmed, rows_flushed
        captured = datetime.fromtimestamp(time.time() + offset, UTC)
        rows = [
            (
                t.commit_lsn,
                t.xid,
                c.seq,
                t.commit_ts,
                captured,
                c.tbl,
                c.op,
                json.dumps(c.key),
                json.dumps(c.row),
            )
            for t in buf
            for c in t.changes
        ]
        con.execute("begin")
        insert_rows(con, rows)
        con.execute("commit")
        # Only now may the position move: the changes are durable in raw.
        confirmed = buf[-1].end_lsn
        recent_xids.extend(t.xid for t in buf)
        rows_flushed += len(rows)
        buf = []

    cur.start_replication(
        slot_name=SLOT, decode=False, options={"proto_version": "1", "publication_names": PUBLICATION}
    )
    log(con, "stream_start")
    while not stop:
        msg = cur.read_message()
        if msg is not None:
            txn = decoder.feed(msg.payload)
            if txn is not None:
                for d in watch.commit(txn):  # the decision is durable before the change is
                    log(con, "contract_decision", tbl=d["tbl"], verdict=d["verdict"], breaking=d["breaking"],
                        decided_at=d["decided_at"].isoformat(), first_dml_commit_lsn=txn.commit_lsn,
                        changes=d["breaking_changes"][:5])  # fmt: skip
                if not buf:
                    buf_since = time.monotonic()
                buf.append(txn)
        now = time.monotonic()
        if buf and (now - buf_since >= flush_interval or sum(len(t.changes) for t in buf) >= 100_000):
            flush()
        if confirmed > sent and now - last_confirm >= confirm_interval:
            cur.send_feedback(write_lsn=confirmed, flush_lsn=confirmed, apply_lsn=confirmed, force=True)
            sent, last_confirm = confirmed, now
        if now - offset_at >= 60:
            offset, offset_at = clock_offset(ctl), now
            watch.offset = offset
            log(con, "clock_offset", seconds=round(offset, 4))
        if now - last_status >= 1:
            write_status("streaming", flushed_lsn=pgoutput.format_lsn(confirmed), rows_flushed=rows_flushed,
                         recent_xids=list(recent_xids), decisions=watch.recent)  # fmt: skip
            last_status = now
        if msg is None:
            select.select([cur], [], [], 0.2)
    if buf:
        flush()
    if confirmed > sent:
        cur.send_feedback(write_lsn=confirmed, flush_lsn=confirmed, apply_lsn=confirmed, force=True)
    write_status("stopped", flushed_lsn=pgoutput.format_lsn(confirmed), rows_flushed=rows_flushed,
                 recent_xids=list(recent_xids))  # fmt: skip
    log(con, "stopped", flushed_lsn=pgoutput.format_lsn(confirmed), rows_flushed=rows_flushed)


def main() -> None:
    global stop
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--flush-interval", type=float, default=1.0, help="seconds between raw commits")
    parser.add_argument("--confirm-interval", type=float, default=5.0, help="seconds between confirmations")
    parser.add_argument(
        "--resnapshot", action="store_true", help="slot lost: create it again, copy the tables as 'R' rows"
    )
    args = parser.parse_args()
    OUT.mkdir(exist_ok=True)

    def on_term(*_):
        global stop
        stop = True

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)

    con = duckdb.connect(str(RAW))
    con.execute(SCHEMA)
    con.execute("set TimeZone = 'UTC'")
    ctl = psycopg2.connect(DSN)
    ctl.autocommit = True
    repl = psycopg2.connect(DSN, connection_factory=LogicalReplicationConnection)
    cur = repl.cursor()
    log(con, "start", pid=os.getpid())
    done = con.execute("select v from capture_state where k = 'snapshot_done'").fetchone()
    exists = slot_exists(ctl)
    if not done:
        write_status("snapshot")
        if exists:  # a snapshot that did not finish: start over
            drop_slot(cur)
        con.execute("delete from raw_changes")
        initial_copy(con, cur)
    else:
        pending = con.execute("select v from capture_state where k = 'resnapshot_pending'").fetchone()
        if pending:  # a re-snapshot that did not finish: its slot and partial copy go, and it starts over
            write_status("snapshot")
            if exists:
                drop_slot(cur)
            if pending[0]:
                con.execute("delete from raw_changes where op = 'R' and commit_lsn = ?",
                            [pgoutput.parse_lsn(pending[0])])  # fmt: skip
            initial_copy(con, cur, op="R")
        elif not exists:
            if not args.resnapshot:
                raise SystemExit("the slot is gone: start with --resnapshot to recreate it and copy again")
            write_status("snapshot")
            initial_copy(con, cur, op="R")
    stream(con, cur, ctl, args.flush_interval, args.confirm_interval)


if __name__ == "__main__":
    main()
