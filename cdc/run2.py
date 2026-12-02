"""Stage 2 of the CDC lab, C6 to C11 (cdc/THRESHOLDS.md): schema changes, reconciliation, cutover, rollback, slot lost.

    uv run --group cdc python -m cdc.run2 fresh c6 c7        # schema changes against the contract
    uv run --group cdc python -m cdc.run2 reload c8 c9       # reconciliation, cutover and rollback
    uv run --group cdc python -m cdc.run2 reload c11         # slot lost, on its own reload: the scripted
                                                             # deletes pick the account C8 already deleted
    uv run --group cdc python -m cdc.run2 report             # results/cdc-stage2.json

`fresh` loads the baseline data again and starts capture; `reload` does the same and also builds the
streaming replica and the Stripe export stand-in. Each phase leaves out/s2-<phase>.json; `report` joins them.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from datetime import datetime, timedelta

import duckdb
import psycopg2

from cdc import pgoutput, reconcile, reports, staging, workload
from cdc import run as base

OUT, q, now = base.OUT, base.q, base.now
RESULT = base.ROOT / "results" / "cdc-stage2.json"
PHASES = ["fresh", "c6", "c7", "reload", "c8", "c9", "reload", "c11", "report"]
XID = workload.XID
# `role` is historized in stg_users (the personal columns are overwritten, 0017). The seed holds three
# values (baseline/load.sql: admin, member, viewer; no check constraint), so this step moves each user to
# another value, and two steps in a row give three different values.
ROTATE_ROLE = "case role when 'admin' then 'member' when 'member' then 'viewer' else 'admin' end"
REPORT_DAYS = 90  # the window reaches back over the loaded events as well as the live ones


def save2(name: str, data: dict) -> None:
    (OUT / f"s2-{name}.json").write_text(json.dumps(data, indent=1, default=str))


def load2(name: str) -> dict:
    return json.loads((OUT / f"s2-{name}.json").read_text())


def secs(a: float) -> float:
    return round(time.time() - a, 1)


# ---- set-up ----------------------------------------------------------------------------------


def setup2() -> float:
    """Capture streaming on freshly loaded data; keeps this stage's own result files."""
    base.capture_stop()
    for p in OUT.glob("*"):
        if p.is_file() and not p.name.startswith("s2-") and p.name != "phase-load.json":
            p.unlink()
    OUT.mkdir(exist_ok=True)
    for _ in range(30):
        try:
            q(
                "select pg_drop_replication_slot(slot_name) from pg_replication_slots where slot_name = %s",
                base.SLOT,
            )
            break
        except psycopg2.Error:
            time.sleep(1)
    return base.capture_start()


def replica_up() -> dict:
    started = time.time()
    base.compose("--profile", "replica", "up", "-d", "replica")
    while True:
        try:
            c = psycopg2.connect(reports.REPLICA_DSN, connect_timeout=3)
            c.autocommit = True
            cur = c.cursor()
            cur.execute(
                "select pg_is_in_recovery(), pg_size_pretty(pg_database_size('postgres')),"
                " current_setting('hot_standby_feedback'), version()"
            )
            recovery, size, feedback, version = cur.fetchone()
            c.close()
            if recovery:
                break
        except psycopg2.Error:
            pass
        if time.time() - started > 1800:
            raise SystemExit("the replica did not come up")
        time.sleep(3)
    state = q("select state, sync_state from pg_stat_replication")
    return {"seconds": secs(started), "database_size": size, "hot_standby_feedback": feedback,
            "walsender_state": state, "server": version.split(" on ")[0]}  # fmt: skip


def phase_fresh() -> None:
    started = time.time()
    base.phase_load(False)
    load_s = secs(started)
    save2(
        "fresh", {"load_seconds": load_s, "capture_seconds_to_streaming": round(setup2(), 1), "ended": now()}
    )


