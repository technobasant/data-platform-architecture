"""Does DuckDB leave a deleted value in its file? A control experiment on a scratch file.

    uv run --group cdc python -m cdc.byte_control

In a fresh temporary directory (never out/), twice: once with `force_compression = 'uncompressed'`, once
with DuckDB's default compression. Each time a table of 10,000 synthetic rows holds one target e-mail in
three rows (in a column and again in a JSON text column, as raw_changes holds it). Steps, and after each
the occurrences of the target's bytes in the file and in its write-ahead log:

  insert, CHECKPOINT             the positive control: the bytes must be there, or a 0 later means nothing
  DELETE the three rows          (before and after the CHECKPOINT)
  VACUUM, CHECKPOINT
  copy into a new file           ATTACH, COPY FROM DATABASE, DETACH

Counts only. The target is synthetic; no real person is involved.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import duckdb

ROWS = 10_000
TARGET = "control.person@erasure-control.test"
REFERENCE = "user4242@example.test"  # a row that is never deleted: shows the file holds readable text at all


def count(path: Path, needle: str) -> int:
    if not path.exists():
        return 0
    data = path.read_bytes()
    return data.count(needle.encode())


def measure(path: Path) -> dict:
    wal = path.with_name(path.name + ".wal")
    return {
        "target_in_file": count(path, TARGET),
        "target_in_wal": count(wal, TARGET),
        "reference_in_file": count(path, REFERENCE),
        "file_bytes": path.stat().st_size,
    }


def run_mode(mode: str, tmp: Path) -> dict:
    path = tmp / f"lab_{mode}.duckdb"
    con = duckdb.connect(str(path))
    if mode == "uncompressed":
        con.execute("set force_compression = 'uncompressed'")
    setting = con.execute("select current_setting('force_compression')").fetchone()[0]
    con.execute("create table t (id bigint, email varchar, payload varchar)")
    con.execute(
        "insert into t select i, e,"
        ' \'{"user_id": \' || i || \', "email": "\' || e || \'", "full_name": "User \' || i || \'"}\''
        " from (select i, case when i in (5000, 5001, 5002) then ?"
        " else 'user' || i || '@example.test' end as e"
        f" from range(1, {ROWS + 1}) r(i))",
        [TARGET],
    )
    steps: dict = {}
    con.execute("checkpoint")
    steps["1_insert_checkpoint"] = measure(path)
    compression = [
        r[0]
        for r in con.execute(
            "select distinct compression from pragma_storage_info('t') order by 1"
        ).fetchall()
    ]
    deleted = con.execute("delete from t where email = ? returning 1", [TARGET]).fetchall()
    steps["2_delete_before_checkpoint"] = measure(path)
    con.execute("checkpoint")
    steps["3_delete_checkpoint"] = measure(path)
    con.execute("vacuum")
    con.execute("checkpoint")
    steps["4_vacuum_checkpoint"] = measure(path)
    name = con.execute("select current_database()").fetchone()[0]
    copy = tmp / f"copy_{mode}.duckdb"
    con.execute(f"attach '{copy}' as copy_db")
    con.execute(f"copy from database {name} to copy_db")
    con.execute("detach copy_db")
    steps["5_copy_to_new_file"] = measure(copy)
    left = con.execute("select count(*) from t where email = ?", [TARGET]).fetchone()[0]
    con.close()
    return {
        "force_compression_setting": setting,
        "segment_compression": compression,
        "rows": ROWS,
        "target_rows_deleted": len(deleted),
        "target_rows_left_in_table": left,
        "steps": steps,
    }


def run() -> dict:
    with tempfile.TemporaryDirectory(prefix="dpa-byte-control-") as d:
        tmp = Path(d)
        return {
            "duckdb": duckdb.__version__,
            "target_rows": 3,
            "uncompressed": run_mode("uncompressed", tmp),
            "default": run_mode("default", tmp),
        }


if __name__ == "__main__":
    print(json.dumps(run(), indent=1))
