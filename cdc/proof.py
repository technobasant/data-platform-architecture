"""The proof query of an erasure (0012, docs/07): where does the platform still hold a person?

    uv run --group cdc python -m cdc.proof --request out/erasure-request-123.json [--checkpoint] [--pg-heap]

`--request` can be repeated (one file per person; they are "user A", "user B" in that order). The
identifiers come from the request files and are only searched for: the output is counts, as JSON, never
a value and never a user_id.

  duckdb    out/raw.duckdb and out/staging.duckdb, every base table and VARCHAR/JSON column from
            information_schema: rows where a column equals an identifier or holds it as a whole JSON
            value (with its quotes; e-mail without regard to case), and the rows keyed to the user_id
            in the tables of the users entity. Facts that only carry `user_id` (events) are listed
            apart, as are the erasure records (`erasure_log`, `audit`: keys only, by design)
  bytes     every out/*.duckdb and out/*.duckdb.wal, out/capture.log, out/scripted.json and the files
            under out/tmp, read as raw bytes: occurrences of each identifier (substring, so another
            person's longer name or address can add to a count). A DuckDB file is compressed: a 0 there
            is not proof of absence, and the output says so (`positive_control`). With --checkpoint:
            CHECKPOINT and VACUUM on each file first, then counted again
  request   the request files themselves: the ticket exists until the drill deletes it after the proof
  postgres  the primary (and the replica, when running): rows for the user_id in `users`, and the number
            of files in pg_wal holding the e-mail bytes (grep inside the container, the identifier on its
            standard input, never on a command line). With --pg-heap: the heap and index files of `users`
            after CHECKPOINT, after VACUUM and after VACUUM FULL, with a live user's e-mail as the control

A row with the counts is appended to `audit` in raw.duckdb (when nothing else holds the file).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from cdc import erase

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
COMPOSE = HERE / "compose.yml"
FILES = {"raw.duckdb": OUT / "raw.duckdb", "staging.duckdb": OUT / "staging.duckdb"}
ENTITY_TABLES = ("stg_users", "ev_stg_users")  # tables of the users entity that are keyed by user_id
CHUNK = 64 * 2**20
NO_CONTROL = "no positive control: compressed"


# ---- duckdb rows -----------------------------------------------------------------------------


def register(requests: list[dict]) -> tuple[list[str], list[list[tuple[bool, int, list[int]]]]]:
    """Query parameters for every identifier of every request: (ci, value position, quoted positions)."""
    params: list[str] = []
    per_request = []
    for request in requests:
        entries = []
        for ident in erase.identifiers(request):
            ci = ident["ci"]
            params.append(ident["value"].lower() if ci else ident["value"])
            value_at = len(params)
            quoted_at = []
            for text in ident["quoted"]:
                params.append(text.lower() if ci else text)
                quoted_at.append(len(params))
            entries.append((ci, value_at, quoted_at))
        per_request.append(entries)
    return params, per_request


def predicate(column: str, entries: list[tuple[bool, int, list[int]]]) -> str:
    """True when the column equals an identifier or holds it as a whole JSON value."""
    parts = []
    for ci, value_at, quoted_at in entries:
        expr = f'lower("{column}"::varchar)' if ci else f'"{column}"::varchar'
        parts.append(f"{expr} = ${value_at}")
        parts += [f"strpos({expr}, ${q}) > 0" for q in quoted_at]
    return "(" + " or ".join(parts) + ")"


def scan_duckdb(path: Path, requests: list[dict], labels: list[str]) -> dict:
    """Per person: per table and column the rows holding an identifier, and the rows keyed to user_id."""
    con = duckdb.connect(str(path), read_only=True)
    try:
        tables = [
            r[0]
            for r in con.execute(
                "select table_name from information_schema.tables"
                " where table_type = 'BASE TABLE' and table_schema = 'main' order by 1"
            ).fetchall()
        ]
        columns: dict[str, list[tuple[str, str]]] = {t: [] for t in tables}
        for t, c, typ in con.execute(
            "select table_name, column_name, upper(data_type) from information_schema.columns"
            " where table_schema = 'main' order by table_name, ordinal_position"
        ).fetchall():
            if t in columns:
                columns[t].append((c, typ))
        params, entries = register(requests)
        out = {
            lab: {"tables": {}, "keyed_rows": {}, "erasure_records": {}, "facts_carrying_user_id": {}}
            for lab in labels
        }
        for t in tables:
            text_cols = [c for c, typ in columns[t] if typ in ("VARCHAR", "JSON")]
            selects: list[str] = []
            layout: list[tuple[str, str | None]] = []
            for lab, ents in zip(labels, entries, strict=True):
                if not (ents and text_cols):
                    continue
                selects.append(
                    "count(*) filter (where " + " or ".join(predicate(c, ents) for c in text_cols) + ")"
                )
                layout.append((lab, None))
                for c in text_cols:
                    selects.append(f"count(*) filter (where {predicate(c, ents)})")
                    layout.append((lab, c))
            if selects:
                row = con.execute(f'select {", ".join(selects)} from "{t}"', params).fetchone() or ()
                for (lab, c), n in zip(layout, row, strict=True):
                    entry = out[lab]["tables"].setdefault(t, {"rows_any_column": 0, "columns": {}})
                    if c is None:
                        entry["rows_any_column"] = n
                    else:
                        entry["columns"][c] = n
            names = {c for c, _ in columns[t]}
            for lab, request in zip(labels, requests, strict=True):
                uid = request["user_id"]
                if {"tbl", "key"} <= names:
                    n = con.execute(
                        f"select count(*) from \"{t}\" where tbl = 'users' and {erase.USER_KEY} = ?", [uid]
                    ).fetchone()[0]
                    out[lab]["keyed_rows"][f"{t} (tbl = users)"] = n
                elif t == "erasure_log":
                    n = con.execute(f'select count(*) from "{t}" where user_id = ?', [uid]).fetchone()[0]
                    out[lab]["erasure_records"][t] = n
                elif t == "audit":
                    if "subject" in names:
                        n = con.execute(f'select count(*) from "{t}" where subject = ?', [lab]).fetchone()[0]
                        out[lab]["erasure_records"][t] = n
                elif "user_id" in names:
                    n = con.execute(f'select count(*) from "{t}" where user_id = ?', [uid]).fetchone()[0]
                    bucket = "keyed_rows" if t in ENTITY_TABLES else "facts_carrying_user_id"
                    out[lab][bucket][t] = n
        return {"tables_checked": len(tables), "per_user": out}
    finally:
        con.close()


# ---- bytes -----------------------------------------------------------------------------------


def byte_groups() -> dict[str, list[Path]]:
    """The places read as bytes: name -> files."""
    groups: dict[str, list[Path]] = {}
    for p in sorted(OUT.glob("*.duckdb")) + sorted(OUT.glob("*.duckdb.wal")):
        groups[p.name] = [p]
    for name in ("capture.log", "scripted.json"):
        if (OUT / name).exists():
            groups[name] = [OUT / name]
    tmp = OUT / "tmp"
    groups["tmp/"] = [f for f in sorted(tmp.rglob("*")) if f.is_file()] if tmp.exists() else []
    return groups


def count_bytes(path: Path, patterns: list[tuple[bytes, bool]]) -> list[int]:
    """Occurrences of each (pattern, ignore case) in the file, read in chunks."""
    longest = max((len(p) for p, _ in patterns), default=1)
    totals = [0] * len(patterns)
    any_ci = any(ci for _, ci in patterns)
    carry = b""
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            buf = carry + chunk
            low, low_carry = (buf.lower(), carry.lower()) if any_ci else (b"", b"")
            for i, (p, ci) in enumerate(patterns):
                if ci:
                    totals[i] += low.count(p) - low_carry.count(p)
                else:  # what lies wholly in the carry was counted with the chunk before
                    totals[i] += buf.count(p) - carry.count(p)
            carry = buf[-(longest - 1) :] if longest > 1 else b""
    return totals


def control_note(name: str) -> str:
    if name.endswith(".duckdb"):
        return NO_CONTROL
    if name.endswith(".wal"):
        return "write-ahead log records are not compressed"
    return "plain text"


def scan_bytes(requests: list[dict], labels: list[str]) -> dict:
    patterns: list[tuple[int, str, bytes, bool]] = []
    for ri, request in enumerate(requests):
        for label, text in erase.needles(request):
            ci = label.startswith("email")
            raw = text.lower().encode() if ci else text.encode()
            if (ri, label, raw, ci) not in patterns:
                patterns.append((ri, label, raw, ci))
    result = {}
    for name, files in byte_groups().items():
        totals = [0] * len(patterns)
        for f in files:
            for i, n in enumerate(count_bytes(f, [(p, ci) for _, _, p, ci in patterns])):
                totals[i] += n
        per_user = {}
        for ri, lab in enumerate(labels):
            mine = {label: n for (r, label, _, _), n in zip(patterns, totals, strict=True) if r == ri}
            per_user[lab] = mine | {"total": sum(mine.values())}
        result[name] = {
            "files": len(files),
            "bytes_in_files": sum(f.stat().st_size for f in files),
            "positive_control": control_note(name),
            "per_user": per_user,
        }
    return result


def checkpoint_all() -> dict:
    done = {}
    for name, path in FILES.items():
        if not path.exists():
            continue
        con = duckdb.connect(str(path))
        steps = {}
        try:
            con.execute("checkpoint")
            steps["checkpoint"] = "ok"
            try:
                con.execute("vacuum")
                steps["vacuum"] = "accepted"
            except duckdb.Error as e:
                steps["vacuum"] = f"{type(e).__name__}"
            con.execute("checkpoint")
        finally:
            con.close()
        done[name] = steps
    return done


def request_files(requests: list[dict], labels: list[str]) -> dict:
    return {
        "per_user": {
            lab: int(erase.request_path(r["user_id"]).exists())
            for lab, r in zip(labels, requests, strict=True)
        },
        "request_files_in_out": len(list(OUT.glob("erasure-request-*.json"))),
        "note": "the ticket: read by this proof, deleted by the drill after it",
    }


# ---- postgres --------------------------------------------------------------------------------

DATA_DIR = 'd=$(psql -U postgres -Atc "show data_directory"); '
WAL_FILES = DATA_DIR + 'cd "$d/pg_wal" && grep -l -a FLAGS -F -f - 0* 2>/dev/null | wc -l'
WAL_TOTAL = DATA_DIR + 'ls "$d/pg_wal" | grep -c "^0"'
HEAP = DATA_DIR + 'cd "$d" && grep -a -o FLAGS -F -f - "$1" "$1".[0-9]* 2>/dev/null | wc -l'


def compose(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE), "--profile", "replica", *args],
        input=stdin,
        capture_output=True,
        text=True,
    )


def psql(svc: str, sql: str) -> str:
    return compose("exec", "-T", svc, "psql", "-U", "postgres", "-Atqc", sql).stdout.strip()


def running_nodes() -> set[str]:
    return set(compose("ps", "--status", "running", "--services").stdout.split()) & {"primary", "replica"}


def grep_count(svc: str, snippet: str, texts: list[str], ci: bool, *args: str) -> int:
    """Run a grep snippet in the container; the identifiers go in on stdin, never on a command line."""
    if not texts:
        return 0
    script = snippet.replace("FLAGS", "-i" if ci else "")
    done = compose("exec", "-T", svc, "sh", "-c", script, "sh", *args, stdin="".join(f"{t}\n" for t in texts))
    out = done.stdout.strip()
    return int(out) if out.isdigit() else -1


def plain_texts(request: dict, email: bool) -> list[str]:
    return [t for label, t in erase.needles(request) if label.startswith("email") == email]


def postgres(requests: list[dict], labels: list[str]) -> dict:
    nodes = running_nodes()
    out: dict = {svc: "not running" for svc in ("primary", "replica")}
    for svc in sorted(nodes):
        total = compose("exec", "-T", svc, "sh", "-c", WAL_TOTAL).stdout.strip()
        per_user = {}
        for lab, request in zip(labels, requests, strict=True):
            rows = psql(svc, f"select count(*) from users where user_id = {int(request['user_id'])}")
            held = grep_count(svc, WAL_FILES, plain_texts(request, True), True)
            per_user[lab] = {
                "users_rows_for_user_id": int(rows) if rows.isdigit() else rows,
                "pg_wal_files_holding_the_email": held,
            }
        out[svc] = {"pg_wal_files": int(total) if total.isdigit() else total, "per_user": per_user}
    return out


def settle() -> dict:
    """Get what the nodes hold in memory into their files: CHECKPOINT on the primary, wait for the replica
    to replay it, CHECKPOINT (a restartpoint) on the replica."""
    nodes = running_nodes()
    info: dict = {}
    if "primary" not in nodes:
        return info
    psql("primary", "checkpoint")
    if "replica" in nodes:
        target = psql("primary", "select pg_current_wal_lsn()")
        started = time.time()
        while time.time() - started < 180:
            try:
                if (
                    float(psql("replica", f"select pg_wal_lsn_diff('{target}', pg_last_wal_replay_lsn())"))
                    <= 0
                ):
                    break
            except ValueError:
                pass
            time.sleep(2)
        info["replica_replay_wait_seconds"] = round(time.time() - started, 1)
        psql("replica", "checkpoint")
    return info


def heap_hits(svc: str, heap: str, indexes: list[str], request: dict) -> dict:
    def hits(path: str) -> dict:
        return {
            "email": grep_count(svc, HEAP, plain_texts(request, True), True, path),
            "full_name": grep_count(svc, HEAP, plain_texts(request, False), False, path),
        }

    parts = [hits(i) for i in indexes]
    return {
        "heap_file": hits(heap),
        "index_files": {k: sum(p[k] for p in parts) for k in ("email", "full_name")},
    }


def pg_heap_steps(requests: list[dict], labels: list[str]) -> dict:
    """Occurrences of the identifiers in the heap and index files of `users`, on the primary and the
    replica: now, after VACUUM users, after VACUUM FULL users. A live user's e-mail is the control."""
    nodes = running_nodes()
    if "primary" not in nodes:
        return {"primary": "not running"}
    control = {"user_id": 0, "emails": [psql("primary", "select email from users order by user_id limit 1")]}

    def measure() -> dict:
        out: dict = settle()
        for svc in sorted(nodes):
            heap = psql(svc, "select pg_relation_filepath('users')")
            indexes = psql(
                svc,
                "select pg_relation_filepath(indexrelid) from pg_index where indrelid = 'users'::regclass",
            ).split()
            per_user = {
                lab: heap_hits(svc, heap, indexes, r) for lab, r in zip(labels, requests, strict=True)
            }
            per_user["control_live_user"] = heap_hits(svc, heap, indexes, control)
            out[svc] = per_user
        return out

    steps = {"now": measure()}
    psql("primary", "vacuum users")
    steps["after_vacuum_users"] = measure()
    psql("primary", "vacuum full users")
    steps["after_vacuum_full_users"] = measure()
    return steps


