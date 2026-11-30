"""The Snowflake half of the proof of concept (decision 0005): the connection.

Mirrors the Databricks class in poc/databricks/run.py: `sql`, `statement`, `error`. Key-pair
authentication from the environment, so no account, user or path is in the repository:

    SNOWFLAKE_ACCOUNT, SNOWFLAKE_USER, SNOWFLAKE_PRIVATE_KEY_FILE, SNOWFLAKE_ROLE,
    SNOWFLAKE_WAREHOUSE, SNOWFLAKE_DATABASE

Every session is UTC. `Snowflake.open(...)` is the factory the speed test uses: one connection
per analyst, result cache off, a query tag so the query history can be filtered by step.
`write_result` refuses to write a results file that holds the account, the user or a local path.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATABASE = "DPA_POC"


class SQLError(RuntimeError):
    def __init__(self, errno: int | None, sqlstate: str | None, message: str) -> None:
        super().__init__(message)
        self.errno, self.sqlstate = errno, sqlstate


def format_error(errno: int | None, sqlstate: str | None, message: str) -> str:
    """'002003 (42S02): SQL compilation error: ...': the code, the SQLSTATE, the message on one line."""
    return f"{errno:06d} ({sqlstate}): {' '.join(message.split())}" if errno else " ".join(message.split())


class Snowflake:
    def __init__(self, schema: str | None = None, query_tag: str | None = None, cached_result: bool = True,
                 role: str | None = None) -> None:  # fmt: skip
        import snowflake.connector  # the snowflake dependency group; imported late so the tests need not

        key = Path(os.environ["SNOWFLAKE_PRIVATE_KEY_FILE"]).expanduser()
        parameters = {"TIMEZONE": "UTC", "USE_CACHED_RESULT": "TRUE" if cached_result else "FALSE"}
        if query_tag:
            parameters["QUERY_TAG"] = query_tag
        self.conn = snowflake.connector.connect(
            account=os.environ["SNOWFLAKE_ACCOUNT"], user=os.environ["SNOWFLAKE_USER"],
            private_key_file=str(key), role=role or os.environ["SNOWFLAKE_ROLE"],
            warehouse=os.environ["SNOWFLAKE_WAREHOUSE"],
            database=os.environ.get("SNOWFLAKE_DATABASE", DATABASE),
            schema=schema, session_parameters=parameters, application="dpa-poc",
            enable_server_session_keep_alive_auto_detection=False,
        )  # fmt: skip
        self.warehouse = os.environ["SNOWFLAKE_WAREHOUSE"]
        # The service user holds several roles; IS_ROLE_IN_SESSION also counts secondary roles, so a
        # session uses its primary role only unless an experiment says otherwise.
        self.sql("USE SECONDARY ROLES NONE")

    @classmethod
    def open(cls, schema: str | None = None, query_tag: str | None = None, cached_result: bool = True,
             role: str | None = None) -> Snowflake:  # fmt: skip
        """A new session: the factory for one connection per analyst."""
        return cls(schema=schema, query_tag=query_tag, cached_result=cached_result, role=role)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Snowflake:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def sql(self, statement: str) -> list[list]:
        return self.statement(statement)[1]

    def statement(self, statement: str) -> tuple[str, list[list]]:
        """(query id, rows)."""
        from snowflake.connector.errors import Error

        cursor = self.conn.cursor()
        try:
            cursor.execute(statement)
            return cursor.sfqid, [list(r) for r in cursor.fetchall()]
        except Error as e:
            message = getattr(e, "raw_msg", None) or e.msg or str(e)
            raise SQLError(getattr(e, "errno", None), getattr(e, "sqlstate", None), message) from e
        finally:
            cursor.close()

    def transaction(self, statements: list[str]) -> list[tuple[str, list[list]]]:
        """The statements in one transaction: all of them, or (on an error) none."""
        self.sql("BEGIN")
        try:
            done = [self.statement(s) for s in statements]
        except Exception:
            self.sql("ROLLBACK")
            raise
        self.sql("COMMIT")
        return done

    def error(self, statement: str) -> str | None:
        """Run a statement expected to fail; its error code and message, or None if it succeeded."""
        try:
            self.sql(statement)
        except SQLError as e:
            return format_error(e.errno, e.sqlstate, str(e))
        return None

    def role(self, name: str) -> None:
        self.sql(f"USE ROLE {name}")


def pseudonym(principal: str | None) -> str:
    """Readers appear in the evidence as a stable pseudonym, never as an identity. The same
    function as poc/databricks/governance.py's (a test holds the two together)."""
    if not principal:
        return "unknown"
    return "principal-" + hashlib.sha256(principal.encode()).hexdigest()[:8]


