"""Run the CDC slice's stage 1 and write results/cdc-stage1.json (criteria C1-C5 and C12).

    uv run --group cdc python -m cdc.run                 # every phase, about 45 minutes
    uv run --group cdc python -m cdc.run --quick         # the same, with short windows (rehearsal);
                                                         # writes out/cdc-stage1-quick.json instead
    uv run --group cdc python -m cdc.run setup c1        # named phases only

Phases, in order (each leaves what the next needs in out/):
  load    recreate the dpa-cdc database from baseline/ (volume dropped; about a minute) and publish
  setup   reset out/, drop the slot, start capture (slot, snapshot, stream)
  c1      steady writes at 12 events a second for 10.5 minutes: lag per change
  c2      steady writes; SIGKILL capture mid-stream and restart it; drain; stage; compare with source
  c4c5    scripted operations (user and account deletes, plan changes, the purge) under steady writes
  c12     capture stopped, steady writes for 10.5 minutes, retained WAL sampled every 30 s; then
          capture restarted and drained, staged and compared again
  report  read raw and assemble the results file (C1, C3 from raw)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import psycopg2

from cdc import staging, workload

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT = HERE / "out"
RAW, STAGING, STATUS, PID = (
    OUT / "raw.duckdb",
    OUT / "staging.duckdb",
    OUT / "capture.status.json",
    OUT / "capture.pid",
)
RESULT = ROOT / "results" / "cdc-stage1.json"
QUICK_RESULT = OUT / "cdc-stage1-quick.json"  # a rehearsal never overwrites the tracked result
DSN = workload.DSN
SLOT = "platform_slot"
RATE = 12  # events a second: the brief's rate as baseline/ uses it (docs/02-current-state.md)
TABLES = ["accounts", "users", "plans", "events"]
PHASES = ["load", "setup", "c1", "c2", "c4c5", "c12", "report"]
_proc: subprocess.Popen | None = None


def q(sql: str, *params):
    conn = psycopg2.connect(DSN)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(sql, params or None)
        rows = cur.fetchall() if cur.description else []
    conn.close()
    return rows


def now() -> str:
    return datetime.now(UTC).isoformat()


# ---- processes -------------------------------------------------------------------------------


def capture_pid() -> int | None:
    if _proc is not None:
        return _proc.pid if _proc.poll() is None else None
    try:
        pid = int(PID.read_text())
        os.kill(pid, 0)
        return pid
    except (FileNotFoundError, ValueError, ProcessLookupError):
        return None


def status() -> dict:
    try:
        return json.loads(STATUS.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def capture_start(timeout: int = 1800, args: tuple = ()) -> float:
    """Start capture and wait until it streams; returns the seconds that took."""
    global _proc
    if capture_pid():
        return 0.0
    STATUS.unlink(missing_ok=True)
    started = time.time()
    _proc = subprocess.Popen([sys.executable, "-m", "cdc.capture", *args], cwd=ROOT, stdout=open(OUT / "capture.log", "a"),
                             stderr=subprocess.STDOUT, start_new_session=True)  # fmt: skip
    PID.write_text(str(_proc.pid))
    while time.time() - started < timeout:
        if _proc.poll() is not None:
            raise SystemExit("capture exited while starting; see out/capture.log")
        s = status()
        if s.get("state") == "streaming" and time.time() - s["updated"] < 5:
            return time.time() - started
        time.sleep(1)
    raise SystemExit("capture did not reach streaming")


def capture_stop(sig=signal.SIGTERM, timeout: int = 600) -> None:
    global _proc
    pid = capture_pid()
    if pid is None:
        return
    os.kill(pid, sig)
    deadline = time.time() + timeout
    while capture_pid() and time.time() < deadline:
        time.sleep(0.5)
    if _proc is not None:
        _proc.wait(timeout=30)
        _proc = None
    PID.unlink(missing_ok=True)


def wait_drained(xid: int, timeout: int = 900) -> float:
    """Wait until capture has committed the change with this transaction id to raw."""
    started = time.time()
    while time.time() - started < timeout:
        s = status()
        if (
            s.get("state") == "streaming"
            and time.time() - s["updated"] < 5
            and xid in s.get("recent_xids", [])
        ):
            return time.time() - started
        time.sleep(0.5)
    raise SystemExit(f"capture did not drain transaction {xid}")


def steady(seconds: float, phase: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "cdc.workload", "steady", "--rate", str(RATE), "--seconds", str(seconds),
                             "--phase", phase], cwd=ROOT, stdout=subprocess.DEVNULL)  # fmt: skip


def drain(phase: str) -> float:
    return wait_drained(workload.marker(workload.WriteLog(phase)))


# ---- staging and comparison ------------------------------------------------------------------


def load_log(con) -> int:
    rows = [json.loads(line) for line in workload.LOG.read_text().splitlines()]
    flat = [
        (r["phase"], r["kind"], r["tbl"], r["op"], json.dumps(r["key"]), r["xid"], r.get("rows"))
        for r in rows
    ]
    con.execute(
        "create or replace table wl (phase varchar, kind varchar, tbl varchar, op varchar, key varchar, xid bigint, n bigint)"
    )
    for i in range(0, len(flat), 2000):
        part = flat[i : i + 2000]
        con.execute(
            "insert into wl values " + ",".join(["(?,?,?,?,?,?,?)"] * len(part)), [v for r in part for v in r]
        )
    return len(flat)


def stage():
    """Build staging from raw (capture stopped); returns (connection, stats)."""
    STAGING.unlink(missing_ok=True)
    con = duckdb.connect(str(STAGING))
    con.execute(f"attach '{RAW}' as raw (read_only)")
    stats = staging.build(con, "raw.raw_changes")
    load_log(con)
    return con, stats


def digest(con, sql: str):
    return con.execute(sql).fetchone()[0]


def compare(con, purge: dict | None) -> dict:
    """Staging against the source, table by table. `purge` holds the purged day and its row count."""
    out: dict = {"tables": {}}
    src_users = q(
        "select md5(string_agg(concat_ws('|', user_id, account_id, email, full_name, role), ',' order by user_id)) from users"
    )[0][0]
    src_accounts = q(
        "select md5(string_agg(concat_ws('|', account_id, account_name, domain, industry, country, plan_id, status), ',' order by account_id)) from accounts"
    )[0][0]
    src_plans = q(
        "select md5(string_agg(concat_ws('|', plan_id, plan_name, monthly_price_usd), ',' order by plan_id)) from plans"
    )[0][0]
    stg_users = digest(
        con,
        "select md5(string_agg(concat_ws('|', user_id, account_id, email, full_name, role), ',' order by user_id)) from stg_users where is_current",
    )
    stg_accounts = digest(
        con,
        "select md5(string_agg(concat_ws('|', account_id, account_name, domain, industry, country, plan_id, status), ',' order by account_id)) from stg_accounts where is_current",
    )
    stg_plans = digest(
        con,
        "select md5(string_agg(concat_ws('|', plan_id, plan_name, monthly_price_usd), ',' order by plan_id)) from stg_plans",
    )
    for table, stg_sql, src_digest, stg_digest in (
        ("accounts", "select count(*) from stg_accounts where is_current", src_accounts, stg_accounts),
        ("users", "select count(*) from stg_users where is_current", src_users, stg_users),
        ("plans", "select count(*) from stg_plans", src_plans, stg_plans),
    ):
        s, t = q(f"select count(*) from {table}")[0][0], digest(con, stg_sql)
        out["tables"][table] = {
            "source": s,
            "staging": t,
            "equal": s == t,
            "content_digest_equal": src_digest == stg_digest,
        }
    src_days = {
        str(d): (n, ids)
        for d, n, ids in q(
            "select (event_at at time zone 'UTC')::date, count(*), sum(event_id) from events group by 1"
        )
    }
    stg_days = {
        str(d): (n, ids)
        for d, n, ids in con.execute(
            "select event_day, count(*), sum(event_id) from stg_events group by 1"
        ).fetchall()
    }
    purged_day = purge["day"] if purge else None
    bad = []
    for day in sorted(set(src_days) | set(stg_days)):
        if day == purged_day:
            ok = stg_days.get(day, (0,))[0] == purge["rows_that_day_before"] and day not in src_days
        else:
            ok = src_days.get(day) is not None and src_days.get(day) == stg_days.get(day)
        if not ok:
            bad.append({"day": day, "source": src_days.get(day), "staging": stg_days.get(day)})
    src_total = sum(n for n, _ in src_days.values())
    stg_total = sum(n for n, _ in stg_days.values())
    expected = src_total + (purge["rows_deleted"] if purge else 0)
    out["tables"]["events"] = {
        "source": src_total,
        "staging": stg_total,
        "expected_staging": expected,
        "equal": stg_total == expected,
    }
    out["events_days_compared"] = len(set(src_days) | set(stg_days))
    out["events_days_mismatched"] = bad[:5]
    out["events_days_mismatched_count"] = len(bad)
    out["state_equal"] = (all(t["equal"] for t in out["tables"].values())
                          and all(t.get("content_digest_equal", True) for t in out["tables"].values())
                          and not bad)  # fmt: skip
    return out


def staging_duplicates(con) -> dict:
    d = {
        "events": con.execute("select count(*) - count(distinct event_id) from stg_events").fetchone()[0],
        "users_versions": con.execute(
            "select count(*) - count(distinct (user_id, valid_from)) from stg_users"
        ).fetchone()[0],
        "users_current_rows_beyond_one": con.execute(
            "select count(*) - count(distinct user_id) from stg_users where is_current"
        ).fetchone()[0],
        "accounts_versions": con.execute(
            "select count(*) - count(distinct (account_id, valid_from)) from stg_accounts"
        ).fetchone()[0],
        "accounts_current_rows_beyond_one": con.execute(
            "select count(*) - count(distinct account_id) from stg_accounts where is_current"
        ).fetchone()[0],
        "plans": con.execute("select count(*) - count(distinct plan_id) from stg_plans").fetchone()[0],
    }
    d["total"] = sum(d.values())
    return d


def loss_check(con) -> dict:
    missing = con.execute("""select count(*) from wl where kind <> 'script_purge' and not exists (
        select 1 from raw_unique r where r.xid = wl.xid and r.tbl = wl.tbl and r.op = wl.op and cast(r.key as varchar) = wl.key)""").fetchone()[
        0
    ]
    logged = con.execute("select count(*) from wl where kind <> 'script_purge'").fetchone()[0]
    purge_xids = [r[0] for r in con.execute("select xid from wl where kind = 'script_purge'").fetchall()]
    unexplained = con.execute(
        """select count(*) from raw_unique r where not exists (select 1 from wl where wl.xid = r.xid)"""
    ).fetchone()[0]
    return {"writes_logged": logged, "writes_missing_from_raw": missing,
            "raw_rows_not_from_a_logged_write": unexplained - sum(
                con.execute("select count(*) from raw_unique where xid = ?", [x]).fetchone()[0] for x in purge_xids)}  # fmt: skip


# ---- phases ----------------------------------------------------------------------------------


def save(name: str, data: dict) -> None:
    (OUT / f"phase-{name}.json").write_text(json.dumps(data, indent=1, default=str))


def load(name: str) -> dict:
    return json.loads((OUT / f"phase-{name}.json").read_text())


def compose(*args: str) -> None:
    subprocess.run(["docker", "compose", "-f", str(HERE / "compose.yml"), *args], check=True, cwd=HERE)


def phase_load(quick: bool) -> None:
    """Drop dpa-cdc's own volume and load the baseline data again, so every run starts from the same rows."""
    capture_stop()
    started = time.time()
    compose("--profile", "replica", "down", "-v")
    compose("up", "-d", "--wait")
    for f in ("/baseline/schema.sql", "/baseline/load.sql", "/cdc/publication.sql"):
        compose("exec", "-T", "primary", "psql", "-U", "postgres", "-q", "-v", "ON_ERROR_STOP=1", "-f", f)
    OUT.mkdir(exist_ok=True)
    save("load", {"seconds": round(time.time() - started, 1), "ended": now()})