# ---- the proof -------------------------------------------------------------------------------


def compact(scan: dict, bytes_found: dict, lab: str) -> dict:
    """What the audit row keeps: the counts that matter, no values and no ids."""
    hits = {
        t: v["rows_any_column"] for t, v in scan["per_user"][lab]["tables"].items() if v["rows_any_column"]
    }
    return {"tables_holding_identifiers": hits, "keyed_rows": scan["per_user"][lab]["keyed_rows"]}


def write_audit(rows: dict, bytes_found: dict, labels: list[str], checkpointed: bool) -> str:
    try:
        con = duckdb.connect(str(FILES["raw.duckdb"]))
    except duckdb.IOException:
        return "not written: raw.duckdb is held by another process"
    try:
        cols = {
            r[0]
            for r in con.execute(
                "select column_name from information_schema.columns where table_name = 'audit'"
            ).fetchall()
        }
        if "user_id" in cols:  # an earlier layout kept the id; the audit names people "user A", "user B"
            con.execute("drop table audit")
        con.execute(
            "create table if not exists audit (checked_at timestamptz, subject varchar,"
            " checkpointed boolean, counts json)"
        )
        for lab in labels:
            counts = {name: compact(scan, bytes_found, lab) for name, scan in rows.items()}
            counts["bytes"] = {f: v["per_user"][lab]["total"] for f, v in bytes_found.items()}
            con.execute("insert into audit values (now(), ?, ?, ?)", [lab, checkpointed, json.dumps(counts)])
    finally:
        con.close()
    return "row appended to raw.duckdb audit (subject = user A, B, ...)"


