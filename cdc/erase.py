"""The platform's erasure job for one person (0012, 0017): the step after the product deleted them.

    uv run --group cdc python -m cdc.erase --user-id 123 [--user-id 456 ...] [--force]

Capture must be stopped (DuckDB allows one writer); the job refuses otherwise. For each user:

  1. refuses a user whose latest raw change is not a delete, unless --force: the product deletes
     the person first, then the platform erases (0012)
  2. collects every e-mail and name the user ever carried in `raw_changes` and writes them to the
     request file `out/erasure-request-<user_id>.json`, the ticket, which sits outside the
     platform's tables (`out/` is ignored by git). An existing file's values are kept, so a rerun
     after a failure still knows them
  3. deletes the user's rows from `raw_changes` by key, then every row whose `row` holds one of the
     identifiers as a whole JSON value (the string with its quotes, e-mail without regard to case:
     'User 12' never matches 'User 123', 'a@x.test' never matches 'ba@x.test'), counting by table
  4. records the counts in `erasure_log` (no identifiers)

then rewrites raw.duckdb once for the whole run (DuckDB keeps deleted values in the file through DELETE,
CHECKPOINT and VACUUM; only a copy into a new file drops them: cdc/byte_control.py), and rebuilds
staging from raw, so `stg_users`, `ev_stg_users` and the raw views hold nothing of the person.
Identifiers are never printed, logged or stored in a table: the summary is counts, and people are
"user A", "user B" in the order of the --user-id arguments. `erasure_log` keeps the user_id: it is the
suppression list (a person who comes back through a restore is erased again).
`python -m cdc.proof` checks the result against the request file.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from cdc import staging

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
RAW = OUT / "raw.duckdb"
STATUS = OUT / "capture.status.json"
PID = OUT / "capture.pid"
USER_KEY = "cast(json_extract_string(key, '$.user_id') as bigint)"
PERSONAL = {"emails": "email", "full_names": "full_name"}  # request-file field -> column of `users`


def request_path(user_id: int) -> Path:
    return OUT / f"erasure-request-{user_id}.json"


def variants(value: str) -> list[str]:
    """How raw's JSON text can hold a string: as it is, and with JSON escapes (ASCII or not)."""
    return list(dict.fromkeys([value, json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]]))


def needles(request: dict) -> list[tuple[str, str]]:
    """(label, text) for every string to search for. A label names the identifier ('email#0',
    'full_name#1'), never its value; one identifier can have several texts (JSON escapes)."""
    found = []
    for field, column in PERSONAL.items():
        for i, value in enumerate(request.get(field, [])):
            found += [(f"{column}#{i}", text) for text in variants(value)]
    return found


def label(i: int) -> str:
    """How a person is named in output: 'user A', 'user B', in the order they were given."""
    return f"user {chr(ord('A') + i)}"


def identifiers(request: dict) -> list[dict]:
    """One entry per e-mail or name: its label, whether case is ignored, the value, and the JSON texts
    (with quotes) the value takes in a `row` payload."""
    found = []
    for field, column in PERSONAL.items():
        for i, value in enumerate(request.get(field, [])):
            quoted = list(dict.fromkeys([json.dumps(value), json.dumps(value, ensure_ascii=False)]))
            found.append(
                {"label": f"{column}#{i}", "ci": column == "email", "value": value, "quoted": quoted}
            )
    return found


def quoted_needles(request: dict) -> list[tuple[str, bool]]:
    """[(JSON-quoted text, case-insensitive)] for delete_by_identifier."""
    return list(dict.fromkeys((q, i["ci"]) for i in identifiers(request) for q in i["quoted"]))


def read_request(path: Path) -> dict:
    return json.loads(Path(path).read_text())


def write_request(user_id: int, found: dict[str, list[str]]) -> Path:
    path = request_path(user_id)
    if path.exists():  # keep what an earlier, unfinished run collected
        for field in PERSONAL:
            found[field] = sorted(set(found[field]) | set(read_request(path).get(field, [])))
    OUT.mkdir(exist_ok=True)
    path.write_text(
        json.dumps({"user_id": user_id, "requested_at": datetime.now(UTC).isoformat(), **found}, indent=1)
    )
    path.chmod(0o600)
    return path