def forbidden() -> list[str]:
    """What a results file must not hold: the account (and its parts), the user, a local path."""
    account = os.environ.get("SNOWFLAKE_ACCOUNT", "")
    found = [account, *re.split(r"[-.]", account), os.environ.get("SNOWFLAKE_USER", ""), "/Users/", "/home/"]
    return [f for f in found if len(f) >= 4]


def leaks(text: str, words: list[str]) -> list[str]:
    """The forbidden words that appear in `text`, case-insensitively."""
    low = text.lower()
    return [w for w in words if w.lower() in low]


def redact(text: str) -> str:
    """Tool output (a Terraform error, say) with the account, the user and any local path blanked."""
    text = re.sub(r"/(?:Users|home)/[^\s\"']+", "<path>", text)
    for word in sorted(forbidden(), key=len, reverse=True):
        text = re.sub(re.escape(word), "<redacted>", text, flags=re.IGNORECASE)
    return text


def write_result(path: Path, result: dict) -> None:
    text = json.dumps(result, indent=2, default=str, ensure_ascii=False) + "\n"
    found = leaks(text, forbidden())
    if found:
        raise RuntimeError(f"refusing to write {path.name}: it holds {len(found)} identifying value(s)")
    path.write_text(text)


def version(sf: Snowflake) -> dict:
    """What the results say about the platform, and nothing that identifies the account."""
    v, region = sf.sql("SELECT CURRENT_VERSION(), CURRENT_REGION()")[0]
    return {"snowflake": "Snowflake Enterprise, AWS", "version": v, "region": region}


HISTORY_COLUMNS = (
    "QUERY_ID", "QUERY_TAG", "EXECUTION_STATUS", "START_TIME", "END_TIME", "TOTAL_ELAPSED_TIME",
    "COMPILATION_TIME", "EXECUTION_TIME", "QUEUED_PROVISIONING_TIME", "QUEUED_REPAIR_TIME",
    "QUEUED_OVERLOAD_TIME", "TRANSACTION_BLOCKED_TIME", "BYTES_SCANNED", "ROWS_PRODUCED",
    "ROWS_INSERTED", "WAREHOUSE_SIZE", "CLUSTER_NUMBER",
)  # fmt: skip


def history(sf: Snowflake, query_ids: list[str], hours: int = 6, wait_seconds: int = 180) -> dict[str, dict]:
    """The warehouse's own record of each statement, from INFORMATION_SCHEMA.QUERY_HISTORY (it
    has no lag to speak of; the wait is for the last statements to appear). Times in milliseconds."""
    wanted = set(query_ids)
    columns = ", ".join(HISTORY_COLUMNS)
    deadline = time.time() + wait_seconds
    while True:
        rows = sf.sql(
            f"SELECT {columns} FROM TABLE(INFORMATION_SCHEMA.QUERY_HISTORY("
            f"END_TIME_RANGE_START => DATEADD('hour', -{hours}, CURRENT_TIMESTAMP()), RESULT_LIMIT => 10000))"
        )
        seen = {r[0]: dict(zip(HISTORY_COLUMNS, r, strict=True)) for r in rows if r[0] in wanted}
        if len(seen) == len(wanted) or time.time() > deadline:
            return seen
        time.sleep(5)
