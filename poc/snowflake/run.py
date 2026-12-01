"""The Snowflake half of the proof of concept (decision 0005): governance and erasure.

The same experiments as poc/databricks/run.py, on a schema DPA_POC.POC of an Enterprise account:

  masking     A tag `class` (public, internal, confidential, personal). The product contract's
              tables are created with every column tagged from the contract's classification,
              and one masking policy, attached to the tag, masks every column tagged personal.
              A table created after the policy, with a personal column, is checked too:
              tagging it is all it should take. Then a personal column that is not a string.
  row_filter  A row access policy keyed to the caller (CURRENT_ROLE() through a mapping table)
              scopes the events table to one account; moving the mapping moves the scope. A
              policy keyed to a session variable, the per-request value the assistant's tool
              could set, is attempted, and so is one keyed to CURRENT_SESSION().
  erasure     One user's rows deleted from a permanent table, then followed through time travel
              and the table's storage; the same on a transient table, which has no Fail-safe.
  erasure_storage  The storage view of both tables again, for the hours it takes to land.

    python poc/snowflake/run.py                       # masking, row_filter, erasure
    python poc/snowflake/run.py erasure_storage       # later: the storage views again

Needs the SNOWFLAKE_* variables of conn.py. Creates the schema DPA_POC.POC, the tag
`class` and the roles DPA_POC_PERSONAL_READERS, DPA_POC_ACCT_A and DPA_POC_ACCT_B if they are
missing, and replaces the tables and policies of each experiment.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from conn import ROOT, Snowflake, SQLError, format_error, version, write_result  # noqa: E402

RESULT = ROOT / "results" / "poc-snowflake.json"
DATABASE = "DPA_POC"
SCHEMA = "POC"
CONTRACT = ROOT / "models" / "contracts" / "product-database.odcs.yaml"
CLASSES = ("public", "internal", "confidential", "personal")
TYPES = {
    "integer": "NUMBER(38,0)",
    "string": "VARCHAR",
    "number": "NUMBER(10,2)",
    "timestamp": "TIMESTAMP_NTZ",
}
READERS = "DPA_POC_PERSONAL_READERS"
MASK = "***"
USER_ID = 7  # the person who asks to be erased


def sample(p: dict) -> str:
    return {"integer": "1", "number": "49.00", "timestamp": "'2026-09-01 00:00:00'::TIMESTAMP_NTZ"}.get(
        p["logicalType"], f"'{p['name']}-value'"
    )


def mask_body(
    tag: str = f"{DATABASE}.{SCHEMA}.CLASS", mask: str = f"'{MASK}'", readers: str = READERS
) -> str:
    """The policy body: mask what the tag says is personal, for everyone outside the readers' role."""
    return (f"CASE WHEN SYSTEM$GET_TAG_ON_CURRENT_COLUMN('{tag}') = 'personal' "
            f"AND NOT IS_ROLE_IN_SESSION('{readers}') THEN {mask} ELSE v END")  # fmt: skip


def scoped_role(sf: Snowflake, role: str, tables: list[str]) -> None:
    """A role that can read the given tables and is granted to the connecting user."""
    user = sf.sql("SELECT CURRENT_USER()")[0][0]
    sf.sql(f"CREATE ROLE IF NOT EXISTS {role}")
    sf.sql(f"GRANT USAGE ON DATABASE {DATABASE} TO ROLE {role}")
    sf.sql(f"GRANT USAGE ON SCHEMA {DATABASE}.{SCHEMA} TO ROLE {role}")
    sf.sql(f"GRANT USAGE ON WAREHOUSE {sf.warehouse} TO ROLE {role}")
    for table in tables:
        sf.sql(f"GRANT SELECT ON TABLE {DATABASE}.{SCHEMA}.{table} TO ROLE {role}")
    sf.sql(f'GRANT ROLE {role} TO USER "{user}"')


def as_role(sf: Snowflake, role: str, query: str) -> list[list]:
    """Run a query under another role of this user, and come back to the owner role."""
    owner = os.environ["SNOWFLAKE_ROLE"]
    sf.role(role)
    try:
        return sf.sql(query)
    finally:
        sf.role(owner)


