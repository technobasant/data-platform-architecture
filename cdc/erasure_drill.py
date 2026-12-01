"""The erasure drill (0012, docs/07): three people leave, and the platform has to forget them.

    uv run --group cdc python -m cdc.erasure_drill        # writes results/cdc-erasure.json

Starting point: the stack loaded (`python -m cdc.run` ran `load`, `setup` and one phase at least) and
`out/raw.duckdb` holding the capture so far. People are "user A", "user B", "user C", in the order they
are picked; no user_id is printed or written to the results (`erasure_log` keeps them: it is the
suppression list). The drill:

  1. runs the DuckDB byte control (cdc/byte_control.py) on a scratch file
  2. picks 3 users who carried at least two names and are still in the product, from the highest
     user_ids down
  3. rebuilds staging, and records how many distinct names `stg_users` holds for each (they are
     overwritten, 0017: expect 1)
  4. the product deletes the 3 users; capture starts, drains up to a marker write, stops; staging is
     built again
  5. proof BEFORE; erase without the raw rewrite (timed); proof AFTER the deletes; proof AFTER CHECKPOINT
     and VACUUM on both files; the raw rewrite (cdc.erase.rewrite_raw, timed); proof AFTER the rewrite
  6. the heap and index files of Postgres `users`: now, after VACUUM, after VACUUM FULL
  7. the request files are deleted; the results record how many are left (0)

The results file holds counts and seconds, never an e-mail, a name or a user_id.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from cdc import byte_control, erase, proof, run, staging, workload

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT = HERE / "out"
RESULT = ROOT / "results" / "cdc-erasure.json"
USERS = 3

CLEARS = {
    "duckdb_rows (raw.duckdb, staging.duckdb)": (
        "cdc.erase: delete by key and by identifier in raw, then rebuild staging"
    ),
    "raw.duckdb bytes": (
        "cdc.erase.rewrite_raw: ATTACH a new file, COPY FROM DATABASE, DETACH, fsync, os.replace, once per "
        "erasure run. DELETE, CHECKPOINT and VACUUM leave the bytes (duckdb_byte_control); "
        "the rewrite drops them"
    ),
    "staging.duckdb bytes": "the rebuild: cdc.erase deletes the file and builds it again from raw",
    "capture.log": "nothing in the lab",
    "scripted.json": "nothing in the lab: the workload driver's own record of what the product deleted",
    "tmp/": "DuckDB removes its spill files when the query ends",
    "request files": "the drill, after the proof (the ticket is the proof's input)",
    "pg_wal (primary, replica)": (
        "nothing in the lab; a segment loses the bytes only when later WAL writes reuse it (not measured)"
    ),
}


def pick_users(n: int = USERS) -> list[int]:
    """The highest user_ids that carried at least two names in raw and are still in the product."""
    con = duckdb.connect(str(erase.RAW), read_only=True)
    try:
        rows = con.execute(
            f"select {erase.USER_KEY} as u from raw_changes where tbl = 'users' and op <> 'D'"
            " group by u having count(distinct json_extract_string(\"row\", '$.full_name')) >= 2"
            " order by u desc limit 200"
        ).fetchall()
    finally:
        con.close()
    candidates = [r[0] for r in rows]
    alive = {r[0] for r in run.q("select user_id from users where user_id = any(%s)", candidates)}
    picked = [u for u in candidates if u in alive][:n]
    if len(picked) < n:
        raise SystemExit(f"only {len(picked)} users with two names are still in the product; need {n}")
    return picked


def names_in_raw(user_ids: list[int], labels: list[str]) -> dict[str, int]:
    con = duckdb.connect(str(erase.RAW), read_only=True)
    try:
        rows = dict(
            con.execute(
                f"select {erase.USER_KEY} as u, count(distinct json_extract_string(\"row\", '$.full_name'))"
                f" from raw_changes where tbl = 'users' and list_contains(?, {erase.USER_KEY}) group by u",
                [user_ids],
            ).fetchall()
        )
    finally:
        con.close()
    return {lab: rows.get(uid, 0) for uid, lab in zip(user_ids, labels, strict=True)}


def staging_names(user_ids: list[int], labels: list[str]) -> dict:
    con = duckdb.connect(str(staging.STAGING), read_only=True)
    try:
        rows = {
            u: (d, v)
            for u, d, v in con.execute(
                "select user_id, count(distinct full_name), count(*) from stg_users"
                " where list_contains(?, user_id) group by user_id",
                [user_ids],
            ).fetchall()
        }
    finally:
        con.close()
    pairs = list(zip(user_ids, labels, strict=True))
    return {
        "distinct_full_names_per_user": {lab: rows.get(u, (0, 0))[0] for u, lab in pairs},
        "versions_per_user": {lab: rows.get(u, (0, 0))[1] for u, lab in pairs},
    }


def product_deletes(user_ids: list[int], labels: list[str], log: workload.WriteLog) -> None:
    """The product deletes the users, one transaction each."""
    cur = workload.connect().cursor()
    for uid, lab in zip(user_ids, labels, strict=True):
        cur.execute(f"delete from users where user_id = %s returning {workload.XID}", [uid])
        if (row := cur.fetchone()) is None:
            raise SystemExit(f"{lab} was not in the product")
        log.write("erasure_user_delete", "users", "D", {"user_id": uid}, row[0])


def summarize(result: dict, labels: list[str]) -> dict:
    """Per person: where the identifiers were found in this proof run, as counts."""
    out = {}
    for lab in labels:
        item: dict = {"duckdb_rows_holding_identifiers": {}, "duckdb_rows_keyed_to_user_id": {}}
        item["erasure_records_keys_only_by_design"] = {}
        for fname, scan in result["duckdb_rows"].items():
            p = scan["per_user"][lab]
            item["duckdb_rows_holding_identifiers"][fname] = sum(
                v["rows_any_column"] for v in p["tables"].values()
            )
            item["duckdb_rows_keyed_to_user_id"][fname] = sum(p["keyed_rows"].values())
            item["erasure_records_keys_only_by_design"][fname] = sum(p["erasure_records"].values())
        item["bytes"] = {
            stage: {name: v["per_user"][lab]["total"] for name, v in files.items()}
            for stage, files in result["bytes"].items()
        }
        item["request_files"] = result["request_files"]["per_user"][lab]
        item["postgres"] = {
            svc: (v["per_user"][lab] if isinstance(v, dict) else v) for svc, v in result["postgres"].items()
        }
        out[lab] = item
    return out


def heap_cleared_by(steps: dict, labels: list[str]) -> dict:
    """The first step after which every identifier count in the heap, and in the index files, is 0."""
    out = {}
    for part in ("heap_file", "index_files"):
        out[part] = "none of the three steps"
        for name, step in steps.items():
            counts = [
                v[part][k]
                for svc, per in step.items()
                if isinstance(per, dict) and svc in ("primary", "replica")
                for lab, v in per.items()
                if lab in labels
                for k in ("email", "full_name")
            ]
            if counts and all(c == 0 for c in counts):
                out[part] = name
                break
    return out


def versions() -> dict:
    return {
        "duckdb": duckdb.__version__,
        "postgres": run.q("show server_version")[0][0],
        "python": sys.version.split()[0],
    }


def main() -> None:
    started = time.time()
    steps: dict[str, float] = {}

    def timed(name: str, fn):
        mark = time.time()
        out = fn()
        steps[name] = round(time.time() - mark, 1)
        return out

    if run.capture_pid():
        raise SystemExit("capture is running; stop it first (the drill starts and stops its own)")
    stale = list(OUT.glob("erasure-request-*.json"))
    for f in stale:  # tickets of an earlier drill, already proved
        f.unlink()
    timed(
        "stack_up",
        lambda: subprocess.run(
            [
                "docker",
                "compose",
                "-f",
                str(HERE / "compose.yml"),
                "--profile",
                "replica",
                "up",
                "-d",
                "--wait",
            ],
            check=True,
            cwd=HERE,
            capture_output=True,
        ),
    )
    slot = run.q("select count(*) from pg_replication_slots where slot_name = %s", run.SLOT)[0][0]
    if not slot:
        raise SystemExit(
            "no replication slot: run `python -m cdc.run --quick` first (the load and setup phases)"
        )
    control = timed("duckdb_byte_control", byte_control.run)

    user_ids = pick_users()
    labels = [erase.label(i) for i in range(len(user_ids))]
    raw_names = names_in_raw(user_ids, labels)
    timed("staging_build_before", lambda: staging.rebuild(erase.RAW, staging.STAGING))
    before_delete = staging_names(user_ids, labels)

    # The request files exist before the proof so BEFORE can search for the identifiers.
    con = duckdb.connect(str(erase.RAW), read_only=True)
    try:
        found = erase.collect(con, user_ids)
    finally:
        con.close()
    paths = [erase.write_request(uid, found[uid]) for uid in user_ids]
    requests = [erase.read_request(p) for p in paths]
    identifiers = {
        lab: {f: len(found[uid][f]) for f in erase.PERSONAL}
        for uid, lab in zip(user_ids, labels, strict=True)
    }

    log = workload.WriteLog("erasure", OUT / "erasure-workload.jsonl")
    timed("product_deletes", lambda: product_deletes(user_ids, labels, log))
    steps["capture_start"] = round(run.capture_start(), 1)
    steps["capture_drain"] = round(run.wait_drained(workload.marker(log)), 1)
    timed("capture_stop", run.capture_stop)
    timed("staging_build_after_deletes", lambda: staging.rebuild(erase.RAW, staging.STAGING))

    proof_before = timed("proof_before", lambda: proof.prove(requests, labels))
    summary = timed("erase", lambda: erase.erase(user_ids, rewrite=False))
    proof_after = timed("proof_after", lambda: proof.prove(requests, labels))
    proof_checkpoint = timed(
        "proof_after_checkpoint", lambda: proof.prove(requests, labels, do_checkpoint=True)
    )
    after = summarize(proof_after, labels)
    rewrite = timed("raw_rewrite", erase.rewrite_raw)
    proof_rewrite = timed("proof_after_rewrite", lambda: proof.prove(requests, labels))
    after_rewrite = summarize(proof_rewrite, labels)
    passed = all(
        sum(v["duckdb_rows_holding_identifiers"].values()) + sum(v["duckdb_rows_keyed_to_user_id"].values())
        == 0
        for scan in (after, after_rewrite)
        for v in scan.values()
    )
    raw_bytes = {
        lab: {
            "as_found": proof_before["bytes"]["as_found"]["raw.duckdb"]["per_user"][lab]["total"],
            "after_erase_deletes": proof_after["bytes"]["as_found"]["raw.duckdb"]["per_user"][lab]["total"],
            "after_checkpoint_and_vacuum": proof_checkpoint["bytes"]["after_checkpoint"]["raw.duckdb"][
                "per_user"
            ][lab]["total"],
            "after_rewrite": proof_rewrite["bytes"]["as_found"]["raw.duckdb"]["per_user"][lab]["total"],
        }
        for lab in labels
    }
    heap = timed("postgres_heap_steps", lambda: proof.pg_heap_steps(requests, labels))

    request_files_left = None
    if passed:  # the ticket is only needed until the proof passes, rewrite included
        for p in paths:
            p.unlink()
        request_files_left = len(list(OUT.glob("erasure-request-*.json")))

    result = {
        "ran_at": datetime.now(UTC).isoformat(),
        "versions": versions(),
        "people": labels,
        "identifiers_per_user": identifiers,
        "distinct_names_in_raw_before": raw_names,
        "stg_users_before_the_product_deletes": before_delete,
        "stale_request_files_removed_at_start": len(stale),
        "seconds": steps,
        "erase": summary,
        "proof_passed": passed,
        "raw_duckdb_bytes_per_person": raw_bytes,
        "raw_duckdb_bytes_note": (
            "occurrences in the file; raw.duckdb is compressed, so a 0 has no positive control"
        ),
        "raw_rewrite": rewrite,
        "request_files_left": request_files_left,
        "before": summarize(proof_before, labels),
        "after": after,
        "after_checkpoint": summarize(proof_checkpoint, labels),
        "after_rewrite": after_rewrite,
        "checkpoint_steps": proof_checkpoint["checkpoint"],
        "postgres_heap": heap,
        "postgres_heap_cleared_by": heap_cleared_by(heap, labels),
        "duckdb_byte_control": control,
        "what_clears_each_location": CLEARS,
        "proof_before": proof_before,
        "proof_after": proof_after,
        "proof_after_checkpoint": proof_checkpoint,
        "proof_after_rewrite": proof_rewrite,
        "total_seconds": round(time.time() - started, 1),
    }
    text = json.dumps(result, indent=1, default=str) + "\n"
    leaks = sum(  # a user_id as a JSON value of a user_id key, or as a word inside a string or a key
        len(re.findall(rf'"user_id": {uid}\b|"[^"\n]*(?<![\d.]){uid}(?![\d.])[^"\n]*"', text))
        for uid in user_ids
    )
    if leaks:
        raise SystemExit(f"refused to write: {leaks} user_id occurrences in the results")
    RESULT.parent.mkdir(exist_ok=True)
    RESULT.write_text(text)
    print(
        json.dumps(
            {"written": str(RESULT.relative_to(ROOT)), "proof_passed": passed, "seconds": steps}, indent=1
        )
    )


if __name__ == "__main__":
    main()