def phase_reload() -> None:
    started = time.time()
    base.phase_load(False)
    load_s = secs(started)
    cap_s = round(setup2(), 1)
    rep = replica_up()
    exp = reconcile.export_invoices()
    save2("reload", {"load_seconds": load_s, "capture_seconds_to_streaming": cap_s, "replica": rep,
                     "stripe_export": exp, "ended": now()})  # fmt: skip


def build_staging():
    started = time.time()
    base.STAGING.unlink(missing_ok=True)
    con = duckdb.connect(str(base.STAGING))
    con.execute(f"attach '{base.RAW}' as raw (read_only)")
    stats = staging.build(con, "raw.raw_changes")
    return con, stats, secs(started)


def decisions(con, tbl: str) -> list[dict]:
    cols = (
        "verdict",
        "breaking",
        "seen_at",
        "decided_at",
        "first_dml_commit_ts",
        "first_dml_commit_lsn",
        "check_seconds",
    )
    rows = con.execute(
        f"select {', '.join(cols)}, detail::varchar from raw.contract_decisions where tbl = ? order by decided_at",
        [tbl],
    ).fetchall()
    return [{**dict(zip(cols, r[:-1], strict=True)), "detail": json.loads(r[-1])} for r in rows]


def ddl_commit(table: str, column: str):
    return q("select pg_xact_commit_timestamp(xmin) from pg_attribute where attrelid = %s::regclass and attname = %s",
             f"public.{table}", column)[0][0]  # fmt: skip


def scripted_summary(done: dict) -> dict:
    """What workload.scripted did, as counts and the few facts a reader needs."""
    acct = done["account_deleted"]
    direct = done["account_delete_direct"]
    return {
        "users_deleted": len(done["users_deleted"]),
        "account_delete_direct": direct if isinstance(direct, str) else direct["sqlstate"],
        "account_deleted": {
            "account_id": acct["account_id"],
            "invoices_deleted_first": acct["invoices_deleted_first"],
            "users_deleted_with_it": len(acct["users_deleted_with_it"]),
            "events_left_referencing_it": acct["events_left_referencing_it"],
        },
        "plan_changes": len(done["plan_changes"]),
        "purge": done["purge"],
    }


def gap(a, b) -> float:
    return round((b - a).total_seconds(), 3)


# ---- C6, C7 ----------------------------------------------------------------------------------


def phase_c6() -> None:
    base.capture_start()
    proc = base.steady(120, "c6")
    time.sleep(15)
    q("alter table accounts add column tier text")
    acc_ddl = ddl_commit("accounts", "tier")
    time.sleep(2)
    acc_xid = q(
        f"update accounts set tier = 'gold', updated_at = now() where account_id between 1 and 50 returning {XID}"
    )[0][0]
    q("alter table users add column nickname text")
    users_ddl = ddl_commit("users", "nickname")
    time.sleep(2)
    user_rows = q(
        f"update users set nickname = 'n' || user_id where user_id between 1 and 20 returning {XID}"
    )
    proc.wait()
    drained = base.drain("c6")
    base.capture_stop()
    con, stats, built = build_staging()
    base.load_log(con)
    accounts = decisions(con, "accounts")
    reached = con.execute(
        """select count(*) from raw.raw_changes where tbl = 'accounts' and op = 'U' and xid = ?
           and json_extract_string("row", '$.tier') = 'gold'""",
        [acc_xid],
    ).fetchone()[0]
    users_in_raw = con.execute(
        "select count(*) from raw.raw_changes where tbl = 'users' and xid = ?", [user_rows[0][0]]
    ).fetchone()[0]
    users_key_in_raw = con.execute(
        """select count(*) from raw.raw_changes where tbl = 'users' and "row"::varchar like '%nickname%'"""
    ).fetchone()[0]
    compare = base.compare(con, None)
    first_dml = accounts[-1]["first_dml_commit_ts"]
    out = {
        "accounts": {
            "column_added": "tier text, nullable",
            "ddl_commit_ts": acc_ddl,
            "rows_updated_after": 50,
            "rows_in_raw_carrying_the_column": reached,
            "decisions": accounts,
            "ddl_to_first_dml_s": gap(acc_ddl, first_dml),
        },
        "users_finding": {
            "column_added": "nickname text, nullable",
            "ddl_commit_ts": users_ddl,
            "users_updated_after": len(user_rows),
            "change_records_in_raw_for_that_transaction": users_in_raw,
            "raw_rows_with_the_column": users_key_in_raw,
            "decisions_on_users_in_the_session": decisions(con, "users"),
            "decisions_note": "the check made at the session's first users change, before the column was added; adding it changed nothing the stream carries for users, so no new check ran",
            "why": "users is published with an explicit column list; a new column is not in it until the list is changed",
        },
        "staging": {
            "quarantine": stats["quarantine"],
            "build_seconds": built,
            "state_equal_to_source": compare["state_equal"],
            "tables": compare["tables"],
        },
        "drained_after_s": round(drained, 1),
    }
    last = accounts[-1]
    out["pass"] = bool(reached == 50 and last["verdict"] == "accept" and last["breaking"] is False and not stats["quarantine"]
                       and compare["state_equal"])  # fmt: skip
    con.close()
    save2("c6", out)


