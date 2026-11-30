"""The reconciliation suite (docs/08-migration.md): staging against the source, both sides.

    uv run --group cdc python -m cdc.reconcile                 # after cdc.staging, capture stopped
    uv run --group cdc python -m cdc.reconcile --as-of 2026-12-01T10:00:00+00:00
    uv run --group cdc python -m cdc.reconcile --export        # write the Stripe export and stop

Three checks, timed one by one and as a whole:

  rows        current rows per table (the current version for the Type 2 tables) equal; events
              equal once the days the source has purged are set aside
  events/day  events per day for the last 90 days equal on every day the source has not
              purged; purged days (the source has none, staging has rows) are listed apart
  invoices    totals per month equal to the cent. Invoices are not captured: they reach the
              platform as Stripe's monthly export. The stand-in is one Parquet file written from
              the source's invoices (--export, once, before the platform is built); the suite
              writes it again from the source just before the comparison (the product deletes the
              invoices of a deleted account; Stripe would still hold them), loads it into DuckDB
              and compares it with the source as it is now.

With --as-of the source keeps being written to: events are counted up to that time on both
sides (`received_at <= as-of`) and the table digests, which cannot hold under writes, are left out.
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import psycopg2

from cdc import workload

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
STAGING = OUT / "staging.duckdb"
EXPORT = OUT / "stripe-invoices.parquet"
DSN = workload.DSN
DIGEST_COLS = {
    "users": "user_id, account_id, email, full_name, role",
    "accounts": "account_id, account_name, domain, industry, country, plan_id, status",
    "plans": "plan_id, plan_name, monthly_price_usd",
}
STAGED = {"users": "stg_users where is_current", "accounts": "stg_accounts where is_current",
          "plans": "stg_plans"}  # fmt: skip


def src(sql: str, *params):
    conn = psycopg2.connect(DSN)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(sql, params or None)
        rows = cur.fetchall()
    conn.close()
    return rows


def export_invoices(path: Path = EXPORT) -> dict:
    """The monthly Stripe export, as a stand-in: the source's invoices as one Parquet file."""
    started = time.time()
    OUT.mkdir(exist_ok=True)
    csv = path.with_suffix(".csv")
    conn = psycopg2.connect(DSN)
    with conn.cursor() as cur, open(csv, "w") as f:
        cur.copy_expert(
            "copy (select invoice_id, account_id, invoiced_at, amount_usd from invoices order by 1)"
            " to stdout with (format csv, header true)",
            f,
        )
    conn.close()
    con = duckdb.connect()
    con.execute("set TimeZone = 'UTC'")
    con.execute(
        f"""copy (select * from read_csv('{csv}', header = true, auto_detect = false, columns = {{
            'invoice_id': 'BIGINT', 'account_id': 'BIGINT', 'invoiced_at': 'TIMESTAMPTZ',
            'amount_usd': 'DECIMAL(10,2)'}})) to '{path}' (format parquet)"""
    )
    rows = con.execute(f"select count(*) from read_parquet('{path}')").fetchone()[0]
    csv.unlink()
    return {"rows": rows, "bytes": path.stat().st_size, "seconds": round(time.time() - started, 1)}


def part(fn):
    started = time.time()
    out = fn()
    out["seconds"] = round(time.time() - started, 2)
    return out


def rows_check(stg, as_of, exact: bool, purged_rows: int) -> dict:
    tables = {}
    for table, staged in STAGED.items():
        s, t = (
            src(f"select count(*) from {table}")[0][0],
            stg.execute(f"select count(*) from {staged}").fetchone()[0],
        )
        tables[table] = {"source": s, "staging": t, "equal": s == t}
        if exact:
            cols = DIGEST_COLS[table]
            agg = f"select md5(string_agg(concat_ws('|', {cols}), ',' order by {cols.split(',')[0]})) from "
            sd = src(agg + table)[0][0]
            td = stg.execute(agg + staged).fetchone()[0]
            tables[table]["content_equal"] = sd == td
    cut, args = ("where received_at <= %s", [as_of]) if as_of else ("", [])
    s = src(f"select count(*) from events {cut}", *args)[0][0]
    t = stg.execute(f"select count(*) from stg_events {cut.replace('%s', '?')}", args).fetchone()[0]
    tables["events"] = {"source": s, "staging": t, "purged_rows_in_staging": purged_rows,
                        "equal": t == s + purged_rows}  # fmt: skip
    return {"tables": tables,
            "equal": all(v["equal"] and v.get("content_equal", True) for v in tables.values())}  # fmt: skip