def tag_counts(sf: Snowflake, tables: list[str]) -> dict:
    tagged = personal = 0
    for table in tables:
        for value in sf.sql(
            f"SELECT TAG_VALUE FROM TABLE({DATABASE}.INFORMATION_SCHEMA.TAG_REFERENCES_ALL_COLUMNS("
            f"'{DATABASE}.{SCHEMA}.{table}', 'table')) WHERE TAG_NAME = 'CLASS'"
        ):
            tagged += 1
            personal += value[0] == "personal"
    return {"columns_tagged": tagged, "columns_tagged_personal": personal}


def masking(sf: Snowflake) -> dict:
    """Tag every column from the contract; one policy on the tag masks every personal column."""
    contract = yaml.safe_load(CONTRACT.read_text())
    sf.sql(f"CREATE TAG IF NOT EXISTS class ALLOWED_VALUES {', '.join(repr(c) for c in CLASSES)}")
    sf.sql(f"CREATE ROLE IF NOT EXISTS {READERS}")
    for policy in ("mask_personal", "mask_personal_date", "mask_personal_number"):  # detach an earlier run's
        sf.error(f"ALTER TAG class UNSET MASKING POLICY {policy}")
    sf.sql(f"CREATE OR REPLACE MASKING POLICY mask_personal AS (v STRING) RETURNS STRING -> {mask_body()}")
    personal, checked, names = [], [], []
    for table in contract["schema"]:
        names.append(table["name"])
        cols = ", ".join(f"{p['name']} {TYPES[p['logicalType']]}" for p in table["properties"])
        sf.sql(f"CREATE OR REPLACE TABLE {table['name']} ({cols})")
        values = ", ".join(sample(p) for p in table["properties"])
        sf.sql(f"INSERT INTO {table['name']} VALUES ({values}), ({values})")
        for p in table["properties"]:
            sf.sql(f"ALTER TABLE {table['name']} MODIFY COLUMN {p['name']} "
                   f"SET TAG class = '{p['classification']}'")  # fmt: skip
            if p["classification"] == "personal":
                personal.append((table["name"], p["name"]))
    attach = sf.error("ALTER TAG class SET MASKING POLICY mask_personal")
    # A table that arrives after the policy, tagged and nothing else.
    sf.sql("CREATE OR REPLACE TABLE support_contacts (contact_id NUMBER(38,0), phone VARCHAR)")
    sf.sql("INSERT INTO support_contacts VALUES (1, '+44 20 7946 0000')")
    sf.sql("ALTER TABLE support_contacts MODIFY COLUMN phone SET TAG class = 'personal'")
    names.append("support_contacts")
    for table, column in [*personal, ("support_contacts", "phone")]:
        values = {r[0] for r in sf.sql(f"SELECT {column} FROM {table}")}
        checked.append({"column": f"{table}.{column}", "masked": values == {MASK}})
    others = sf.sql("SELECT account_name, plan_id FROM accounts LIMIT 1")[0]
    reader = reads_as_reader(sf)
    out = {
        "columns_in_contract": sum(len(t["properties"]) for t in contract["schema"]),
        "personal_columns": len(personal),
        **tag_counts(sf, names),
        "checked": checked,
        "masked": sum(c["masked"] for c in checked),
        "added_after_policy_masked": checked[-1]["masked"],
        "non_personal_readable": MASK not in others,
        "attach_policy_to_tag": attach or "attached",
        "reader_role_sees_the_value": reader,
    }
    out["data_types"] = data_types(sf)
    return out


def reads_as_reader(sf: Snowflake) -> dict:
    """The positive control: a role the policy exempts reads the real value. And the catch: the
    policy asks IS_ROLE_IN_SESSION, which counts secondary roles, so a user who holds the reader
    role sees real values under any primary role while secondary roles are on."""
    scoped_role(sf, READERS, ["users"])
    query = f"SELECT email FROM {DATABASE}.{SCHEMA}.users"
    as_reader = {r[0] for r in as_role(sf, READERS, query)}
    sf.sql("USE SECONDARY ROLES ALL")
    with_secondary = {r[0] for r in sf.sql(query)}
    sf.sql("USE SECONDARY ROLES NONE")
    without = {r[0] for r in sf.sql(query)}
    return {
        "reader_role_as_primary": as_reader == {"email-value"},
        "owner_role_with_secondary_roles_all": with_secondary == {"email-value"},
        "owner_role_with_secondary_roles_none_masked": without == {MASK},
    }


def shown(row: list) -> dict:
    """The two typed columns as JSON: a masked value is null."""
    return {
        k: None if v is None else str(v) for k, v in zip(("birth_date", "phone_number"), row, strict=True)
    }