def phase_c7() -> None:
    base.capture_start()
    proc = base.steady(120, "c7")
    time.sleep(15)
    q("alter table users rename column email to email_address")
    ddl_ts = ddl_commit("users", "email_address")
    time.sleep(8)
    plans = q(
        "update accounts set plan_id = plan_id % 4 + 1, updated_at = now() where account_id between 101 and 110 returning account_id, plan_id"
    )
    held = q(f"update users set role = {ROTATE_ROLE} where user_id between 201 and 210 returning {XID}")
    held_xid = held[0][0]
    proc.wait()
    drained = base.drain("c7")
    base.capture_stop()
    staging_started = now()
    con, stats, built = build_staging()
    base.load_log(con)
    users = decisions(con, "users")
    d = users[-1]
    from_lsn = d["first_dml_commit_lsn"]
    after = con.execute(
        "select count(*) from stg_users where valid_from >= ?", [d["first_dml_commit_ts"]]
    ).fetchone()[0]
    wrong = con.execute("select count(*) from stg_users where email is null").fetchone()[0]
    raw_after = con.execute(
        "select count(*) from raw.raw_changes where tbl = 'users' and commit_lsn >= ?", [from_lsn]
    ).fetchone()[0]
    renamed_in_raw = con.execute(
        """select count(*) from raw.raw_changes where tbl = 'users' and commit_lsn >= ? and "row"::varchar like '%email_address%'""",
        [from_lsn],
    ).fetchone()[0]
    other_raw_after = con.execute(
        "select tbl, count(*) from raw.raw_changes where tbl <> 'users' and commit_lsn >= ? group by 1 order by 1",
        [from_lsn],
    ).fetchall()
    q("alter table users rename column email_address to email")  # restore, so the source can be compared
    compare = base.compare(con, None)
    tb = compare["tables"]
    others_ok = all(
        tb[t]["equal"] and tb[t].get("content_digest_equal", True) for t in ("accounts", "plans", "events")
    )
    out = {
        "timeline": {
            "ddl_commit_ts": ddl_ts,
            "first_dml_commit_ts": d["first_dml_commit_ts"],
            "seen_by_capture_at": d["seen_at"],
            "decision_at": d["decided_at"],
            "staging_build_started_at": staging_started,
            "ddl_to_first_dml_s": gap(ddl_ts, d["first_dml_commit_ts"]),
            "first_dml_to_decision_s": gap(d["first_dml_commit_ts"], d["decided_at"]),
            "decision_before_staging_read_users": d["decided_at"] < datetime.fromisoformat(staging_started),
        },
        "decision": {
            "verdict": d["verdict"],
            "breaking": d["breaking"],
            "check_seconds": d["check_seconds"],
            "breaking_changes": d["detail"]["breaking_changes"],
            "exit_code": d["detail"]["exit_code"],
        },
        "quarantine": stats["quarantine"],
        "users": {
            "raw_change_records_after_the_rename": raw_after,
            "of_them_carrying_email_address": renamed_in_raw,
            "stg_users_versions_starting_at_or_after_first_dml": after,
            "stg_users_rows_with_null_email": wrong,
            "equal_to_source": tb["users"]["equal"] and tb["users"].get("content_digest_equal", True),
            "held_back_user_update_xid": held_xid,
        },
        "other_tables": {
            "equal_to_source_incl_content": others_ok,
            "tables": {t: tb[t] for t in ("accounts", "plans", "events")},
            "raw_change_records_after_the_rename": dict(other_raw_after),
            "plan_changes_after_the_rename": len(plans),
        },
        "drained_after_s": round(drained, 1),
        "build_seconds": built,
        "schema_restored": "users.email_address renamed back to email",
    }
    out["pass"] = bool(d["verdict"] == "quarantine" and d["breaking"] and out["timeline"]["decision_before_staging_read_users"]
                       and after == 0 and wrong == 0 and others_ok and "users" in stats["quarantine"])  # fmt: skip
    con.close()
    save2("c7", out)