def day_counts(stg, as_of):
    cut, args = ("and received_at <= %s", [as_of]) if as_of else ("", [])
    s = {
        d: n
        for d, n in src(
            f"select (event_at at time zone 'UTC')::date, count(*) from events where true {cut} group by 1",
            *args,
        )
    }
    t = dict(
        stg.execute(
            f"select event_day, count(*) from stg_events where true {cut.replace('%s', '?')} group by 1", args
        ).fetchall()
    )
    return s, t


def events_per_day(src_days: dict, stg_days: dict, last: date) -> dict:
    first = last - timedelta(days=89)
    # Only a day older than the window can have been purged; inside it, rows staging has and the
    # source does not are a mismatch, not a purge.
    purged = sorted(d for d in stg_days if d < first and src_days.get(d, 0) == 0)
    window = [first + timedelta(days=i) for i in range(90)]
    bad = [{"day": str(d), "source": src_days.get(d, 0), "staging": stg_days.get(d, 0)}
           for d in window if d not in purged and src_days.get(d, 0) != stg_days.get(d, 0)]  # fmt: skip
    return {
        "window": [str(first), str(last)],
        "days_compared": sum(1 for d in window if d not in purged and (d in src_days or d in stg_days)),
        "days_equal": sum(
            1
            for d in window
            if d not in purged
            and src_days.get(d, 0) == stg_days.get(d, 0)
            and (d in src_days or d in stg_days)
        ),  # fmt: skip
        "mismatched": bad[:5],
        "mismatched_count": len(bad),
        "purged_days": [{"day": str(d), "staging_rows": stg_days[d]} for d in purged],
        "equal": not bad,
    }


def invoices(stg, perturb: str | None, refresh: bool = True) -> dict:
    exported = export_invoices() if refresh else None
    stg.execute(f"create or replace table stg_invoices as select * from read_parquet('{EXPORT}')")
    if perturb:
        stg.execute(perturb)
    s = {
        m: (n, total)
        for m, n, total in src(
            "select to_char(invoiced_at at time zone 'UTC', 'YYYY-MM'), count(*), sum(amount_usd)"
            " from invoices group by 1"
        )
    }
    t = {
        m: (n, total)
        for m, n, total in stg.execute(
            "select strftime(invoiced_at, '%Y-%m'), count(*), sum(amount_usd) from stg_invoices group by 1"
        ).fetchall()
    }
    bad = [{"month": m, "source": [s.get(m, (0, 0))[0], str(s.get(m, (0, 0))[1])],
            "staging": [t.get(m, (0, 0))[0], str(t.get(m, (0, 0))[1])]}
           for m in sorted(set(s) | set(t)) if s.get(m) != t.get(m)]  # fmt: skip
    return {"export": exported, "months_compared": len(set(s) | set(t)),
            "mismatched": bad[:5], "mismatched_count": len(bad),
            "grand_total_source": str(sum(v[1] for v in s.values())),
            "grand_total_staging": str(sum(v[1] for v in t.values())),
            "equal": not bad}  # fmt: skip


def suite(stg, as_of: datetime | None = None, perturb: str | None = None, refresh: bool = True) -> dict:
    """Run the three checks against the staging connection `stg`; nothing is written to the source."""
    started = time.time()
    stg.execute("set TimeZone = 'UTC'")
    last = src("select (coalesce(%s, clock_timestamp()) at time zone 'UTC')::date", as_of)[0][0]
    days = {}

    def per_day():
        s, t = day_counts(stg, as_of)
        days.update(src=s, stg=t)
        return events_per_day(s, t, last)

    events = part(per_day)
    purged_rows = sum(p["staging_rows"] for p in events["purged_days"])
    rows = part(lambda: rows_check(stg, as_of, as_of is None, purged_rows))
    inv = part(lambda: invoices(stg, perturb, refresh))
    return {
        "as_of": as_of.isoformat() if as_of else None,
        "rows": rows,
        "events_per_day": events,
        "invoices": inv,
        "seconds": round(time.time() - started, 2),
        "all_green": rows["equal"] and events["equal"] and inv["equal"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--as-of", help="ISO time; count events up to it on both sides")
    parser.add_argument("--export", action="store_true", help="write the Stripe export stand-in and stop")
    args = parser.parse_args()
    if args.export:
        print(json.dumps(export_invoices()))
        return
    as_of = datetime.fromisoformat(args.as_of).astimezone(UTC) if args.as_of else None
    print(json.dumps(suite(duckdb.connect(str(STAGING)), as_of), indent=1, default=str))


if __name__ == "__main__":
    main()