def data_types(sf: Snowflake) -> dict:
    """A tag takes one masking policy per data type: what a personal column that is not a
    string does, and what a second string policy on the same tag does."""
    sf.sql("CREATE OR REPLACE TABLE support_contacts_typed (contact_id NUMBER(38,0), birth_date DATE, "
           "phone_number NUMBER(38,0))")  # fmt: skip
    sf.sql("INSERT INTO support_contacts_typed VALUES (1, '1990-04-12', 442079460000)")
    for column in ("birth_date", "phone_number"):
        sf.sql(f"ALTER TABLE support_contacts_typed MODIFY COLUMN {column} SET TAG class = 'personal'")
    before = sf.sql("SELECT birth_date, phone_number FROM support_contacts_typed")[0]
    sf.sql(
        f"CREATE OR REPLACE MASKING POLICY mask_personal_second AS (v STRING) RETURNS STRING -> {mask_body()}"
    )
    second_string_policy = sf.error("ALTER TAG class SET MASKING POLICY mask_personal_second")
    sf.sql(f"CREATE OR REPLACE MASKING POLICY mask_personal_date AS (v DATE) RETURNS DATE -> "
           f"{mask_body(mask='NULL')}")  # fmt: skip
    date_policy = sf.error("ALTER TAG class SET MASKING POLICY mask_personal_date")
    after = sf.sql("SELECT birth_date, phone_number FROM support_contacts_typed")[0]
    number_policy = sf.error(
        "CREATE OR REPLACE MASKING POLICY mask_personal_number AS (v NUMBER) RETURNS NUMBER "
        f"-> {mask_body(mask='NULL')}"
    )
    attach_number = sf.error("ALTER TAG class SET MASKING POLICY mask_personal_number")
    final = sf.sql("SELECT birth_date, phone_number FROM support_contacts_typed")[0]
    policies = sf.sql(
        f"SELECT POLICY_NAME FROM TABLE({DATABASE}.INFORMATION_SCHEMA.POLICY_REFERENCES("
        f"REF_ENTITY_NAME => '{DATABASE}.{SCHEMA}.CLASS', REF_ENTITY_DOMAIN => 'TAG'))"
    )
    sf.sql("DROP MASKING POLICY IF EXISTS mask_personal_second")
    return {
        "personal_columns_that_are_not_strings": ["birth_date DATE", "phone_number NUMBER"],
        "read_with_only_the_string_policy": shown(before),
        "second_string_policy_on_the_tag": second_string_policy or "attached",
        "date_policy_on_the_tag": date_policy or "attached",
        "read_with_string_and_date_policies": shown(after),
        "number_policy_created": number_policy or "created",
        "number_policy_on_the_tag": attach_number or "attached",
        "read_with_string_date_and_number_policies": shown(final),
        "policies_on_the_tag": sorted(r[0] for r in policies),
    }


ROW_POLICY = ("CREATE OR REPLACE ROW ACCESS POLICY own_account AS (acct NUMBER) RETURNS BOOLEAN -> "
              "EXISTS (SELECT 1 FROM caller_accounts AS m WHERE m.principal = CURRENT_ROLE() "
              "AND m.account_id = acct)")  # fmt: skip


def visible(sf: Snowflake, role: str, table: str = "events_scoped") -> dict:
    accounts, rows, only = as_role(
        sf,
        role,
        f"SELECT COUNT(DISTINCT account_id), COUNT(*), MIN(account_id) FROM {DATABASE}.{SCHEMA}.{table}",
    )[0]
    return {
        "accounts_visible": int(accounts),
        "rows": int(rows),
        "account": None if only is None else int(only),
    }