def phase_setup(quick: bool) -> None:
    capture_stop()
    for p in OUT.glob("*"):
        if p.is_file() and p.name != "phase-load.json":
            p.unlink()
    OUT.mkdir(exist_ok=True)
    for _ in range(30):
        try:
            q(
                "select pg_drop_replication_slot(slot_name) from pg_replication_slots where slot_name = %s",
                SLOT,
            )
            break
        except psycopg2.Error:
            time.sleep(1)
    seconds = capture_start()
    save("setup", {"started": now(), "seconds_to_streaming_including_initial_copy": round(seconds, 1)})


def phase_c1(quick: bool) -> None:
    capture_start()
    seconds = 70 if quick else 630
    started = now()
    steady(seconds, "c1").wait()
    save(
        "c1",
        {"started": started, "ended": now(), "seconds": seconds, "drained_after_s": round(drain("c1"), 1)},
    )


def phase_c2(quick: bool) -> None:
    capture_start()
    seconds, kill_at = (40, 15) if quick else (120, 45)
    proc = steady(seconds, "c2")
    time.sleep(kill_at)
    killed = now()
    capture_stop(signal.SIGKILL)
    time.sleep(5)  # the product keeps writing while capture is down
    restarted = now()
    capture_start()
    proc.wait()
    drained = drain("c2")
    capture_stop()
    con, stats = stage()
    out = {"killed_at": killed, "restarted_at": restarted, "steady_seconds": seconds, "drained_after_s": round(drained, 1),
           "staging": stats, **loss_check(con), "staging_duplicates": staging_duplicates(con), "compare": compare(con, None)}  # fmt: skip
    out["pass"] = (out["writes_missing_from_raw"] == 0 and out["staging_duplicates"]["total"] == 0 and out["compare"]["state_equal"]
                   and out["raw_rows_not_from_a_logged_write"] == 0)  # fmt: skip
    con.close()
    save("c2", out)