# ---- C8 --------------------------------------------------------------------------------------


def phase_c8() -> None:
    base.capture_start()
    log = workload.WriteLog("c8")
    proc = base.steady(90, "c8")
    time.sleep(5)
    done = workload.scripted(log)
    proc.wait()
    drained = base.drain("c8")
    base.capture_stop()
    con, stats, built = build_staging()
    base.load_log(con)
    suite = reconcile.suite(con)
    cents = reconcile.suite(
        con,
        perturb="update stg_invoices set amount_usd = amount_usd + 0.01 where invoice_id = (select min(invoice_id) from stg_invoices)",
    )
    con.execute("begin")
    con.execute("delete from stg_events where event_id = (select max(event_id) from stg_events)")
    con.execute("update stg_users set email = 'changed@example.com' where is_current and user_id = 5")
    broken = reconcile.suite(con)
    con.execute("rollback")
    again = reconcile.suite(con)

    def detected(s):
        return {
            "rows_equal": s["rows"]["equal"],
            "events_per_day_equal": s["events_per_day"]["equal"],
            "invoices_equal": s["invoices"]["equal"],
            "events_per_day_mismatched": s["events_per_day"]["mismatched"][:2],
            "invoice_months_mismatched": s["invoices"]["mismatched"][:2],
        }

    out = {
        "suite": suite,
        "workload": {
            "scripted": scripted_summary(done),
            "purge": done["purge"],
        },
        "negative_controls": {
            "one_cent_added_to_one_invoice": detected(cents),
            "one_event_removed_and_one_user_email_changed": detected(broken),
            "after_rollback_green": again["all_green"],
        },
        "drained_after_s": round(drained, 1),
        "staging_build_seconds": built,
        "staging": {"quarantine": stats["quarantine"]},
    }
    out["pass"] = bool(suite["all_green"] and not cents["invoices"]["equal"] and not broken["events_per_day"]["equal"]
                       and not broken["rows"]["equal"] and again["all_green"])  # fmt: skip
    con.close()
    save2("c8", out)


# ---- C9, C10 ---------------------------------------------------------------------------------