def row_filter(sf: Snowflake) -> dict:
    """Scope rows by the caller's role; try to scope them by a session variable."""
    sf.sql("CREATE OR REPLACE TABLE events_scoped (account_id NUMBER(38,0), events NUMBER(38,0))")
    sf.sql("INSERT INTO events_scoped SELECT SEQ4() % 5 + 1, 1 FROM TABLE(GENERATOR(ROWCOUNT => 1000))")
    total, per_account = sf.sql(
        "SELECT COUNT(DISTINCT account_id), MAX(n) FROM "
        "(SELECT account_id, COUNT(*) AS n FROM events_scoped GROUP BY 1)"
    )[0]
    sf.sql("CREATE OR REPLACE TABLE caller_accounts (principal VARCHAR, account_id NUMBER(38,0))")
    sf.sql(ROW_POLICY)
    sf.sql("ALTER TABLE events_scoped ADD ROW ACCESS POLICY own_account ON (account_id)")
    for role in ("DPA_POC_ACCT_A", "DPA_POC_ACCT_B"):
        scoped_role(sf, role, ["events_scoped"])
    seen = {}
    for account in (2, 4):
        sf.sql("DELETE FROM caller_accounts")
        sf.sql(f"INSERT INTO caller_accounts VALUES ('DPA_POC_ACCT_A', {account})")
        seen[f"mapped_to_{account}"] = visible(sf, "DPA_POC_ACCT_A")
    sf.sql("DELETE FROM caller_accounts")
    sf.sql("INSERT INTO caller_accounts VALUES ('DPA_POC_ACCT_A', 2), ('DPA_POC_ACCT_B', 4)")
    two = {"DPA_POC_ACCT_A": visible(sf, "DPA_POC_ACCT_A"), "DPA_POC_ACCT_B": visible(sf, "DPA_POC_ACCT_B")}
    sf.sql("DELETE FROM caller_accounts")
    sf.sql("INSERT INTO caller_accounts VALUES ('DPA_POC_ACCT_A', 2)")
    owner = sf.sql("SELECT COUNT(*) FROM events_scoped")[0][0]
    return {
        "accounts_in_table": int(total), "rows_per_account": int(per_account), **seen,
        "two_roles_at_once": two, "owner_role_unmapped_sees_rows": int(owner),
        "filter_on_a_session_variable": session_variable(sf),
        "filter_on_current_session": current_session(sf),
    }  # fmt: skip


def scope(sf: Snowflake, table: str) -> dict:
    accounts, rows, only = sf.sql(
        f"SELECT COUNT(DISTINCT account_id), COUNT(*), MIN(account_id) FROM {table}"
    )[0]
    return {
        "accounts_visible": int(accounts),
        "rows": int(rows),
        "account": None if only is None else int(only),
    }


def caller_chooses(sf: Snowflake, role: str = "DPA_POC_ACCT_A") -> dict:
    """Whether a session under a restricted role can SET the variable itself and see that account."""
    table = f"{DATABASE}.{SCHEMA}.events_by_variable"
    sf.sql(f"GRANT SELECT ON TABLE {table} TO ROLE {role}")
    owner = os.environ["SNOWFLAKE_ROLE"]
    out = {"role": role}
    sf.role(role)
    try:
        for value in (2, 4):
            sf.sql(f"SET account_id = {value}")
            out[f"set_to_{value}"] = scope(sf, table)
    finally:
        sf.role(owner)
    out["caller_can_choose_its_account"] = all(
        out[f"set_to_{v}"] == {"accounts_visible": 1, "rows": 200, "account": v} for v in (2, 4)
    )
    return out


def session_variable(sf: Snowflake) -> dict:
    """A policy that reads a session variable, as the assistant's tool could set one per request.
    The caller sets the variable, so the filter holds only if the caller cannot choose it."""
    out = {}
    for name, body in (
        ("dollar_variable", "acct = $account_id"),
        ("getvariable", "acct = GETVARIABLE('ACCOUNT_ID')"),
    ):
        sf.sql("SET account_id = 3")
        sf.sql(
            "CREATE OR REPLACE TABLE events_by_variable AS "
            "SELECT SEQ4() % 5 + 1 AS account_id, 1 AS events FROM TABLE(GENERATOR(ROWCOUNT => 1000))"
        )
        error = sf.error(
            f"CREATE OR REPLACE ROW ACCESS POLICY by_variable AS (acct NUMBER) RETURNS BOOLEAN -> {body}"
        )
        out[name] = {"create_policy": error or "created"}
        if error:
            continue
        attach = sf.error("ALTER TABLE events_by_variable ADD ROW ACCESS POLICY by_variable ON (account_id)")
        out[name]["attach_to_table"] = attach or "attached"
        if attach:
            continue
        for value in (3, 4, 5):
            sf.sql(f"SET account_id = {value}")
            out[name][f"variable_set_to_{value}"] = scope(sf, "events_by_variable")
        out[name]["caller_role_sets_its_own_variable"] = caller_chooses(sf)
        out[name]["getvariable_lowercase_name_returns"] = sf.sql("SELECT GETVARIABLE('account_id')")[0][0]
        out[name]["getvariable_uppercase_name_returns"] = sf.sql("SELECT GETVARIABLE('ACCOUNT_ID')")[0][0]
        sf.sql("UNSET account_id")
        try:
            out[name]["variable_unset"] = scope(sf, "events_by_variable")
        except SQLError as e:
            out[name]["variable_unset"] = format_error(e.errno, e.sqlstate, str(e))
        sf.sql("ALTER TABLE events_by_variable DROP ROW ACCESS POLICY by_variable")
    return out