def collect(con, user_ids: list[int]) -> dict[int, dict[str, list[str]]]:
    """Every distinct e-mail and name that raw holds for each user_id, in memory."""
    found = {uid: {field: set() for field in PERSONAL} for uid in user_ids}
    cols = ", ".join(f"""json_extract_string("row", '$.{c}')""" for c in PERSONAL.values())
    for uid, *values in con.execute(
        f"select distinct {USER_KEY}, {cols} from raw_changes "
        f"where tbl = 'users' and list_contains(?, {USER_KEY})",
        [user_ids],
    ).fetchall():
        for field, value in zip(PERSONAL, values, strict=True):
            if value:  # never an empty string: it is found in every row
                found[uid][field].add(value)
    return {uid: {f: sorted(v) for f, v in fields.items()} for uid, fields in found.items()}


def capture_running() -> str | None:
    """Why capture counts as running, or None."""
    try:
        pid = int(PID.read_text())
        os.kill(pid, 0)
        return f"capture runs (pid {pid} in out/capture.pid)"
    except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
        pass
    pids = subprocess.run(
        ["pgrep", "-f", r"python.* cdc\.capture"], capture_output=True, text=True
    ).stdout.split()
    if pids:
        return f"a capture process runs (pid {pids[0]})"
    try:
        status = json.loads(STATUS.read_text())
    except (FileNotFoundError, ValueError):
        return None
    if status.get("state") in ("streaming", "snapshot") and time.time() - status.get("updated", 0) < 10:
        return "out/capture.status.json says capture is streaming"
    return None


def delete_by_key(con, user_id: int) -> int:
    return len(
        con.execute(
            f"delete from raw_changes where tbl = 'users' and {USER_KEY} = ? returning 1", [user_id]
        ).fetchall()
    )


def delete_by_identifier(con, matches: list[tuple[str, bool]]) -> dict[str, int]:
    """Delete every row whose `row` text holds one of the identifiers as a whole JSON value.

    `matches` is [(text, case_insensitive)], the text being the value as json.dumps writes it, quotes
    included. A name inside a longer name or an address inside a longer address does not match.
    Returns the counts by table."""
    if not matches:
        return {}
    where, params = [], []
    for text, ci in matches:
        where.append('strpos(lower("row"::varchar), ?) > 0' if ci else 'strpos("row"::varchar, ?) > 0')
        params.append(text.lower() if ci else text)
    counts: dict[str, int] = {}
    sql = f"delete from raw_changes where {' or '.join(where)} returning tbl"
    for (tbl,) in con.execute(sql, params).fetchall():
        counts[tbl] = counts.get(tbl, 0) + 1
    return counts


def rewrite_raw(path: Path = RAW) -> dict:
    """Copy raw into a new file next to it and replace the old file with the copy.

    ATTACH a new file in the same directory, COPY FROM DATABASE, DETACH, fsync, then os.replace (atomic
    on one filesystem). The old file's write-ahead log is removed before the replace, so no log is ever
    replayed against the new file, and nothing of the old file is kept. Needs free space for a second
    copy while it runs. Capture must be stopped. Returns seconds, sizes and counts, never values."""
    started = time.time()
    path = Path(path)
    why = capture_running()
    if why:
        raise SystemExit(f"refused: {why}. Stop capture first (DuckDB takes one writer).")
    new = path.with_name(f"{path.name}.rewrite")
    old_wal, new_wal = (f.with_name(f"{f.name}.wal") for f in (path, new))
    for leftover in (new, new_wal):
        leftover.unlink(missing_ok=True)  # an earlier run that died before the replace
    bytes_before = path.stat().st_size
    try:
        con = duckdb.connect(str(path))
    except duckdb.IOException:
        raise SystemExit(f"refused: {path.name} is held by another process; stop capture first") from None
    try:
        con.execute("checkpoint")  # folds the old file's write-ahead log into it
        name = con.execute("select current_database()").fetchone()[0]
        con.execute("attach '" + str(new).replace("'", "''") + "' as rewritten")
        con.execute(f'copy from database "{name}" to rewritten')
        tables = [
            r[0]
            for r in con.execute(
                "select table_name from information_schema.tables"
                " where table_catalog = ? and table_schema = 'main' and table_type = 'BASE TABLE'",
                [name],
            ).fetchall()
        ]
        for table in tables:  # the copy is complete before the old file goes
            old_n = con.execute(f'select count(*) from "{name}".main."{table}"').fetchone()[0]
            new_n = con.execute(f'select count(*) from rewritten.main."{table}"').fetchone()[0]
            if old_n != new_n:
                raise SystemExit(f"refused to replace {path.name}: the copy of {table} differs in row count")
        con.execute("detach rewritten")
    except BaseException:
        con.close()
        new.unlink(missing_ok=True)
        new_wal.unlink(missing_ok=True)
        raise
    con.close()
    if new_wal.exists():
        new.unlink(missing_ok=True)
        new_wal.unlink(missing_ok=True)
        raise SystemExit("refused to replace: the new file still has a write-ahead log after DETACH")
    wal_removed = int(old_wal.exists())
    old_wal.unlink(missing_ok=True)
    fd = os.open(new, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(new, path)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)  # the rename itself
    finally:
        os.close(dir_fd)
    beside = [f.name for f in path.parent.glob(f"{path.name}.*")]
    if beside:
        raise SystemExit(f"{len(beside)} file(s) left beside {path.name} after the rewrite")
    return {
        "seconds": round(time.time() - started, 1),
        "bytes_before": bytes_before,
        "bytes_after": path.stat().st_size,
        "tables_row_counts_equal": len(tables),
        "old_wal_files_removed": wal_removed,
        "files_left_beside_raw": len(beside),
    }