def closed_at(con, table: str, key: str, ident: int, ts: str):
    return con.execute(
        f"select count(*) filter (where is_current), count(*) filter (where valid_to = cast(? as timestamptz)) from {table} where {key} = ?",
        [ts, ident],
    ).fetchone()


def phase_c4c5(quick: bool) -> None:
    capture_start()
    proc = steady(60 if quick else 150, "c45")
    time.sleep(5)
    done = workload.scripted(workload.WriteLog("c45"))
    (OUT / "scripted.json").write_text(json.dumps(done, indent=1, default=str))
    proc.wait()
    drained = drain("c45")
    capture_stop()
    con, stats = stage()
    purge = done["purge"]
    # C4: the purge arrived as deletes; the purged day did not fall in staging.
    raw_deletes = con.execute(
        "select count(*) from raw_unique where tbl = 'events' and op = 'D' and xid = ?", [purge["xid"]]
    ).fetchone()[0]
    all_event_deletes = con.execute(
        "select count(*) from raw_unique where tbl = 'events' and op = 'D'"
    ).fetchone()[0]
    day_count = con.execute(
        "select count(*) from stg_events where event_day = cast(? as date)", [purge["day"]]
    ).fetchone()[0]
    c4 = {"purge": purge, "delete_records_in_raw_for_the_purge": raw_deletes, "event_delete_records_in_raw_total": all_event_deletes,
          "staging_count_for_purged_day": day_count, "source_count_for_purged_day_before_purge": purge["rows_that_day_before"],
          "source_count_for_purged_day_now": q("select count(*) from events where (event_at at time zone 'UTC')::date = %s::date", purge["day"])[0][0],
          "event_deletes_ignored_by_staging": stats["event_deletes_ignored"]}  # fmt: skip
    c4["pass"] = (raw_deletes == purge["rows_deleted"] == purge["rows_that_day_before"] and day_count >= purge["rows_that_day_before"]
                  and c4["source_count_for_purged_day_now"] == 0)  # fmt: skip
    # C5: each delete and plan change closed the Type 2 row at the change's commit time.
    cases = []
    for u in done["users_deleted"]:
        cur, closed = closed_at(con, "stg_users", "user_id", u["user_id"], u["commit_ts"])
        email, name = con.execute(
            "select email, full_name from stg_users where user_id = ? order by valid_from desc limit 1",
            [u["user_id"]],
        ).fetchone()
        cases.append({"case": "user_deleted", "id": u["user_id"], "no_current_row": cur == 0, "closed_at_commit_ts": closed >= 1,
                      "personal_columns_kept": (email, name) == (u["email"], u["full_name"])})  # fmt: skip
    acct = done["account_deleted"]
    cur, closed = closed_at(con, "stg_accounts", "account_id", acct["account_id"], acct["commit_ts"])
    name, domain = con.execute(
        "select account_name, domain from stg_accounts where account_id = ? order by valid_from desc limit 1",
        [acct["account_id"]],
    ).fetchone()
    cases.append({"case": "account_deleted", "id": acct["account_id"], "no_current_row": cur == 0, "closed_at_commit_ts": closed >= 1,
                  "personal_columns_kept": (name, domain) == (acct["account_name"], acct["domain"])})  # fmt: skip
    for u in acct["users_deleted_with_it"]:
        cur, closed = closed_at(con, "stg_users", "user_id", u["user_id"], acct["commit_ts"])
        email, nm = con.execute(
            "select email, full_name from stg_users where user_id = ? order by valid_from desc limit 1",
            [u["user_id"]],
        ).fetchone()
        cases.append({"case": "user_deleted_with_account", "id": u["user_id"], "no_current_row": cur == 0, "closed_at_commit_ts": closed >= 1,
                      "personal_columns_kept": (email, nm) == (u["email"], u["full_name"])})  # fmt: skip
    for p in done["plan_changes"]:
        old_closed = con.execute(
            "select count(*) from stg_accounts where account_id = ? and plan_id = ? and valid_to = cast(? as timestamptz)",
            [p["account_id"], p["old_plan"], p["commit_ts"]],
        ).fetchone()[0]
        new_open = con.execute(
            "select count(*) from stg_accounts where account_id = ? and plan_id = ? and valid_from = cast(? as timestamptz) and is_current",
            [p["account_id"], p["new_plan"], p["commit_ts"]],
        ).fetchone()[0]
        cases.append({"case": "plan_changed", "id": p["account_id"], "no_current_row": None, "closed_at_commit_ts": old_closed == 1 and new_open == 1,
                      "personal_columns_kept": None})  # fmt: skip
    c5 = {"cases": len(cases), "by_kind": {k: sum(c["case"] == k for c in cases) for k in {c["case"] for c in cases}},
          "closed_at_commit_ts": sum(bool(c["closed_at_commit_ts"]) for c in cases),
          "no_current_row_left": sum(c["no_current_row"] is True for c in cases),
          "personal_columns_kept": sum(c["personal_columns_kept"] is True for c in cases),
          "failures": [c for c in cases if not (c["closed_at_commit_ts"] and c["no_current_row"] is not False and c["personal_columns_kept"] is not False)][:5],
          "account_delete_direct_attempt": done["account_delete_direct"], "account_deleted": {k: v for k, v in acct.items() if k not in ("users_deleted_with_it",)},
          "users_deleted_with_account": len(acct["users_deleted_with_it"])}  # fmt: skip
    c5["pass"] = not c5["failures"] and c5["closed_at_commit_ts"] == c5["cases"]
    state = {
        "staging": stats,
        "duplicates": staging_duplicates(con),
        "compare": compare(con, purge),
        **loss_check(con),
    }
    con.close()
    save("c4c5", {"drained_after_s": round(drained, 1), "c4": c4, "c5": c5, "state_after": state})


