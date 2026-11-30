"""The contract check on a schema change (0013), run by capture on pgoutput's Relation messages.

A Relation message arrives before the first change to a table after the table's definition
changed (and once per table when a replication session starts), so a schema change shows in the
stream only at the next write to that table. For every new column list capture:

  1. builds an "observed" ODCS contract for the table from the Relation's columns (names, type
     oids, key flags) and the catalog's NOT NULL flags;
  2. compares it with the committed contract in models/contracts/ using the real tool, the
     version CI pins: `datacontract breaking <committed> <observed>`; a non-zero exit is breaking;
  3. records the decision in `contract_decisions` (raw.duckdb) with the commit position of the
     transaction that carried the first change. Breaking, or a check that failed to run, puts the
     table in quarantine: raw keeps appending, staging stops applying that table from that
     position, and the other tables carry on (staging.py reads the table).

The committed contract describes the source table; the stream carries the columns the
publication listed when capture started. Both sides are cut to the same table, and the committed
side to those published columns, so a column the publication leaves out (users.last_seen_at)
is not reported as removed. The list is fixed at the start, not read again at each check: a
rename changes the publication's list too, and re-reading it would hide the rename.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONTRACT = ROOT / "models" / "contracts" / "product-database.odcs.yaml"
TOOL = ["uvx", "--from", "datacontract-cli==1.2.6", "datacontract", "breaking"]

SCHEMA = """
create table if not exists contract_decisions (
    decided_at timestamptz, seen_at timestamptz, tbl varchar, signature varchar, columns json,
    verdict varchar, breaking boolean, check_seconds double, first_dml_commit_lsn bigint,
    first_dml_commit_ts timestamptz, detail json);
"""

# type oid -> (ODCS logicalType, physicalType) as the contract writes them
TYPES = {
    20: ("integer", "bigint"), 23: ("integer", "int"), 21: ("integer", "smallint"),
    25: ("string", "text"), 1043: ("string", "varchar"), 16: ("boolean", "boolean"),
    1184: ("timestamp", "timestamptz"), 1114: ("timestamp", "timestamp"), 1082: ("date", "date"),
    701: ("number", "double precision"), 700: ("number", "real"),
}  # fmt: skip
NUMERIC = 1700


def column_type(oid: int, typmod: int) -> tuple[str, str]:
    if oid == NUMERIC:
        if typmod > 4:  # numeric(p, s) keeps ((p << 16) | s) + 4 as its type modifier
            return "number", f"numeric({((typmod - 4) >> 16) & 0xFFFF},{(typmod - 4) & 0xFFFF})"
        return "number", "numeric"
    return TYPES.get(oid, ("string", f"oid:{oid}"))


def signature(rel) -> str:
    return json.dumps([[c.name, c.type_oid, c.type_mod, c.is_key] for c in rel.columns])


def committed(table: str, carried: list[str] | None = None) -> dict:
    """The committed contract cut to one table, and to the columns the stream carries."""
    doc = yaml.safe_load(CONTRACT.read_text())
    doc["schema"] = [t for t in doc["schema"] if t["name"] == table]
    if carried is not None:
        for t in doc["schema"]:
            t["properties"] = [p for p in t["properties"] if p["name"] in carried]
    return doc


def observed(table: str, rel, notnull: set[str]) -> dict:
    """An ODCS contract for the table as the Relation message describes it."""
    doc = committed(table)
    props = []
    for col in rel.columns:
        logical, physical = column_type(col.type_oid, col.type_mod)
        prop = {"name": col.name, "logicalType": logical, "physicalType": physical}
        if col.is_key:
            prop["primaryKey"] = True
        if col.is_key or col.name in notnull:
            prop["required"] = True
        props.append(prop)
    doc["schema"] = [{"name": table, "physicalName": f"public.{table}", "physicalType": "table",
                      "properties": props}]  # fmt: skip
    return doc


def parse(output: str) -> list[dict]:
    """The rows of the tool's change table: level, kind, path, message."""
    rows = []
    for line in output.splitlines():
        cells = [c.strip() for c in line.split("│")]
        if len(cells) >= 7 and cells[1] in ("ERROR", "WARNING", "INFO"):
            rows.append({"level": cells[1], "kind": cells[2], "path": cells[3], "message": cells[-2]})
    return rows