def current_session(sf: Snowflake) -> dict:
    """The session context a policy can read: the session id, through a mapping table."""
    sf.sql(
        "CREATE OR REPLACE TABLE events_by_session AS "
        "SELECT SEQ4() % 5 + 1 AS account_id, 1 AS events FROM TABLE(GENERATOR(ROWCOUNT => 1000))"
    )
    sf.sql("CREATE OR REPLACE TABLE session_accounts (session_id VARCHAR, account_id NUMBER(38,0))")
    error = sf.error("CREATE OR REPLACE ROW ACCESS POLICY by_session AS (acct NUMBER) RETURNS BOOLEAN -> "
                     "EXISTS (SELECT 1 FROM session_accounts AS m WHERE m.session_id = CURRENT_SESSION() "
                     "AND m.account_id = acct)")  # fmt: skip
    out = {"create_policy": error or "created"}
    if error:
        return out
    attach = sf.error("ALTER TABLE events_by_session ADD ROW ACCESS POLICY by_session ON (account_id)")
    out["attach_to_table"] = attach or "attached"
    out["rows_before_the_session_is_mapped"] = int(sf.sql("SELECT COUNT(*) FROM events_by_session")[0][0])
    sf.sql("INSERT INTO session_accounts SELECT CURRENT_SESSION(), 3")
    accounts, rows, only = sf.sql("SELECT COUNT(DISTINCT account_id), COUNT(*), MIN(account_id) "
                                  "FROM events_by_session")[0]  # fmt: skip
    out["after_the_session_is_mapped_to_3"] = {"accounts_visible": int(accounts), "rows": int(rows),
                                               "account": None if only is None else int(only)}  # fmt: skip
    return out


def user_rows(sf: Snowflake, table: str, before: str | None = None) -> int:
    """Rows of the erased user, now or as the table was before a statement."""
    at = f" BEFORE(STATEMENT => '{before}')" if before else ""
    return int(sf.sql(f"SELECT COUNT(*) FROM {table}{at} WHERE user_id = {USER_ID}")[0][0])


def storage(sf: Snowflake, table: str) -> dict:
    """INFORMATION_SCHEMA.TABLE_STORAGE_METRICS for a table, with the time it was read."""
    rows = sf.sql(
        "SELECT ACTIVE_BYTES, TIME_TRAVEL_BYTES, FAILSAFE_BYTES, RETAINED_FOR_CLONE_BYTES, IS_TRANSIENT "
        f"FROM {DATABASE}.INFORMATION_SCHEMA.TABLE_STORAGE_METRICS "
        f"WHERE TABLE_SCHEMA = '{SCHEMA}' AND TABLE_NAME = '{table.upper()}'"
    )
    at = datetime.now(UTC).isoformat(timespec="seconds")
    if not rows:  # this view returns no rows unless the role is ACCOUNTADMIN, which the test role is not
        return {"at": at, "listed": False}
    row = rows[0]
    return {
        "at": at,
        "listed": True,
        "active_bytes": int(row[0]),
        "time_travel_bytes": int(row[1]),
        "failsafe_bytes": int(row[2]),
        "retained_for_clone_bytes": int(row[3]),
        "is_transient": row[4],
    }


def storage_until(sf: Snowflake, table: str, done, seconds: int = 300, every: int = 30) -> list[dict]:
    """Snapshots of the storage view until `done(snapshot)` or the time is up."""
    started, snapshots = time.time(), []
    while True:
        snapshots.append({"seconds_after": round(time.time() - started), **storage(sf, table)})
        if done(snapshots[-1]) or time.time() - started > seconds:
            return snapshots
        time.sleep(every)