def prove(requests: list[dict], labels: list[str] | None = None, do_checkpoint: bool = False) -> dict:
    labels = labels or [erase.label(i) for i in range(len(requests))]
    started = time.time()
    rows = {name: scan_duckdb(path, requests, labels) for name, path in FILES.items() if path.exists()}
    bytes_found = scan_bytes(requests, labels)
    result: dict = {
        "checked_at": datetime.now(UTC).isoformat(),
        "duckdb_rows": rows,
        "bytes": {"as_found": bytes_found},
        "request_files": request_files(requests, labels),
    }
    if do_checkpoint:
        result["checkpoint"] = checkpoint_all()
        result["bytes"]["after_checkpoint"] = scan_bytes(requests, labels)
    result["postgres"] = postgres(requests, labels)
    result["seconds"] = round(time.time() - started, 1)
    result["audit"] = write_audit(rows, bytes_found, labels, do_checkpoint)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--request", action="append", required=True, help="erasure request file (repeatable)")
    parser.add_argument(
        "--checkpoint", action="store_true", help="CHECKPOINT and VACUUM each file, count again"
    )
    parser.add_argument(
        "--pg-heap", action="store_true", help="also CHECKPOINT, VACUUM and VACUUM FULL users"
    )
    args = parser.parse_args()
    requests = [erase.read_request(Path(p)) for p in args.request]
    labels = [erase.label(i) for i in range(len(requests))]
    result = prove(requests, labels, args.checkpoint)
    if args.pg_heap:
        result["postgres_heap"] = pg_heap_steps(requests, labels)
    print(json.dumps(result, indent=1, default=str))


if __name__ == "__main__":
    main()