def erase(user_ids: list[int], force: bool = False, rewrite: bool = True) -> dict:
    started = time.time()
    why = capture_running()
    if why:
        raise SystemExit(
            f"refused: {why}. Stop capture first (DuckDB takes one writer), then run this again."
        )
    try:
        con = duckdb.connect(str(RAW))
    except duckdb.IOException:
        raise SystemExit("refused: out/raw.duckdb is held by another process; stop capture first") from None
    con.execute("set TimeZone = 'UTC'")
    ids = list(dict.fromkeys(user_ids))
    who = {uid: label(i) for i, uid in enumerate(ids)}
    latest = dict(
        con.execute(
            f"select {USER_KEY} as u, op from raw_changes"
            f" where tbl = 'users' and list_contains(?, {USER_KEY})"
            " qualify row_number() over (partition by u order by commit_lsn desc, seq_in_txn desc) = 1",
            [ids],
        ).fetchall()
    )
    unknown = [who[u] for u in ids if u not in latest]
    if unknown:
        raise SystemExit(f"refused: raw holds no change for {', '.join(unknown)}; nothing to erase")
    alive = [u for u in ids if latest[u] != "D"]
    if alive and not force:
        raise SystemExit(
            f"refused: the latest raw change of {', '.join(who[u] for u in alive)} is not a delete. The "
            "product deletes the person first, then the platform erases (0012); --force overrides"
        )
    found = collect(con, ids)
    for uid in ids:
        write_request(uid, found[uid])
    log = {}
    con.execute(
        "create table if not exists erasure_log (user_id bigint, erased_at timestamptz, rows_deleted json,"
        " forced boolean, identifiers json)"
    )
    steps = {}
    con.execute("begin")
    try:
        for uid in ids:
            mark = time.time()
            request = read_request(request_path(uid))
            by_key = delete_by_key(con, uid)
            by_identifier = delete_by_identifier(con, quoted_needles(request))
            deleted = {"raw_changes": {"by_key_users": by_key, "by_identifier": by_identifier}}
            counts = {f: len(request[f]) for f in PERSONAL}
            con.execute(
                "insert into erasure_log values (?, now(), ?, ?, ?)",
                [uid, json.dumps(deleted), uid in alive, json.dumps(counts)],
            )
            log[who[uid]] = {
                "identifiers": counts,
                "rows_deleted": deleted,
                "was_deleted_in_product": uid not in alive,
                # other people's rows deleted because they carry the same name or address
                "users_rows_of_other_user_ids_matched": by_identifier.get("users", 0),
            }
            steps[who[uid]] = round(time.time() - mark, 1)
        con.execute("commit")
    except BaseException:
        con.execute("rollback")
        raise
    finally:
        con.close()  # checkpoints raw; staging reads it next
    rewritten = rewrite_raw() if rewrite else None  # once for the run, not once per user
    mark = time.time()
    built = staging.rebuild(RAW, staging.STAGING)
    return {
        "users": log,
        "raw_delete_seconds_per_user": steps,
        "raw_rewrite": rewritten,
        "staging_rebuild_seconds": round(time.time() - mark, 1),
        "staging": {k: built[k] for k in ("streamed_rows_in_raw", "streamed_rows_after_dedup")},
        "seconds": round(time.time() - started, 1),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument(
        "--user-id", type=int, action="append", required=True, help="repeat for several people"
    )
    parser.add_argument("--force", action="store_true", help="erase a user the product has not deleted")
    parser.add_argument(
        "--no-rewrite", action="store_true", help="skip the rewrite of raw.duckdb (measurements only)"
    )
    args = parser.parse_args()
    print(json.dumps(erase(args.user_id, args.force, not args.no_rewrite), indent=2, default=str))


if __name__ == "__main__":
    main()