def run_tool(before: dict, after: dict) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        a, b = Path(tmp, "committed.odcs.yaml"), Path(tmp, "observed.odcs.yaml")
        a.write_text(yaml.safe_dump(before, sort_keys=False))
        b.write_text(yaml.safe_dump(after, sort_keys=False))
        started = time.time()
        env = {**os.environ, "COLUMNS": "240", "NO_COLOR": "1"}
        proc = subprocess.run([*TOOL, str(a), str(b)], capture_output=True, text=True, env=env, timeout=300)
        seconds = round(time.time() - started, 2)
    changes = parse(proc.stdout)
    return {"exit_code": proc.returncode, "seconds": seconds, "changes": changes,
            "stderr": proc.stderr.strip()[-300:]}  # fmt: skip


def decide(table: str, rel, notnull: set[str], carried: list[str] | None) -> dict:
    """Run the check. Exit 0 accepts; exit 1 is breaking; anything else fails closed."""
    result = run_tool(committed(table, carried), observed(table, rel, notnull))
    code = result["exit_code"]
    serious = [c for c in result["changes"] if c["level"] != "INFO"]
    if code == 0:
        verdict, breaking = "accept", False
    elif code == 1:
        verdict, breaking = "quarantine", True
    else:
        verdict, breaking = "quarantine", None  # the check itself failed: do not guess
    return {"verdict": verdict, "breaking": breaking, "exit_code": code, "seconds": result["seconds"],
            "breaking_changes": [f"{c['kind']} {c['path']}: {c['message']}" for c in serious],
            "info_changes": len(result["changes"]) - len(serious), "stderr": result["stderr"]}  # fmt: skip


def warm() -> float:
    """Run the tool once on identical files, so the first real check does not pay for the install."""
    doc = committed("accounts")
    result = run_tool(doc, copy.deepcopy(doc))
    if result["exit_code"] != 0:
        raise SystemExit(f"datacontract breaking does not run here: {result['stderr']}")
    return result["seconds"]


class Watch:
    """Hooked to the decoder's Relation messages; writes a decision for each new column list."""

    def __init__(self, con, ctl, carried: dict[str, list[str]], offset: float = 0.0):
        self.con, self.ctl, self.carried, self.offset = con, ctl, carried, offset
        self.known = {
            tbl: sig
            for tbl, sig in con.execute(
                "select tbl, signature from contract_decisions "
                "qualify row_number() over (partition by tbl order by decided_at desc) = 1"
            ).fetchall()
        }
        self.pending: list[dict] = []
        self.recent: list[dict] = []

    def now(self) -> datetime:
        from datetime import UTC

        return datetime.fromtimestamp(time.time() + self.offset, UTC)

    def notnull(self, table: str) -> set[str]:
        with self.ctl.cursor() as c:
            c.execute(
                "select attname from pg_attribute where attrelid = %s::regclass and attnum > 0"
                " and not attisdropped and attnotnull",
                [f"public.{table}"],
            )
            return {r[0] for r in c.fetchall()}

    def on_relation(self, rel) -> None:
        sig = signature(rel)
        if self.known.get(rel.table) == sig:
            return
        seen = self.now()
        d = decide(rel.table, rel, self.notnull(rel.table), self.carried.get(rel.table))
        d.update(tbl=rel.table, signature=sig, columns=[c.name for c in rel.columns], seen_at=seen,
                 decided_at=self.now())  # fmt: skip
        self.known[rel.table] = sig
        self.pending.append(d)

    def commit(self, txn) -> list[dict]:
        """The transaction that carried the Relation is complete: record where the change started."""
        done, self.pending = self.pending, []
        for d in done:
            self.con.execute(
                "insert into contract_decisions values (?,?,?,?,?,?,?,?,?,?,?)",
                [d["decided_at"], d["seen_at"], d["tbl"], d["signature"], json.dumps(d["columns"]),
                 d["verdict"], d["breaking"], d["seconds"], txn.commit_lsn, txn.commit_ts,
                 json.dumps({k: d[k] for k in ("exit_code", "breaking_changes", "info_changes", "stderr")})],
            )  # fmt: skip
            self.recent = (
                self.recent
                + [
                    {
                        "tbl": d["tbl"],
                        "verdict": d["verdict"],
                        "decided_at": d["decided_at"].isoformat(),
                        "first_dml_commit_lsn": txn.commit_lsn,
                    }
                ]  # fmt: skip
            )[-20:]
        return done
