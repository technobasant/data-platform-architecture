"""A small report runner: three BI-style reports, answered from the replica or from the platform.

    uv run --group cdc python -m cdc.reports run --as-of 2026-12-01T10:00:00+00:00 [--days 7]
    uv run --group cdc python -m cdc.reports set-reader platform      # the switch; or replica

Which side answers is one line in out/reports.json (`{"reader": "replica"}`, the default). That
is the whole of a reader's switch in the lab: C9 and C10 time the work around it. The replica
reader asks the physical streaming replica in compose.yml (and refuses a server that is not in
recovery); the platform reader asks staging in DuckDB. Every report takes an as-of time and a
window that ends there, and counts only events received up to it, so a window that closed before
the cutover has one answer on both sides while the product keeps writing.

  events_per_day_per_plan    events per day and plan name, plan as the account holds it now
  active_users_per_account   distinct users with an event in the window, top 25 accounts
  accounts_per_plan          accounts signed up by the as-of time, per plan
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import psycopg2

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
CONFIG = OUT / "reports.json"
STAGING = OUT / "staging.duckdb"
REPLICA_DSN = os.environ.get("CDC_REPLICA_DSN", "host=127.0.0.1 port=55443 user=postgres dbname=postgres")

PG = {
    "events_per_day_per_plan": """
        select (e.event_at at time zone 'UTC')::date as day, p.plan_name, count(*) as events
        from events e join accounts a on a.account_id = e.account_id join plans p on p.plan_id = a.plan_id
        where e.event_at >= %(since)s and e.received_at <= %(as_of)s group by 1, 2 order by 1, 2""",
    "active_users_per_account": """
        select e.account_id, count(distinct e.user_id) as active_users
        from events e join accounts a on a.account_id = e.account_id
        where e.event_at >= %(since)s and e.received_at <= %(as_of)s
        group by 1 order by 2 desc, 1 limit 25""",
    "accounts_per_plan": """
        select p.plan_name, count(*) as accounts
        from accounts a join plans p on p.plan_id = a.plan_id
        where a.signup_at <= %(as_of)s group by 1 order by 1""",
}
DUCK = {
    "events_per_day_per_plan": """
        select e.event_day as day, p.plan_name, count(*) as events
        from stg_events e join stg_accounts a on a.account_id = e.account_id and a.is_current
        join stg_plans p on p.plan_id = a.plan_id
        where e.event_at >= $since and e.received_at <= $as_of group by 1, 2 order by 1, 2""",
    "active_users_per_account": """
        select e.account_id, count(distinct e.user_id) as active_users
        from stg_events e join stg_accounts a on a.account_id = e.account_id and a.is_current
        where e.event_at >= $since and e.received_at <= $as_of
        group by 1 order by 2 desc, 1 limit 25""",
    "accounts_per_plan": """
        select p.plan_name, count(*) as accounts
        from stg_accounts a join stg_plans p on p.plan_id = a.plan_id
        where a.is_current and a.signup_at <= $as_of group by 1 order by 1""",
}


def get_reader() -> str:
    try:
        return json.loads(CONFIG.read_text())["reader"]
    except (FileNotFoundError, KeyError, ValueError):
        return "replica"


def set_reader(reader: str) -> None:
    if reader not in ("replica", "platform"):
        raise SystemExit("reader is replica or platform")
    OUT.mkdir(exist_ok=True)
    CONFIG.write_text(json.dumps({"reader": reader}))


def normal(rows) -> list[list[str]]:
    return [[str(v) for v in row] for row in rows]


def run(as_of: datetime, days: int = 7, reader: str | None = None) -> dict:
    """Run the three reports on the configured reader (or `reader`); say who answered."""
    reader = reader or get_reader()
    params = {"as_of": as_of, "since": as_of - timedelta(days=days)}
    answers: dict[str, list[list[str]]] = {}
    seconds: dict[str, float] = {}
    started = time.time()
    if reader == "replica":
        conn = psycopg2.connect(REPLICA_DSN)
        conn.set_session(readonly=True, autocommit=True)
        cur = conn.cursor()
        cur.execute("select pg_is_in_recovery(), inet_server_port(), pg_last_wal_replay_lsn()::text")
        in_recovery, port, replay = cur.fetchone()
        if not in_recovery:
            raise SystemExit("the replica reader reached a server that is not a standby")
        server = {"kind": "physical standby", "port": port, "replay_lsn": replay}
        for name, sql in PG.items():
            t = time.time()
            cur.execute(sql, params)
            answers[name] = normal(cur.fetchall())
            seconds[name] = round(time.time() - t, 2)
        conn.close()
    elif reader == "platform":
        con = duckdb.connect(str(STAGING), read_only=True)
        con.execute("set TimeZone = 'UTC'")
        built = datetime.fromtimestamp(STAGING.stat().st_mtime, UTC).isoformat()
        server = {"kind": "staging in DuckDB", "file": STAGING.name, "file_modified": built}
        for name, sql in DUCK.items():
            t = time.time()
            used = {k: v for k, v in params.items() if f"${k}" in sql}  # DuckDB refuses unused names
            answers[name] = normal(con.execute(sql, used).fetchall())
            seconds[name] = round(time.time() - t, 2)
        con.close()
    else:
        raise SystemExit("reader is replica or platform")
    digests = {n: hashlib.md5(json.dumps(a).encode()).hexdigest() for n, a in answers.items()}
    return {"answered_from": reader, "server": server, "as_of": as_of.isoformat(), "days": days,
            "digests": digests, "rows": {n: len(a) for n, a in answers.items()},
            "report_seconds": seconds, "seconds": round(time.time() - started, 2),
            "answers": answers}  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--as-of", required=True)
    r.add_argument("--days", type=int, default=7)
    r.add_argument("--answers", action="store_true", help="print the answers, not only their digests")
    s = sub.add_parser("set-reader")
    s.add_argument("reader", choices=["replica", "platform"])
    args = parser.parse_args()
    if args.cmd == "set-reader":
        set_reader(args.reader)
        print(json.dumps({"reader": args.reader}))
        return
    result = run(datetime.fromisoformat(args.as_of).astimezone(UTC), args.days)
    if not args.answers:
        result.pop("answers")
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