def phase_c9() -> None:
    base.capture_start()
    reports.set_reader("replica")
    proc = base.steady(1500, "c9")
    time.sleep(30)
    as_of = q("select clock_timestamp() - interval '30 seconds'")[0][0]
    while True:  # the replica must have replayed past the window before it answers
        rc = psycopg2.connect(reports.REPLICA_DSN)
        rc.autocommit = True
        cur = rc.cursor()
        cur.execute("select pg_last_xact_replay_timestamp()")
        replayed = cur.fetchone()[0]
        rc.close()
        if replayed and replayed > as_of + timedelta(seconds=1):
            break
        time.sleep(1)
    pre = reports.run(as_of, REPORT_DAYS)  # before the cutover: the replica answers
    steps: dict[str, float] = {}
    t0 = time.time()
    t0_pg, target = q("select clock_timestamp(), pg_current_wal_lsn()::text")[0]
    target_lsn = pgoutput.parse_lsn(target)
    mark = time.time()
    while True:
        s = base.status()
        if s.get("state") == "streaming" and pgoutput.parse_lsn(s["flushed_lsn"]) >= target_lsn:
            break
        if time.time() - mark > 600:
            raise SystemExit("capture did not drain")
        time.sleep(0.25)
    steps["drain"] = secs(mark)
    mark = time.time()
    base.capture_stop()
    steps["stop_capture"] = secs(mark)
    mark = time.time()
    con, stats, built = build_staging()
    steps["build_staging"] = secs(mark)
    mark = time.time()
    suite = reconcile.suite(con, as_of)
    steps["reconcile_suite"] = secs(mark)
    con.close()
    mark = time.time()
    from_replica = reports.run(as_of, REPORT_DAYS, reader="replica")
    from_platform = reports.run(as_of, REPORT_DAYS, reader="platform")
    steps["compare_three_reports"] = secs(mark)
    same = from_replica["digests"] == from_platform["digests"] == pre["digests"]
    mark = time.time()
    reports.set_reader("platform")
    first = reports.run(as_of, REPORT_DAYS)
    steps["flip_and_first_report"] = secs(mark)
    total = secs(t0)
    # C10: back to the replica
    t1 = time.time()
    reports.set_reader("replica")
    back = reports.run(as_of, REPORT_DAYS)
    c10_total = secs(t1)
    proc.terminate()
    proc.wait(timeout=120)
    written = sum(1 for line in workload.LOG.read_text().splitlines() if json.loads(line)["phase"] == "c9")
    c9 = {
        "decision_at": t0_pg,
        "as_of": as_of,
        "steps_seconds": steps,
        "total_seconds": total,
        "limit_seconds": 900,
        "drain_target_lsn": target,
        "suite": suite,
        "reports_equal_replica_vs_platform": same,
        "digests": {
            "replica_before": pre["digests"],
            "replica": from_replica["digests"],
            "platform": from_platform["digests"],
        },
        "report_seconds": {
            "replica": from_replica["report_seconds"],
            "platform": from_platform["report_seconds"],
        },
        "first_report_after_flip": {
            "answered_from": first["answered_from"],
            "server": first["server"],
            "digests_equal": first["digests"] == pre["digests"],
        },
        "writes_logged_during_cutover_window": written,
        "staging": {"quarantine": stats["quarantine"]},
    }
    c9["pass"] = bool(total <= 900 and suite["all_green"] and same and first["answered_from"] == "platform"
                      and first["digests"] == pre["digests"])  # fmt: skip
    c10 = {
        "seconds": c10_total,
        "limit_seconds": 300,
        "first_report": {"answered_from": back["answered_from"], "server": back["server"]},
        "answers_identical_to_before_the_cutover": back["answers"] == pre["answers"],
        "digests": back["digests"],
        "rows_per_report": back["rows"],
        "report_seconds": back["report_seconds"],
    }
    c10["pass"] = bool(
        c10_total <= 300 and back["answered_from"] == "replica" and back["answers"] == pre["answers"]
    )
    save2("c9", {"c9": c9, "c10": c10})


# ---- C11 -------------------------------------------------------------------------------------