def phase_c12(quick: bool) -> None:
    capture_stop()
    seconds = 70 if quick else 630
    q(
        "checkpoint"
    )  # start from a checkpoint, so full-page images are part of the window as they would be after one

    def sample():
        row = q(
            "select pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)::bigint, wal_status, active from pg_replication_slots where slot_name = %s",
            SLOT,
        )[0]
        return {
            "t": round(time.time() - t0, 1),
            "retained_bytes": row[0],
            "wal_status": row[1],
            "slot_active": row[2],
        }

    t0 = time.time()
    samples = [sample()]
    proc = steady(seconds, "c12")
    while proc.poll() is None:
        time.sleep(30)
        samples.append(sample())
    samples.append(sample())
    restarted = time.time()
    capture_start()
    drained = drain("c12")
    capture_stop()
    con, stats = stage()
    purge = (
        json.loads((OUT / "scripted.json").read_text())["purge"] if (OUT / "scripted.json").exists() else None
    )
    post = {
        "staging": stats,
        "duplicates": staging_duplicates(con),
        "compare": compare(con, purge),
        **loss_check(con),
    }
    events = con.execute("select count(*) from wl where phase = 'c12' and kind = 'event'").fetchone()[0]
    con.close()
    save("c12", {"samples": samples, "events_written_in_window": events, "steady_seconds": seconds,
                 "catch_up_after_restart_s": round(time.time() - restarted, 1), "drain_s": round(drained, 1), "after_catch_up": post})  # fmt: skip


