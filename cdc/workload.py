"""The product writing to its database, and the operations that matter to the platform.

    uv run --group cdc python -m cdc.workload steady --rate 12 --seconds 630 --phase c1
    uv run --group cdc python -m cdc.workload script                  # deletes, plan changes, purge
    uv run --group cdc python -m cdc.workload marker                  # one no-op write to wait for

`steady` writes at the brief's event rate: one event insert a transaction (12 a second, the
rate baseline/ uses), a `users.last_seen_at` update in a transaction of its own at a sixth of
that (the column the publication leaves out), and now and then an ordinary user update (a new
name). Every write is appended to out/workload.jsonl with the table, operation, key and the
transaction id (low 32 bits, as pgoutput's Begin carries it), so loss can be checked after.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import signal
import time
from datetime import UTC, datetime
from pathlib import Path

import psycopg2

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
LOG = OUT / "workload.jsonl"
DSN = os.environ.get("CDC_DSN", "host=127.0.0.1 port=55442 user=postgres dbname=postgres")
XID = "(pg_current_xact_id()::text::bigint & 4294967295)"
USERS, ACCOUNTS = 60_000, 6_000
EVENT_TYPES = ["login", "view_dashboard", "view_dashboard", "create_report", "share_report", "export_csv"]

stop = False


class WriteLog:
    def __init__(self, phase: str, path: Path = LOG):
        path.parent.mkdir(exist_ok=True)
        self.phase, self.file = phase, open(path, "a", buffering=1)

    def write(self, kind: str, tbl: str, op: str, key: dict, xid: int, **extra) -> None:
        record = {"t": datetime.now(UTC).isoformat(), "phase": self.phase, "kind": kind,
                  "tbl": tbl, "op": op, "key": key, "xid": xid, **extra}  # fmt: skip
        self.file.write(json.dumps(record) + "\n")


def connect():
    conn = psycopg2.connect(DSN)
    conn.autocommit = True
    return conn


def steady(rate: float, seconds: float, log: WriteLog, seed: int = 1) -> dict:
    rng = random.Random(seed)
    cur = connect().cursor()
    start = time.monotonic()
    n = 0
    while not stop and time.monotonic() - start < seconds:
        time.sleep(max(0.0, start + n / rate - time.monotonic()))
        n += 1
        uid = rng.randint(1, USERS)
        cur.execute(
            "insert into events (account_id, user_id, event_type, platform, event_at, received_at)"
            f" values (%s, %s, %s, %s, now(), now()) returning event_id, {XID}",
            [1 + uid % ACCOUNTS, uid, rng.choice(EVENT_TYPES), rng.choice(["web", "web", "ios", "android"])],
        )
        event_id, xid = cur.fetchone()
        log.write("event", "events", "I", {"event_id": event_id}, xid)
        if n % 6 == 0:
            seen = rng.randint(1, USERS)
            cur.execute(f"update users set last_seen_at = now() where user_id = %s returning {XID}", [seen])
            if (row := cur.fetchone()) is not None:
                log.write("last_seen_only", "users", "U", {"user_id": seen}, row[0])
        if n % 120 == 0:
            who = rng.randint(1, USERS)
            cur.execute(
                f"update users set full_name = %s where user_id = %s returning {XID}",
                [f"User {who} v{n}", who],
            )
            if (row := cur.fetchone()) is not None:
                log.write("user_update", "users", "U", {"user_id": who}, row[0])
    return {"events": n, "seconds": round(time.monotonic() - start, 1)}


def commit_time(cur, xid: int) -> str:
    cur.execute("select pg_xact_commit_timestamp(%s::text::xid)", [xid])
    return cur.fetchone()[0].isoformat()


def marker(log: WriteLog) -> int:
    cur = connect().cursor()
    cur.execute(f"update plans set plan_name = plan_name where plan_id = 1 returning {XID}")
    xid = cur.fetchone()[0]
    log.write("marker", "plans", "U", {"plan_id": 1}, xid)
    return xid


def scripted(log: WriteLog, seed: int = 7) -> dict:
    """Delete users, delete an account, change plans, run the purge. Returns what was done,
    with each transaction's commit time as the primary recorded it."""
    rng = random.Random(seed)
    conn = connect()
    cur = conn.cursor()
    out: dict = {}
    account = rng.randint(1, ACCOUNTS)

    out["users_deleted"] = []
    for uid in rng.sample([u for u in range(1, USERS + 1) if 1 + u % ACCOUNTS != account], 20):
        cur.execute(f"delete from users where user_id = %s returning email, full_name, {XID}", [uid])
        if (row := cur.fetchone()) is None:
            continue
        email, name, xid = row
        log.write("script_user_delete", "users", "D", {"user_id": uid}, xid)
        out["users_deleted"].append({"user_id": uid, "xid": xid, "email": email, "full_name": name,
                                     "commit_ts": commit_time(cur, xid)})  # fmt: skip

    # An account cannot go while rows reference it. First as the product would try it:
    cur.execute("begin")
    try:
        cur.execute("delete from accounts where account_id = %s", [account])
        out["account_delete_direct"] = "succeeded"
    except psycopg2.errors.ForeignKeyViolation as e:
        out["account_delete_direct"] = {"sqlstate": e.pgcode, "message": e.pgerror.splitlines()[0],
                                        "detail": e.diag.message_detail}  # fmt: skip
    cur.execute("rollback")
    cur.execute("begin")
    cur.execute("delete from invoices where account_id = %s", [account])
    invoices = cur.rowcount
    cur.execute("delete from users where account_id = %s returning user_id, email, full_name", [account])
    account_users = cur.fetchall()
    cur.execute("delete from accounts where account_id = %s returning account_name, domain", [account])
    name, domain = cur.fetchone()
    cur.execute(f"select {XID}")
    xid = cur.fetchone()[0]
    cur.execute("commit")
    ts = commit_time(cur, xid)
    for uid, *_ in account_users:
        log.write("script_account_delete", "users", "D", {"user_id": uid}, xid)
    log.write("script_account_delete", "accounts", "D", {"account_id": account}, xid)
    out["account_deleted"] = {"account_id": account, "xid": xid, "commit_ts": ts, "account_name": name,
                              "domain": domain, "invoices_deleted_first": invoices,
                              "users_deleted_with_it": [{"user_id": u, "email": e, "full_name": f}
                                                        for u, e, f in account_users]}  # fmt: skip
    cur.execute("select count(*) from events where account_id = %s", [account])
    out["account_deleted"]["events_left_referencing_it"] = cur.fetchone()[0]

    out["plan_changes"] = []
    for acct in rng.sample([a for a in range(1, ACCOUNTS + 1) if a != account], 10):
        cur.execute("select plan_id from accounts where account_id = %s", [acct])
        old = cur.fetchone()[0]
        new = old % 4 + 1
        cur.execute(
            f"update accounts set plan_id = %s, updated_at = now() where account_id = %s returning {XID}",
            [new, acct],
        )
        xid = cur.fetchone()[0]
        log.write("script_plan_change", "accounts", "U", {"account_id": acct}, xid)
        out["plan_changes"].append({"account_id": acct, "old_plan": old, "new_plan": new, "xid": xid,
                                    "commit_ts": commit_time(cur, xid)})  # fmt: skip

    # The product's 90-day purge, of the oldest day of events, as one transaction.
    cur.execute("select (min(event_at) at time zone 'UTC')::date from events")
    day = cur.fetchone()[0]
    bounds = (
        "event_at >= (%s::date::timestamp at time zone 'UTC')"
        " and event_at < ((%s::date + 1)::timestamp at time zone 'UTC')"
    )
    cur.execute(f"select count(*) from events where {bounds}", [day, day])
    before = cur.fetchone()[0]
    cur.execute("begin")
    cur.execute("delete from events where event_at < ((%s::date + 1)::timestamp at time zone 'UTC')", [day])
    deleted = cur.rowcount
    cur.execute(f"select {XID}")
    xid = cur.fetchone()[0]
    cur.execute("commit")
    log.write("script_purge", "events", "D", {"day": str(day)}, xid, rows=deleted)
    out["purge"] = {"day": str(day), "rows_that_day_before": before, "rows_deleted": deleted, "xid": xid,
                    "commit_ts": commit_time(cur, xid)}  # fmt: skip
    return out


def main() -> None:
    global stop
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("what", choices=["steady", "script", "marker"])
    parser.add_argument("--rate", type=float, default=12.0, help="events a second (the brief's: 12)")
    parser.add_argument("--seconds", type=float, default=60)
    parser.add_argument("--phase", default="dev", help="label written to every log line")
    parser.add_argument("--result", help="write what was done to this JSON file")
    args = parser.parse_args()

    def on_term(*_):
        global stop
        stop = True

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    log = WriteLog(args.phase)
    result = {"steady": lambda: steady(args.rate, args.seconds, log),
              "script": lambda: scripted(log),
              "marker": lambda: {"xid": marker(log)}}[args.what]()  # fmt: skip
    if args.result:
        Path(args.result).write_text(json.dumps(result, indent=1, default=str))
    print(json.dumps(result, default=str)[:2000])


if __name__ == "__main__":
    main()