def phase_c11() -> None:
    base.capture_start()
    log = workload.WriteLog("c11")
    proc = base.steady(1200, "c11")
    time.sleep(30)
    steps: dict[str, float] = {}
    mark = time.time()
    base.capture_stop()
    steps["stop_capture"] = secs(mark)
    mark = time.time()
    q("select pg_drop_replication_slot(%s)", base.SLOT)
    steps["drop_slot"] = secs(mark)
    gap_start = q("select clock_timestamp()")[0][0]
    gap_t = time.time()
    # intermediate versions the snapshot cannot see: two changes to each of ten accounts and ten users (plan, role)
    first_a = q(
        "update accounts set plan_id = plan_id % 4 + 1, updated_at = now() where account_id between 201 and 210 returning account_id, plan_id"
    )
    first_u = q(
        f"update users set role = {ROTATE_ROLE} where user_id between 301 and 310 returning user_id, role"
    )
    time.sleep(10)
    second_a = q(
        "update accounts set plan_id = plan_id % 4 + 1, updated_at = now() where account_id between 201 and 210 returning account_id, plan_id"
    )
    second_u = q(
        f"update users set role = {ROTATE_ROLE} where user_id between 301 and 310 returning user_id, role"
    )
    time.sleep(20)
    done = workload.scripted(log)
    time.sleep(max(0, 180 - (time.time() - gap_t)))
    gap_end = q("select clock_timestamp()")[0][0]
    gap_seconds = secs(gap_t)
    t_rec = time.time()
    steps["recreate_slot_and_resnapshot"] = round(base.capture_start(args=("--resnapshot",)), 1)
    proc.terminate()
    proc.wait(timeout=120)
    mark = time.time()
    drained = base.drain("c11")
    steps["stream_resumed_and_caught_up"] = secs(mark)
    mark = time.time()
    base.capture_stop()
    steps["stop_capture_again"] = secs(mark)
    mark = time.time()
    con, stats, built = build_staging()
    steps["build_staging_with_reconcile"] = secs(mark)
    mark = time.time()
    suite = reconcile.suite(con)
    steps["reconcile_suite"] = secs(mark)
    recovery_total = secs(t_rec)
    compare = base.compare(con, done["purge"])
    taken = con.execute(
        "select event, detail from raw.capture_log where detail like '%taken_at%' order by ts desc limit 2"
    ).fetchall()
    inter_a = {str(r[0]): r[1] for r in first_a}
    lost_a = sum(
        1 for a in inter_a
        if con.execute("select count(*) from stg_accounts where account_id = ? and plan_id = ? and valid_from > ?", [int(a), inter_a[a], gap_start]).fetchone()[0] == 0
        and inter_a[a] != {str(r[0]): r[1] for r in second_a}[a])  # fmt: skip
    versions_a = [
        con.execute(
            "select count(*) from stg_accounts where account_id = ? and valid_from > ?",
            [r[0], gap_start],
        ).fetchone()[0]
        for r in second_a
    ]
    versions_u = [
        con.execute(
            "select count(*) from stg_users where user_id = ? and valid_from > ?", [r[0], gap_start]
        ).fetchone()[0]
        for r in first_u
    ]
    inter_u = {int(r[0]): r[1] for r in first_u}
    final_u = {int(r[0]): r[1] for r in second_u}
    seen_u = {
        u: con.execute(
            "select count(*) from stg_users where user_id = ? and role = ? and valid_from > ?",
            [u, inter_u[u], gap_start],
        ).fetchone()[0]
        for u in inter_u
    }
    lost_u = sum(1 for u in inter_u if seen_u[u] == 0 and inter_u[u] != final_u[u])
    deletes = [(u["user_id"], u["commit_ts"]) for u in done["users_deleted"]] + [
        (u["user_id"], done["account_deleted"]["commit_ts"])
        for u in done["account_deleted"]["users_deleted_with_it"]
    ]
    deltas, closes = [], set()
    for uid, ts in deletes:
        vt = con.execute(
            "select valid_to from stg_users where user_id = ? order by valid_from desc limit 1", [uid]
        ).fetchone()[0]
        closes.add(vt)
        deltas.append(round((vt - datetime.fromisoformat(ts)).total_seconds(), 1))
    acct_vt = con.execute(
        "select valid_to from stg_accounts where account_id = ? order by valid_from desc limit 1",
        [done["account_deleted"]["account_id"]],
    ).fetchone()[0]
    gap_events_src = q("select count(*) from events where received_at between %s and %s", gap_start, gap_end)[
        0
    ][0]
    gap_events_stg = con.execute(
        "select count(*) from stg_events where received_at between ? and ?", [gap_start, gap_end]
    ).fetchone()[0]
    tb = compare["tables"]
    out = {
        "steps_seconds": steps,
        "gap_seconds": gap_seconds,
        "recovery_total_seconds": recovery_total,
        "gap_start": gap_start,
        "gap_end": gap_end,
        "catch_up_after_s": round(drained, 1),
        "staging_build_seconds": built,
        "reconciled_snapshots": stats.get("reconciled_snapshots"),
        "suite": suite,
        "final_state": {
            "tables": tb,
            "state_equal": compare["state_equal"],
            "events_days_mismatched": compare["events_days_mismatched_count"],
        },
        "gap_events": {"source": gap_events_src, "staging": gap_events_stg},
        "scripted_in_gap": {
            "users_deleted": len(done["users_deleted"]),
            "account_deleted": done["account_deleted"]["account_id"],
            "users_deleted_with_account": len(done["account_deleted"]["users_deleted_with_it"]),
            "plan_changes": len(done["plan_changes"]),
            "purge": done["purge"],
        },
        "findings": {
            "snapshot_log": [list(t) for t in taken],
            "accounts_changed_twice_in_gap": len(second_a),
            "accounts_whose_intermediate_plan_never_appeared": lost_a,
            "versions_in_staging_per_account_changed_twice": versions_a,
            "users_changed_twice_in_gap": len(first_u),
            "users_whose_intermediate_role_never_appeared": lost_u,
            "intermediate_role_rows_in_staging": sum(seen_u.values()),
            "versions_in_staging_per_user_changed_twice": versions_u,
            "gap_delete_close_seconds_after_real_commit": {
                "n": len(deltas),
                "min": min(deltas),
                "median": statistics.median(deltas),
                "max": max(deltas),
            },
            "gap_delete_distinct_close_timestamps": len(closes),
            "gap_delete_close_timestamp": [str(c) for c in sorted(closes)][:2],
            "gap_deleted_account_closed_at": acct_vt,
        },
    }
    users_ok = tb["users"]["equal"] and tb["users"].get("content_digest_equal", True)
    out["pass"] = bool(
        compare["state_equal"] and suite["all_green"] and users_ok and gap_events_src == gap_events_stg
    )
    con.close()
    save2("c11", out)