def thresholds() -> dict:
    found = {}
    for line in (HERE / "THRESHOLDS.md").read_text().splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 3 and re.fullmatch(r"C\d+", cells[0]):
            found[cells[0]] = {"what": cells[1], "pass": cells[2]}
    return found


def slope_per_min(points: list[tuple[float, float]]) -> float:
    n = len(points)
    mx, my = sum(t for t, _ in points) / n, sum(b for _, b in points) / n
    return 60 * sum((t - mx) * (b - my) for t, b in points) / sum((t - mx) ** 2 for t, _ in points)


def phase_report(quick: bool) -> None:
    capture_stop()
    th = thresholds()
    setup, c1p, c2, c45, c12 = (load(n) for n in ("setup", "c1", "c2", "c4c5", "c12"))
    con = duckdb.connect()
    con.execute(f"attach '{RAW}' as raw (read_only)")
    con.execute("create view raw_changes as select * from raw.raw_changes")
    con.execute("create view capture_log as select * from raw.capture_log")
    con.execute("set TimeZone = 'UTC'")
    load_log(con)
    # C1
    lag = con.execute("""
        with first as (select * from raw_changes where op <> 'S' qualify row_number() over (partition by commit_lsn, seq_in_txn order by captured_at) = 1)
        select count(*), quantile_cont(l, 0.5), quantile_cont(l, 0.95), quantile_cont(l, 0.99), max(l), min(l) from (
            select epoch(captured_at - commit_ts) as l from first where xid in (select xid from wl where phase = 'c1'))""").fetchone()
    offsets = [
        json.loads(d)["seconds"]
        for (d,) in con.execute("select detail from capture_log where event = 'clock_offset'").fetchall()
    ]
    c1 = {"changes_measured": lag[0], "window_seconds": c1p["seconds"], "rate_events_per_second": RATE,
          "p50_s": round(lag[1], 3), "p95_s": round(lag[2], 3), "p99_s": round(lag[3], 3), "max_s": round(lag[4], 3), "min_s": round(lag[5], 3),
          "limit_s": 900, "clock_offset_host_to_primary_s": {"min": min(offsets), "max": max(offsets)},
          "flush_interval_s": 1.0, "confirm_interval_s": 5.0, "pass": lag[2] <= 900}  # fmt: skip
    # C3
    with_col = con.execute(
        "select count(*) from raw_changes where strpos(\"row\", 'last_seen_at') > 0 or strpos(key, 'last_seen_at') > 0"
    ).fetchone()[0]
    total = con.execute("select count(*) from raw_changes").fetchone()[0]
    ls_txns = con.execute("select count(*) from wl where kind = 'last_seen_only'").fetchone()[0]
    ls_updates = con.execute("""select count(*), count(*) filter (where strpos("row", 'email') > 0 and strpos("row", 'full_name') > 0)
        from (select * from raw_changes where op = 'U' and tbl = 'users' and xid in (select xid from wl where kind = 'last_seen_only')
              qualify row_number() over (partition by commit_lsn, seq_in_txn order by captured_at) = 1)""").fetchone()
    snapshot = [
        json.loads(d)
        for (d,) in con.execute(
            "select detail from capture_log where event in ('snapshot_table', 'snapshot_done')"
        ).fetchall()
    ]
    c3 = {"change_records_checked": total, "records_containing_last_seen_at": with_col,
          "published_columns_of_users": next(s["columns"] for s in snapshot if s.get("table") == "users"),
          "finding_transactions_that_changed_only_last_seen_at": ls_txns,
          "finding_update_messages_that_arrived_for_them": ls_updates[0],
          "finding_of_those_carrying_email_and_full_name": ls_updates[1], "pass": with_col == 0}  # fmt: skip
    # C12
    points = sorted(
        {s["t"]: s["retained_bytes"] for s in c12["samples"]}.items()
    )  # the last sample is taken twice
    per_min = slope_per_min(points)
    half = points[len(points) // 2 :]
    second_half = slope_per_min(half) if len(half) > 2 else None
    per_event = (points[-1][1] - points[0][1]) / c12["events_written_in_window"]
    gib = 2**30
    c12r = {"samples": c12["samples"], "window_minutes": round(points[-1][0] / 60, 1), "slot_wal_status": sorted({s["wal_status"] for s in c12["samples"]}),
            "retained_bytes_per_minute": round(per_min), "retained_bytes_per_minute_second_half_of_window": round(second_half) if second_half else None,
            "events_written_in_window": c12["events_written_in_window"], "retained_bytes_per_event_written": round(per_event),
            "brief_disk_size": None, "minutes_to_20_percent_of_free_storage": None,
            "minutes_to_alert_per_100_GiB_free_storage": round(0.2 * 100 * gib / per_min),
            "hours_to_alert_per_100_GiB_free_storage": round(0.2 * 100 * gib / per_min / 60, 1),
            "note": "The brief gives no disk size for the product's database (docs/01-brief.md has none; docs/02-current-state.md: 5 GB is the "
                    "data with indexes, not the volume; docs/09-operations.md sets the alert at 20% of free storage and no size), so none is assumed: "
                    "the time to the alert is given per 100 GiB of free storage, as retained WAL reaching 20% of the free storage at the start of the outage, "
                    "and scales linearly with the size. The window starts at a checkpoint, so full-page images are included.",
            "catch_up_after_restart_s": c12["catch_up_after_restart_s"], "state_equal_after_catch_up": c12["after_catch_up"]["compare"]["state_equal"],
            "writes_missing_after_catch_up": c12["after_catch_up"]["writes_missing_from_raw"], "pass": None}  # fmt: skip
    c2r = {
        k: c2[k]
        for k in (
            "killed_at",
            "restarted_at",
            "steady_seconds",
            "drained_after_s",
            "writes_logged",
            "writes_missing_from_raw",
            "raw_rows_not_from_a_logged_write",
            "staging_duplicates",
            "compare",
            "pass",
        )
    }
    c2r["duplicates_raw_held_after_crash"] = c2["staging"]["duplicates_removed"]
    c2r["duplicates_in_staging"] = c2["staging_duplicates"]["total"]
    c2r["raw_rows_after_dedup"] = c2["staging"]["streamed_rows_after_dedup"]
    c2r["then_after_c4c5_and_c12"] = {"c4c5": {"writes_missing_from_raw": c45["state_after"]["writes_missing_from_raw"],
                                               "duplicates_in_staging": c45["state_after"]["duplicates"]["total"], "state_equal": c45["state_after"]["compare"]["state_equal"]},
                                      "c12": {"writes_missing_from_raw": c12["after_catch_up"]["writes_missing_from_raw"],
                                              "duplicates_in_staging": c12["after_catch_up"]["duplicates"]["total"], "state_equal": c12["after_catch_up"]["compare"]["state_equal"],
                                              "duplicates_raw_held_total": c12["after_catch_up"]["staging"]["duplicates_removed"]}}  # fmt: skip
    c2r["pass"] = bool(c2["pass"] and c45["state_after"]["writes_missing_from_raw"] == 0 and c45["state_after"]["duplicates"]["total"] == 0
                       and c12["after_catch_up"]["writes_missing_from_raw"] == 0 and c12["after_catch_up"]["duplicates"]["total"] == 0)  # fmt: skip
    pg_version = q("show server_version")[0][0]
    method = {
        "C1": "Steady writes at 12 events a second for 10.5 minutes (event inserts, last_seen_at updates, user updates) with capture streaming; "
        "lag = captured_at - commit_ts per change, joined to the workload log by transaction id so only that window counts. "
        "commit_ts is the primary's commit time from pgoutput's Begin; captured_at is the host clock moved onto the primary's clock by the measured offset.",
        "C2": "SIGKILL of capture 45 s into a steady run, 5 s down, restart from the slot's confirmed position; every logged write is looked up in raw by "
        "(transaction id, table, operation, key); staging is compared with the source by row count, content digest of the non-timestamp columns "
        "and per-day counts for events (the purged day expected at its pre-purge count). Repeated after the scripted operations and after the 10-minute outage of C12.",
        "C3": "Every record in raw, snapshot and streamed, searched for the column name; the column list the snapshot read comes from pg_publication_tables.",
        "C4": "The purge is one transaction deleting the oldest day of events; raw's delete records for that transaction are counted, and staging's count "
        "for that day is compared with the source's count before the purge.",
        "C5": "20 users deleted one by one, one account deleted (with its 10 users, in one transaction), 10 accounts moved to another plan; each Type 2 row's "
        "valid_to (or the new row's valid_from) is compared with pg_xact_commit_timestamp of the transaction, and personal columns with what the delete returned.",
        "C12": "Capture stopped cleanly, a checkpoint, steady writes for 10.5 minutes; pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn) from pg_replication_slots "
        "every 30 s; bytes per minute is the least-squares slope.",
    }
    criteria = []
    for cid, body in (
        ("C1", c1),
        ("C2", c2r),
        ("C3", c3),
        ("C4", c45["c4"]),
        ("C5", c45["c5"]),
        ("C12", c12r),
    ):
        passed = body.pop("pass")
        criteria.append({"id": cid, "what": th[cid]["what"], "threshold": th[cid]["pass"], "measured": body,
                         "pass": passed, "method": method[cid]})  # fmt: skip
    result = {
        "generated": now(), "quick_rehearsal": quick,
        "versions": {"postgres_server": pg_version, "postgres_image": "postgres:17-bookworm", "psycopg2": __import__("psycopg2").__version__,
                     "duckdb": duckdb.__version__, "python": sys.version.split()[0], "pgoutput_proto_version": 1},
        "setup": {"seconds_to_streaming_including_initial_copy": setup["seconds_to_streaming_including_initial_copy"],
                  "initial_copy": [s for s in snapshot if "table" in s],
                  "snapshot_rows": next(s["rows"] for s in snapshot if "consistent_point" in s)},
        "criteria": criteria,
    }  # fmt: skip
    target = QUICK_RESULT if quick else RESULT
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(result, indent=1, default=str) + "\n")
    print(json.dumps([{"id": c["id"], "pass": c["pass"]} for c in criteria]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("phases", nargs="*", choices=PHASES, help="default: all, in order")
    parser.add_argument("--quick", action="store_true", help="short windows, for a rehearsal")
    args = parser.parse_args()
    for name in args.phases or PHASES:
        started = time.time()
        {
            "load": phase_load,
            "setup": phase_setup,
            "c1": phase_c1,
            "c2": phase_c2,
            "c4c5": phase_c4c5,
            "c12": phase_c12,
            "report": phase_report,
        }[name](args.quick)
        print(f"{name} done in {time.time() - started:.0f}s", flush=True)


if __name__ == "__main__":
    main()