def erasure(sf: Snowflake, kind: str) -> dict:
    """Follow one user's rows from DELETE to what the platform keeps: time travel, then Fail-safe."""
    table = f"user_events_{kind}"
    transient = "TRANSIENT " if kind == "transient" else ""  # permanent is what CREATE TABLE makes
    sf.sql(
        f"CREATE OR REPLACE {transient}TABLE {table} "
        "(user_id NUMBER(38,0), email VARCHAR, event_type VARCHAR)"
    )
    sf.sql(f"INSERT INTO {table} SELECT SEQ4() % 50, 'user' || (SEQ4() % 50) || '@example.test', 'login' "
           "FROM TABLE(GENERATOR(ROWCOUNT => 5000))")  # fmt: skip
    out = {"table_kind": kind, "rows_of_the_user": user_rows(sf, table)}
    out["retention_days_at_delete"] = int(
        sf.sql(f"SHOW PARAMETERS LIKE 'DATA_RETENTION_TIME_IN_DAYS' IN TABLE {table}")[0][1]
    )
    out["storage_before_delete"] = storage(sf, table)
    delete_id, deleted = sf.statement(f"DELETE FROM {table} WHERE user_id = {USER_ID}")
    out["after_delete"] = {
        "rows_deleted": int(deleted[0][0]),
        "current_rows": user_rows(sf, table),
        "time_travel_rows": user_rows(sf, table, before=delete_id),
    }
    out["storage_after_delete"] = storage_until(
        sf, table, lambda s: s.get("time_travel_bytes", 0) > 0, seconds=180
    )
    out["set_retention_0"] = sf.error(f"ALTER TABLE {table} SET DATA_RETENTION_TIME_IN_DAYS = 0") or "set"
    out["time_travel_after_retention_0"] = (
        sf.error(f"SELECT COUNT(*) FROM {table} BEFORE(STATEMENT => '{delete_id}') WHERE user_id = {USER_ID}")
        or "ran"
    )
    out["current_rows_after"] = user_rows(sf, table)
    out["storage_after_retention_0"] = storage_until(
        sf,
        table,
        lambda s: (
            s["listed"] and s["time_travel_bytes"] == 0 and (kind == "transient" or s["failsafe_bytes"] > 0)
        ),
        seconds=300,
    )
    out["failsafe_days_documented"] = 0 if kind == "transient" else 7
    out["failsafe_expiry_measured"] = False
    return out


def erasure_storage(sf: Snowflake) -> dict:
    """The storage views once more, and ACCOUNT_USAGE's (it lags up to 90 minutes): the live table, not an
    earlier one of the same name that CREATE OR REPLACE dropped."""
    out = {}
    for kind in ("permanent", "transient"):
        table = f"user_events_{kind}"
        usage = sf.sql("SELECT ACTIVE_BYTES, TIME_TRAVEL_BYTES, FAILSAFE_BYTES, RETAINED_FOR_CLONE_BYTES "
                       "FROM SNOWFLAKE.ACCOUNT_USAGE.TABLE_STORAGE_METRICS "
                       f"WHERE TABLE_CATALOG = '{DATABASE}' AND TABLE_SCHEMA = '{SCHEMA}' "
                       f"AND TABLE_NAME = '{table.upper()}' AND TABLE_DROPPED IS NULL "
                       "ORDER BY TABLE_CREATED DESC")  # fmt: skip
        out[kind] = {
            "information_schema": storage(sf, table),
            "account_usage": dict(zip(("active_bytes", "time_travel_bytes", "failsafe_bytes",
                                       "retained_for_clone_bytes"), map(int, usage[0]), strict=True))
            if usage else "not landed yet",
        }  # fmt: skip
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("steps", nargs="*", choices=("masking", "row_filter", "erasure", "erasure_storage"))
    args = ap.parse_args()
    steps = args.steps or ["masking", "row_filter", "erasure"]
    sf = Snowflake(schema=None, query_tag="dpa-poc governance", cached_result=False)
    sf.sql(f"CREATE SCHEMA IF NOT EXISTS {DATABASE}.{SCHEMA}")
    sf.sql(f"USE SCHEMA {DATABASE}.{SCHEMA}")
    result = json.loads(RESULT.read_text()) if RESULT.exists() else {}
    result.update(version(sf))
    result.setdefault("started", datetime.now(UTC).isoformat(timespec="seconds"))
    for step in steps:
        print(step, flush=True)
        if step == "erasure":
            result[step] = {kind: erasure(sf, kind) for kind in ("permanent", "transient")}
        else:
            result[step] = {"masking": masking, "row_filter": row_filter, "erasure_storage": erasure_storage}[
                step
            ](sf)
        write_result(RESULT, result)
        shown = {k: v for k, v in result[step].items() if k != "checked"}
        print(json.dumps(shown, default=str)[:2500], flush=True)
    sf.close()
    print(f"wrote {RESULT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
