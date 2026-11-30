"""The governance question for the data model, measured on Snowflake: the audit.

  audit  The auditor's question (Q13): who read personal data, by person, role and job, from the
         platform's own records: the columns tagged personal (SNOWFLAKE.ACCOUNT_USAGE.TAG_REFERENCES)
         joined to the columns every statement read (ACCESS_HISTORY, which records the base
         tables behind a view too). Readers are pseudonymised in the result, as on Databricks.

         Both views lag the statements by up to about three hours. Run the step again later: until
         the reads have landed, it says so instead of reporting an empty audit.

    python poc/snowflake/governance.py audit      # writes results/poc-snowflake-governance.json

Needs the connection variables of conn.py, and a role that can read the SNOWFLAKE database (it is
not granted here). The Databricks half's erasure-by-model step is not mirrored.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from conn import DATABASE, ROOT, Snowflake, SQLError, format_error, pseudonym, version, write_result  # noqa: E402

RESULT = ROOT / "results" / "poc-snowflake-governance.json"
WINDOW_DAYS = 90
PERSONAL = f"""
    SELECT UPPER(OBJECT_DATABASE || '.' || OBJECT_SCHEMA || '.' || OBJECT_NAME) AS table_name, COLUMN_NAME
    FROM SNOWFLAKE.ACCOUNT_USAGE.TAG_REFERENCES
    WHERE DOMAIN = 'COLUMN' AND TAG_DATABASE = '{DATABASE}' AND TAG_NAME = 'CLASS'
      AND TAG_VALUE = 'personal' AND OBJECT_DELETED IS NULL"""


def audit_query(window_days: int = WINDOW_DAYS) -> str:
    """Who read a column tagged personal, when, and through what: one query over the tags and
    the access history, with the statement's role and query tag from the query history."""
    return f"""
        WITH personal AS ({PERSONAL}),
        reads AS (
            SELECT a.QUERY_ID, a.USER_NAME, a.QUERY_START_TIME,
                   UPPER(o.value:objectName::STRING) AS table_name, c.value:columnName::STRING AS column_name
            FROM SNOWFLAKE.ACCOUNT_USAGE.ACCESS_HISTORY AS a,
                 LATERAL FLATTEN(a.BASE_OBJECTS_ACCESSED) AS o,
                 LATERAL FLATTEN(o.value:columns) AS c
            WHERE a.QUERY_START_TIME >= DATEADD('day', -{window_days}, CURRENT_TIMESTAMP())
        )
        SELECT r.USER_NAME, q.ROLE_NAME, COALESCE(NULLIF(q.QUERY_TAG, ''), 'no query tag') AS through,
               r.table_name, r.column_name, COUNT(*) AS reads,
               MIN(r.QUERY_START_TIME) AS first_read, MAX(r.QUERY_START_TIME) AS last_read
        FROM reads AS r
        JOIN personal AS p ON r.table_name = p.table_name AND r.column_name = p.column_name
        LEFT JOIN SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY AS q ON q.QUERY_ID = r.QUERY_ID
        GROUP BY ALL
        ORDER BY reads DESC"""


def readers(rows: list[list]) -> list[dict]:
    """The audit's rows as evidence: the reader is a pseudonym, never an identity."""
    return [
        {
            "reader": pseudonym(r[0]),
            "role": r[1],
            "through": r[2],
            "column": f"{r[3]}.{r[4]}",
            "reads": int(r[5]),
            "first": str(r[6]),
            "last": str(r[7]),
        }
        for r in rows
    ]


def audit(sf: Snowflake) -> dict:
    out: dict = {"window_days": WINDOW_DAYS, "ran_at": datetime.now(UTC).isoformat(timespec="seconds")}
    try:
        personal = int(sf.sql(f"SELECT COUNT(*) FROM ({PERSONAL})")[0][0])
        latest, total = sf.sql(
            "SELECT MAX(QUERY_START_TIME), COUNT(*) FROM SNOWFLAKE.ACCOUNT_USAGE.ACCESS_HISTORY "
            f"WHERE QUERY_START_TIME >= DATEADD('day', -{WINDOW_DAYS}, CURRENT_TIMESTAMP())"
        )[0]
        started = time.perf_counter()
        rows = sf.sql(audit_query())
        took = round(time.perf_counter() - started, 2)
    except SQLError as e:  # most likely: the role cannot read the SNOWFLAKE database
        return {**out, "blocked": format_error(e.errno, e.sqlstate, str(e))}
    out.update(
        columns_tagged_personal_landed=personal,
        access_history_rows_in_window=int(total),
        access_history_latest_statement=str(latest),
        reads=readers(rows),
        query_seconds=took,
    )
    if not personal:
        out["landed"] = False
        out["note"] = (
            "ACCOUNT_USAGE.TAG_REFERENCES holds no personal column of the proof of concept yet "
            "(it lags up to about 2 hours), so no read can be matched to one; run audit again"
        )
    elif not rows:
        out["landed"] = False
        out["note"] = "no read of a personal column in ACCESS_HISTORY yet: the views lag up to about 3 hours"
    else:
        out["landed"] = True
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("steps", nargs="+", choices=("audit",))
    ap.parse_args()
    sf = Snowflake(schema=None, query_tag="dpa-poc governance")
    result = json.loads(RESULT.read_text()) if RESULT.exists() else {}
    result.update(version(sf))
    result["audit"] = audit(sf)
    sf.close()
    write_result(RESULT, result)
    print("audit", json.dumps(result["audit"], default=str)[:2500], flush=True)
    print(f"wrote {RESULT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