# ---- report ----------------------------------------------------------------------------------


def phase_report() -> None:
    base.capture_stop()
    th = base.thresholds()
    c6, c7, c8, c9, c11 = (load2(n) for n in ("c6", "c7", "c8", "c9", "c11"))
    reload_, fresh = load2("reload"), load2("fresh")
    # how long the as-of time sat before the decision is what the recorded run measured: the method text
    # reads it from the run, not from a constant
    c9_run = c9["c9"]
    as_of_lead = (
        datetime.fromisoformat(c9_run["decision_at"]) - datetime.fromisoformat(c9_run["as_of"])
    ).total_seconds()
    methods = {
        "C6": "Under 12 events a second, `alter table accounts add column tier text` (nullable), then 50 account updates that set it. capture's Relation hook builds an observed contract from the new column list and runs `datacontract breaking` (datacontract-cli 1.2.6) against models/contracts/product-database.odcs.yaml. The observed contract holds the columns the publication carried when capture started (users.last_seen_at is deliberately left out of the publication, so an unfiltered comparison would report it as removed). Staging is built from raw afterwards and compared with the source. The same was done to `users` with `nickname`, to report whether it reaches raw (finding, no threshold).",
        "C7": "Under the same workload, `alter table users rename column email to email_address`, as in tests/fixtures/product-database-renamed-column.odcs.yaml. The decision comes from the check on the Relation message that carried the first users change after the rename; staging reads the decision table and stops applying users from that change's commit position. Account plan changes and user updates were written after the rename. The schema was renamed back to compare staging with the source.",
        "C8": "cdc/reconcile.py against the source after 90 s of steady writes plus the scripted deletes, plan changes and purge. Rows per table (current version for Type 2 tables, content digests too), events per day for the last 90 days with purged days listed apart, invoice totals per month in exact decimals from a Parquet stand-in for Stripe's monthly export loaded into DuckDB. The Parquet file is rewritten from the source just before each suite run, so it is a copy of the source: it tests the load path, month bucketing and exact decimals, not independence from the source (the scripted account delete removes that account's invoices from the source, so a fixed export would differ). Two negative controls (one cent on one invoice; one event removed and one user changed) must be reported, and the suite must be green again after them.",
        "C9": f"Streaming replica (physical, hot standby) and the platform's staging answer three reports over the 90 days up to an as-of time fixed 30 s back once the replica had replayed past it and answered the pre-cutover reports, {as_of_lead:.1f} s before the decision in the recorded run (events counted by received_at up to it on both sides, so the answers hold while the product keeps writing at 12 events a second). From the decision: drain until capture's flushed LSN reaches the primary's pg_current_wal_lsn() at that moment, stop capture, build staging, run the C8 suite for that window, compare the three reports replica against platform, flip the reader in out/reports.json, first report.",
        "C10": "From the platform reader back to the replica: flip the same configuration line, first report, compare every answer with the replica's before the cutover.",
        "C11": "With 12 events a second running: capture stopped, slot dropped, three minutes of writes (two changes to ten accounts and ten users, user deletes, an account delete, 10 plan changes, the purge), slot recreated with an exported snapshot, all four tables copied again as 'R' rows, stream resumed. Staging compares the new snapshot with its own state: rows missing from the snapshot close their Type 2 row, changed rows open a version, new rows are added. Run on its own reload of the baseline data, because the scripted operations use a fixed seed and the C8 run had already deleted the account they pick.",
    }
    measured = {
        "C6": {"accounts": c6["accounts"], "users_finding": c6["users_finding"], "staging": c6["staging"]},
        "C7": {k: v for k, v in c7.items() if k != "pass"},
        "C8": {k: v for k, v in c8.items() if k != "pass"},
        "C9": {k: v for k, v in c9["c9"].items() if k != "pass"},
        "C10": {k: v for k, v in c9["c10"].items() if k != "pass"},
        "C11": {k: v for k, v in c11.items() if k != "pass"},
    }
    passed = {
        "C6": c6["pass"],
        "C7": c7["pass"],
        "C8": c8["pass"],
        "C9": c9["c9"]["pass"],
        "C10": c9["c10"]["pass"],
        "C11": c11["pass"],
    }
    criteria = [{"id": c, "what": th[c]["what"], "threshold": th[c]["pass"], "measured": measured[c], "pass": passed[c], "method": methods[c]}
                for c in passed]  # fmt: skip
    versions = {"postgres_server": q("show server_version")[0][0], "replica": reload_["replica"]["server"],
                "datacontract_cli": "1.2.6 (pinned in cdc/contract_check.py)", "psycopg2": psycopg2.__version__,
                "duckdb": duckdb.__version__, "python": sys.version.split()[0], "pgoutput_proto_version": 1}  # fmt: skip
    result = {"generated": now(), "quick_rehearsal": False, "versions": versions,
              "setup": {"fresh_for_c6_c7": fresh, "reloaded_for_c8_c11": reload_}, "criteria": criteria}  # fmt: skip
    RESULT.write_text(json.dumps(result, indent=1, default=str) + "\n")
    print(json.dumps([{"id": c["id"], "pass": c["pass"]} for c in criteria]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("phases", nargs="*", choices=PHASES, help="default: all, in order")
    args = parser.parse_args()
    table = {"fresh": phase_fresh, "c6": phase_c6, "c7": phase_c7, "reload": phase_reload, "c8": phase_c8,
             "c9": phase_c9, "c11": phase_c11, "report": phase_report}  # fmt: skip
    for name in args.phases or PHASES:
        started = time.time()
        table[name]()
        print(f"{name} done in {time.time() - started:.0f}s", flush=True)


if __name__ == "__main__":
    main()
