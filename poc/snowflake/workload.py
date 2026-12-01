"""The Snowflake half of the proof of concept (decision 0005): speed and cost.

Criteria 6 and 5, on the brief's data at today's scale, in the schema DPA_POC.BI. The same
steps as poc/databricks/workload.py:

  load   plans, 6,000 accounts, 60,000 users, two years of invoices and 90 days of events
         (31.5 million, 2 July to 29 September 2026), made from GENERATOR, SEQ8 and HASH the
         way the Databricks half makes them from range and xxhash64, and the usage mart
         (fct_daily_usage, models/contracts/usage-mart.odcs.yaml) built from them.
  speed  the BI query set of baseline/analytics.sql, unchanged but for the timestamp
         literals, by 2 and by 8 analysts at once, one connection each, after one warm-up
         pass, result cache off. Timings are each query's total elapsed time from the query
         history, and every statement's operator stats are checked for a result-cache hit.
  day    from a suspended warehouse, at the start of an hour: the daily build (30 September's
         350,000 events loaded by DELETE and INSERT in one transaction, the mart's last three
         days replaced the same way, as decision 0008 has it, and the contract's quality
         check), then the BI query set once by each of two analysts; then the warehouse is
         left to suspend itself.
  bill   what the metering history charged for that hour, against the warehouse's uptime from
         the warehouse events and its busy time from the query history. Re-runnable: the
         account usage views lag by up to three hours, and the step says so while they do.

    python poc/snowflake/workload.py load speed day     # then, hours later:
    python poc/snowflake/workload.py bill

Needs the SNOWFLAKE_* variables of conn.py. Each step adds its part to
results/poc-snowflake-workload.json.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from conn import ROOT, Snowflake, history, version, write_result  # noqa: E402

RESULT = ROOT / "results" / "poc-snowflake-workload.json"
# The day's query ids, for `bill` to look the statements up. Local and git-ignored: a query id
# carries the deployment's identifiers, so the published results hold counts, never ids.
STATE = HERE / ".state" / "day-ids.json"
SCHEMA = "BI"
QUERIES = ROOT / "baseline" / "analytics.sql"
MART_CONTRACT = ROOT / "models" / "contracts" / "usage-mart.odcs.yaml"
PRICES = ROOT / "cost" / "prices.yml"
EVENTS_A_DAY = 350_000
DAYS = 90
FIRST = "'2026-07-02 00:00:00'::TIMESTAMP_NTZ"
# 90 days of microseconds over 31.5 million events, as integer arithmetic that cannot overflow.
STEP = f"FLOOR(id * {DAYS * 86_400_000_000 // 10_000} / {DAYS * EVENTS_A_DAY // 10_000})::BIGINT"
EVENT_TYPES = ("'login', 'view_dashboard', 'view_dashboard', 'create_report', 'share_report', "
               "'export_csv', 'invite_user', 'api_call'")  # fmt: skip
CREDITS_AN_HOUR = 1.35  # an X-Small Gen2 warehouse on AWS
REUSE = "QUERY RESULT REUSE"  # the operator of a statement answered from the result cache


def rows_of(first: int, last: int) -> str:
    """The ids first..last - 1, as range() makes them for the Databricks half."""
    return f"SELECT {first} + SEQ8() AS id FROM TABLE(GENERATOR(ROWCOUNT => {last - first}))"


def events_select(first_id: int, last_id: int) -> str:
    """Events first_id..last_id - 1, one every 90 days / 31.5 million from 2 July, by
    deterministic hashes of the id (baseline/events.sql uses random(), seeded)."""
    return f"""
    SELECT id + 1 AS event_id, 1 + u % 6000 AS account_id, u AS user_id,
           GET(ARRAY_CONSTRUCT({EVENT_TYPES}), ABS(MOD(HASH(id, 'type'), 8)))::STRING AS event_type,
           GET(ARRAY_CONSTRUCT('web', 'web', 'web', 'ios', 'android'),
               ABS(MOD(HASH(id, 'platform'), 5)))::STRING AS platform,
           t AS event_at, TIMESTAMPADD(second, 30, t) AS received_at
    FROM (SELECT id, 1 + ABS(MOD(HASH(id, 'user'), 60000)) AS u,
                 TIMESTAMPADD(microsecond, {STEP}, {FIRST}) AS t
          FROM ({rows_of(first_id, last_id)}))"""


LOAD = [
    """CREATE OR REPLACE TABLE plans AS
       SELECT column1 AS plan_id, column2 AS plan_name, column3::NUMBER(10, 2) AS monthly_price_usd
       FROM VALUES (1, 'free', 0), (2, 'team', 49), (3, 'business', 199), (4, 'enterprise', 899)""",
    f"""CREATE OR REPLACE TABLE accounts AS
       SELECT id AS account_id, 'Account ' || id AS account_name, 'account' || id || '.example' AS domain,
              GET(ARRAY_CONSTRUCT('software', 'retail', 'finance', 'health', 'media', 'education'),
                  id % 6)::STRING AS industry,
              GET(ARRAY_CONSTRUCT('US', 'GB', 'DE', 'FR', 'NL', 'IN', 'AU', 'CA'),
                  (id * 7) % 8)::STRING AS country,
              CASE WHEN r < 0.45 THEN 1 WHEN r < 0.80 THEN 2 WHEN r < 0.95 THEN 3 ELSE 4 END AS plan_id,
              CASE WHEN r2 < 0.97 THEN 'active' ELSE 'churned' END AS status,
              TIMESTAMPADD(second, FLOOR(r3 * DATEDIFF('second', '2019-01-01'::TIMESTAMP_NTZ,
                                                       '2026-09-01'::TIMESTAMP_NTZ))::BIGINT,
                           '2019-01-01'::TIMESTAMP_NTZ) AS signup_at,
              '2026-09-01'::TIMESTAMP_NTZ AS updated_at
       FROM (SELECT id, ABS(MOD(HASH(id, 'plan'), 1000000)) / 1e6 AS r,
                    ABS(MOD(HASH(id, 'status'), 1000000)) / 1e6 AS r2,
                    ABS(MOD(HASH(id, 'signup'), 1000000)) / 1e6 AS r3
             FROM ({rows_of(1, 6001)}))""",
    f"""CREATE OR REPLACE TABLE users AS
       SELECT id AS user_id, 1 + id % 6000 AS account_id,
              'user' || id || '@account' || (1 + id % 6000) || '.example' AS email,
              'User ' || id AS full_name,
              GET(ARRAY_CONSTRUCT('admin', 'member', 'member', 'viewer'), id % 4)::STRING AS role,
              TIMESTAMPADD(day, id % 2700, '2019-01-01'::TIMESTAMP_NTZ) AS created_at,
              NULL::TIMESTAMP_NTZ AS last_seen_at
       FROM ({rows_of(1, 60001)})""",
    """CREATE OR REPLACE TABLE invoices AS
       SELECT ROW_NUMBER() OVER (ORDER BY a.account_id, m.m) AS invoice_id, a.account_id,
              m.m AS invoiced_at, p.monthly_price_usd AS amount_usd
       FROM accounts AS a
       JOIN plans AS p USING (plan_id)
       CROSS JOIN (SELECT TIMESTAMPADD(month, SEQ4(), '2024-10-01'::TIMESTAMP_NTZ) AS m
                   FROM TABLE(GENERATOR(ROWCOUNT => 24))) AS m
       WHERE p.monthly_price_usd > 0 AND m.m >= DATE_TRUNC('month', a.signup_at)""",
    f"CREATE OR REPLACE TABLE events AS {events_select(0, DAYS * EVENTS_A_DAY)}",
]


def mart_select(since: str | None = None) -> str:
    """fct_daily_usage as its contract defines it. The dataset has no plan changes, so each
    account has one dim_account version and its key is derived from the account alone."""
    where = f"WHERE e.event_at >= '{since} 00:00:00'::TIMESTAMP_NTZ" if since else ""
    return f"""
    SELECT e.event_at::DATE AS activity_date, e.account_id,
           MD5(CONCAT_WS('|', a.account_id::STRING, a.updated_at::STRING)) AS account_key, a.plan_id,
           u.role AS user_role, e.event_type, COUNT(*) AS events,
           COUNT(DISTINCT e.user_id) AS active_users
    FROM events AS e
    JOIN users AS u ON u.user_id = e.user_id
    JOIN accounts AS a ON a.account_id = e.account_id
    {where}
    GROUP BY ALL"""


def daily_build() -> list[tuple[str, list[str]]]:
    """30 September, with a two-day look-back (0008): each step's statements run in one
    transaction (Snowflake has no REPLACE WHERE), so a failure leaves the table as it was."""
    day, look_back = "2026-09-30", "2026-09-28"
    quality = yaml.safe_load(MART_CONTRACT.read_text())["schema"][0]["quality"][0]["query"]
    first = DAYS * EVENTS_A_DAY
    return [
        ("load_the_day", [f"DELETE FROM events WHERE event_at >= '{day} 00:00:00'::TIMESTAMP_NTZ",
                          f"INSERT INTO events {events_select(first, first + EVENTS_A_DAY)}"]),
        ("replace_the_mart_window", [f"DELETE FROM fct_daily_usage WHERE activity_date >= DATE '{look_back}'",
                                     f"INSERT INTO fct_daily_usage {mart_select(look_back)}"]),
        ("contract_quality_check", [quality]),
    ]  # fmt: skip


def bi_queries() -> dict[str, str]:
    """baseline/analytics.sql, with Postgres's timestamptz literals written for Snowflake."""
    queries, name = {}, None
    for line in QUERIES.read_text().splitlines():
        header = re.fullmatch(r"-- (\w+)", line.strip())
        if header:
            name = header.group(1)
            queries[name] = ""
        elif name:
            queries[name] += line + "\n"
    return {
        n: re.sub(r"timestamptz '([\d-]+) ([\d:]+)\+00'", r"'\1 \2:00'::TIMESTAMP_NTZ", q).strip().rstrip(";")
        for n, q in queries.items()
    }


def analysts(count: int, rounds: int, tag: str) -> list[dict]:
    """`count` analysts at once, each on their own connection with the result cache switched
    off (USE_CACHED_RESULT), running the query set `rounds` times and starting at a different
    query. The query history says which statements the warehouse executed."""
    queries = list(bi_queries().items())

    def analyst(a: int) -> list[dict]:
        log = []
        with Snowflake.open(schema=SCHEMA, query_tag=f"dpa-poc {tag} analyst {a}", cached_result=False) as sf:
            for r in range(rounds):
                for i in range(len(queries)):
                    name, sql = queries[(a + r + i) % len(queries)]
                    started = time.perf_counter()
                    query_id, _ = sf.statement(sql)
                    log.append({"query": name, "query_id": query_id,
                                "client_seconds": round(time.perf_counter() - started, 2)})  # fmt: skip
        return log

    with ThreadPoolExecutor(count) as pool:
        return [entry for log in pool.map(analyst, range(count)) for entry in log]


def reused(sf: Snowflake, query_ids: list[str]) -> set[str]:
    """The statements answered from the result cache: their operator stats are one QUERY RESULT REUSE."""
    out = set()
    for query_id in query_ids:
        operators = {
            r[0] for r in sf.sql(f"SELECT OPERATOR_TYPE FROM TABLE(GET_QUERY_OPERATOR_STATS('{query_id}'))")
        }
        if REUSE in operators:
            out.add(query_id)
    return out


def reuse_control(sf: Snowflake) -> dict:
    """The check, checked: the same query twice with the cache on is flagged the second time only."""
    with Snowflake.open(schema=SCHEMA, cached_result=True) as cached:
        first, _ = cached.statement("SELECT COUNT(*), SUM(monthly_price_usd) FROM plans")
        second, _ = cached.statement("SELECT COUNT(*), SUM(monthly_price_usd) FROM plans")
    flagged = reused(sf, [first, second])
    return {"first_run_flagged": first in flagged, "second_run_flagged": second in flagged}


def percentile(values: list[float], share: float) -> float:
    """The value at `share` of the sorted list: the Databricks half's p95 for share 0.95."""
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def summarize(log: list[dict], seen: dict[str, dict], cache_hits: set[str]) -> dict:
    """Median and p95 of the warehouse's total elapsed time, per query and overall."""

    def secs(entry: dict, column: str) -> float:
        return int(seen[entry["query_id"]][column] or 0) / 1000

    found = [e for e in log if e["query_id"] in seen]
    out: dict = {"queries": len(log), "in_history": len(found),
                 "from_result_cache": sum(e["query_id"] in cache_hits for e in found),
                 "executed": sum(seen[e["query_id"]]["EXECUTION_STATUS"] == "SUCCESS" for e in found),
                 "by_query": {}}  # fmt: skip
    for name in dict.fromkeys(e["query"] for e in found):
        mine = [e for e in found if e["query"] == name]
        total = [secs(e, "TOTAL_ELAPSED_TIME") for e in mine]
        out["by_query"][name] = {
            "runs": len(mine),
            "seconds_median": round(statistics.median(total), 2),
            "seconds_p95": round(percentile(total, 0.95), 2),
            "seconds_max": round(max(total), 2),
            "executing_seconds_median": round(statistics.median(secs(e, "EXECUTION_TIME") for e in mine), 2),
            "queued_seconds_max": round(max(secs(e, "QUEUED_OVERLOAD_TIME") for e in mine), 2),
            "bytes_scanned_median": int(statistics.median(int(seen[e["query_id"]]["BYTES_SCANNED"] or 0)
                                                          for e in mine)),
        }  # fmt: skip
    every = [secs(e, "TOTAL_ELAPSED_TIME") for e in found]
    out["seconds_median"] = round(statistics.median(every), 2)
    out["seconds_p95"] = round(percentile(every, 0.95), 2)
    out["queued_seconds_total"] = round(sum(secs(e, "QUEUED_OVERLOAD_TIME") for e in found), 1)
    return out


def postgres_medians() -> dict:
    """The same queries on Postgres at the brief's rate, on the primary (as the Databricks half)."""
    log = json.loads((ROOT / "results" / "baseline-brief-rate.json").read_text())["bi_on_primary"]
    done = [e for e in log["bi_queries"]["log"] if e["outcome"] == "ok"]
    names = dict.fromkeys(e["query"] for e in done)
    return {n: statistics.median(e["seconds"] for e in done if e["query"] == n) for n in names}


def warehouse(sf: Snowflake) -> dict:
    """The warehouse as configured, from SHOW WAREHOUSES (which does not wake it)."""
    cursor = sf.conn.cursor()
    try:
        cursor.execute(f"SHOW WAREHOUSES LIKE '{sf.warehouse}'")
        names = [d[0] for d in cursor.description]
        row = dict(zip(names, cursor.fetchone(), strict=True))
    finally:
        cursor.close()
    keep = ("state", "type", "size", "min_cluster_count", "max_cluster_count", "auto_suspend", "auto_resume",
            "scaling_policy", "resource_monitor", "resource_constraint")  # fmt: skip
    return {
        k: (None if k == "resource_monitor" and row.get(k) in (None, "null") else row.get(k)) for k in keep
    }


def step_load(sf: Snowflake) -> dict:
    sf.sql(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
    sf.sql(f"USE SCHEMA {SCHEMA}")
    took = {}
    for statement in [*LOAD, f"CREATE OR REPLACE TABLE fct_daily_usage AS {mart_select()}"]:
        name = re.search(r"TABLE (\w+)", statement).group(1)
        started = time.perf_counter()
        sf.sql(statement)
        took[name] = round(time.perf_counter() - started, 1)
        print(f"  {name}: {took[name]} s", flush=True)
    counts = {t: int(sf.sql(f"SELECT COUNT(*) FROM {t}")[0][0]) for t in took}
    first, last, ids, highest = sf.sql("SELECT MIN(event_at), MAX(event_at), COUNT(DISTINCT event_id), "
                                       "MAX(event_id) FROM events")[0]  # fmt: skip
    layout = json.loads(sf.sql("SELECT SYSTEM$CLUSTERING_INFORMATION('events', '(event_at)')")[0][0])
    return {"rows": counts, "seconds": took, "events_from": first, "events_to": last,
            "distinct_event_ids": int(ids), "highest_event_id": int(highest),
            "events_layout_by_event_at": {k: layout.get(k) for k in ("total_partition_count",
                                          "average_overlaps", "average_depth")}}  # fmt: skip


def step_speed(sf: Snowflake) -> dict:
    out: dict = {
        "warehouse": warehouse(sf),
        "result_cache": "off: USE_CACHED_RESULT = FALSE in every analyst session",
    }
    print("  warm-up: each query once", flush=True)
    warm = analysts(1, 1, "warm-up")
    out["warm_up_client_seconds"] = {e["query"]: e["client_seconds"] for e in warm}
    runs = {}
    for count, rounds in ((2, 5), (8, 2)):
        print(f"  {count} analysts, {rounds} rounds each", flush=True)
        runs[count] = analysts(count, rounds, f"speed-{count}")
    ids = [e["query_id"] for log in runs.values() for e in log]
    seen = history(sf, ids)
    out["result_reuse_check_control"] = reuse_control(sf)
    hits = reused(sf, [i for i in ids if i in seen])
    for count, log in runs.items():
        out[f"analysts_{count}"] = summarize(log, seen, hits)
    out["warehouse_size_in_history"] = sorted({str(s["WAREHOUSE_SIZE"]) for s in seen.values()})
    out["clusters_in_history"] = sorted({int(s["CLUSTER_NUMBER"] or 0) for s in seen.values()})
    out["postgres_on_the_primary_seconds_median"] = postgres_medians()
    return out


def wait_until_suspended(sf: Snowflake, limit_minutes: int = 40) -> str:
    deadline = time.time() + limit_minutes * 60
    while (state := warehouse(sf)["state"]) != "SUSPENDED" and time.time() < deadline:
        time.sleep(15)
    return datetime.now(UTC).isoformat(timespec="seconds") if state == "SUSPENDED" else "did not suspend"


def save_day_ids(build: dict[str, list[str]], analysts: list[str]) -> None:
    """Keep the day's query ids (per build step, and the analysts' statements) in the local state file."""
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps({"build": build, "analysts": analysts}, indent=2) + "\n")


def load_day_ids(day: dict) -> tuple[dict[str, list[str]], list[str]]:
    """The ids saved by step_day. `day` is the published section, which holds the counts: the state
    file must be the same run's, or the history lookup would go to the wrong statements."""
    where = STATE.relative_to(ROOT)
    if not STATE.exists():
        raise SystemExit(
            f"cannot run bill: {where} is missing. It holds the day's query ids, which the results "
            "do not (they identify the deployment), and is written by the day step on the machine "
            "that ran it. Run the day step again, or restore the file."
        )
    state = json.loads(STATE.read_text())
    build, analysts = state["build"], state["analysts"]
    found = sum(len(ids) for ids in build.values()) + len(analysts)
    if found != day["statements"]:
        raise SystemExit(
            f"cannot run bill: {where} holds {found} statements but the results' day section "
            f"has {day['statements']}; it is from another run."
        )
    return build, analysts


def step_day(sf: Snowflake) -> dict:
    """One day's work on the warehouse, alone in a billing hour."""
    print("  waiting for the warehouse to suspend", flush=True)
    wait_until_suspended(sf)
    now = datetime.now(UTC)
    start = (now + timedelta(hours=1)).replace(minute=0, second=30, microsecond=0)
    print(f"  starting at {start:%H:%M:%S} UTC, alone in that billing hour", flush=True)
    time.sleep(max(0, (start - datetime.now(UTC)).total_seconds()))
    out: dict = {"warehouse": warehouse(sf), "started": datetime.now(UTC).isoformat(timespec="seconds")}
    build, build_ids = [], {}
    for name, statements in daily_build():
        started = time.perf_counter()
        done = sf.transaction(statements) if len(statements) > 1 else [sf.statement(statements[0])]
        build_ids[name] = [d[0] for d in done]
        entry = {"step": name, "statements": len(done),
                 "client_seconds": round(time.perf_counter() - started, 2)}  # fmt: skip
        if name == "contract_quality_check":
            entry["duplicates"] = int(done[0][1][0][0])
        else:
            entry["rows_deleted"], entry["rows_inserted"] = int(done[0][1][0][0]), int(done[1][1][0][0])
        build.append(entry)
        print(f"  {name}: {entry['client_seconds']} s", flush=True)
    out["build"] = build
    log = analysts(2, 1, "day")
    out["analysts"] = [{k: v for k, v in e.items() if k != "query_id"} for e in log]
    out["statements"] = sum(len(ids) for ids in build_ids.values()) + len(log)
    save_day_ids(build_ids, [e["query_id"] for e in log])
    out["last_statement"] = datetime.now(UTC).isoformat(timespec="seconds")
    print("  done; leaving the warehouse to suspend itself", flush=True)
    out["stopped"] = wait_until_suspended(sf)
    return out


def busy_seconds(spans: list[tuple[datetime, datetime]]) -> float:
    """The union of the statements' intervals, in seconds."""
    busy, edge = 0.0, None
    for start, end in sorted(spans):
        if edge is None or start > edge:
            busy += (end - start).total_seconds()
            edge = end
        elif end > edge:
            busy += (end - edge).total_seconds()
            edge = end
    return busy


def uptime_intervals(events: list[tuple[str, str, datetime]]) -> list[tuple[datetime, datetime | None]]:
    """The warehouse's running intervals from its events (name, state, time): from each
    RESUME_WAREHOUSE to the first SUSPEND_WAREHOUSE after it; an interval with no suspend in the
    events has no end. A resume while running is not a new start. The events history records
    SUSPEND_WAREHOUSE only as STARTED (WAREHOUSE_CONSISTENT follows within a tenth of a second),
    so the state is not used."""
    out: list[tuple[datetime, datetime | None]] = []
    running_since = None
    for name, _state, at in sorted(events, key=lambda e: e[2]):
        if name == "RESUME_WAREHOUSE" and running_since is None:
            running_since = at
        elif name == "SUSPEND_WAREHOUSE" and running_since is not None:
            out.append((running_since, at))
            running_since = None
    if running_since is not None:
        out.append((running_since, None))
    return out


def derived_uptime(first_start: datetime, last_end: datetime, auto_suspend: int, minimum: int = 60) -> dict:
    """The day's uptime from the statements alone: the warehouse resumes when the first statement
    arrives and suspends `auto_suspend` seconds after the last one ends; each resume is billed
    for at least `minimum` seconds."""
    work_span = (last_end - first_start).total_seconds()
    uptime = work_span + auto_suspend
    billed = max(uptime, minimum)
    return {
        "resume_taken_as": str(first_start),
        "suspend_taken_as": str(last_end + timedelta(seconds=auto_suspend)),
        "auto_suspend_seconds": auto_suspend,
        "first_statement_to_last_seconds": round(work_span, 3),
        "uptime_seconds": round(uptime, 3),
        "billed_seconds_with_the_minimum": round(billed, 3),
        "credits": round(billed / 3600 * CREDITS_AN_HOUR, 6),
        "auto_suspend_wait_share_of_uptime": round(auto_suspend / uptime, 3),
    }


def credit_price() -> float:
    """USD per Snowflake Enterprise credit in the cost model (AWS EU Dublin), cost/prices.yml."""
    return float(yaml.safe_load(PRICES.read_text())["snowflake"]["credit_enterprise"]["value"])


def step_bill(sf: Snowflake, day: dict) -> dict:
    """What the day cost. `derived` comes from the warehouse's own statement history and is there
    at once. `billed` comes from ACCOUNT_USAGE (lags up to about 3 hours): the hour's credits, the
    warehouse events, and every uptime interval in the hour, so the day's share can be separated
    from other work on the same warehouse. `landed` is false until the views hold the hour."""
    started = datetime.fromisoformat(day["started"])
    hour = started.replace(minute=0, second=0, microsecond=0)
    last = datetime.fromisoformat(day["last_statement"])
    until = last.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    wh, lo, hi = sf.warehouse, f"{hour:%Y-%m-%d %H:%M:%S}", f"{until:%Y-%m-%d %H:%M:%S}"
    build_ids, analyst_ids = load_day_ids(day)
    ids = [i for step in build_ids.values() for i in step] + analyst_ids
    seen = history(
        sf, ids, hours=int((datetime.now(UTC) - hour).total_seconds() // 3600) + 2, wait_seconds=60
    )
    out: dict = {
        "window": [lo + " UTC", hi + " UTC"],
        "statements_in_history": f"{len(seen)} of {len(ids)}",
    }
    busy = busy_seconds([(s["START_TIME"], s["END_TIME"]) for s in seen.values()])
    day_start = min((s["START_TIME"] for s in seen.values()), default=None)
    day_end = max((s["END_TIME"] for s in seen.values()), default=None)
    if day_start and day_end:
        out["derived"] = {
            "source": "INFORMATION_SCHEMA.QUERY_HISTORY, the day's statements by query id",
            "first_statement_start": str(day_start),
            "last_statement_end": str(day_end),
            **derived_uptime(day_start, day_end, int(day["warehouse"]["auto_suspend"])),
            "credits_at": f"{CREDITS_AN_HOUR} credits an hour (X-Small, Gen2, AWS)",
            "work_seconds": round(busy, 2),
            "queued_provisioning_seconds": round(
                sum(int(s["QUEUED_PROVISIONING_TIME"] or 0) for s in seen.values()) / 1000, 1
            ),
            "build_executing_seconds": round(
                sum(
                    int(seen[i]["EXECUTION_TIME"] or 0)
                    for step in build_ids.values()
                    for i in step
                    if i in seen
                )
                / 1000,
                1,
            ),
        }  # fmt: skip
        out["derived"]["usd_at_the_cost_models_credit_price"] = round(
            out["derived"]["credits"] * credit_price(), 5
        )
    columns = "START_TIME, END_TIME, CREDITS_USED, CREDITS_USED_COMPUTE, CREDITS_USED_CLOUD_SERVICES"
    metering = sf.sql(f"SELECT {columns} FROM SNOWFLAKE.ACCOUNT_USAGE.WAREHOUSE_METERING_HISTORY "
                      f"WHERE WAREHOUSE_NAME = '{wh}' AND START_TIME >= '{lo}' AND START_TIME < '{hi}' "
                      "ORDER BY 1")  # fmt: skip
    events = sf.sql(  # no QUERY_ID column: a query id is not published
        "SELECT TIMESTAMP, EVENT_NAME, EVENT_REASON, EVENT_STATE, SIZE "
        "FROM SNOWFLAKE.ACCOUNT_USAGE.WAREHOUSE_EVENTS_HISTORY "
        f"WHERE WAREHOUSE_NAME = '{wh}' AND TIMESTAMP >= '{lo}' AND TIMESTAMP < '{hi}' ORDER BY TIMESTAMP"
    )
    intervals = uptime_intervals([(e[1], e[3], e[0]) for e in events])
    day_interval = next(
        (iv for iv in intervals if day_start and iv[0] <= day_start + timedelta(seconds=5)
         and (iv[1] is None or iv[1] >= day_end)),
        None,
    )  # fmt: skip
    closed = day_interval is not None and day_interval[1] is not None
    out["billed"] = {
        "landed": bool(metering) and bool(events) and closed,
        "source": "SNOWFLAKE.ACCOUNT_USAGE.WAREHOUSE_METERING_HISTORY and WAREHOUSE_EVENTS_HISTORY",
        "metering_rows": [[str(r[0]), str(r[1]), *(float(c) for c in r[2:])] for r in metering]
        or "not landed yet",
        "credits_billed_in_the_window": round(sum(float(r[2]) for r in metering), 5) if metering else None,
        "events": [[str(e[0]), *e[1:]] for e in events] or "not landed yet",
        "uptime_intervals": [
            {"resume": str(a), "suspend": str(b) if b else None,
             "seconds": round((b - a).total_seconds(), 1) if b else None}
            for a, b in intervals
        ],
        "day_interval": None if not day_interval else {
            "resume": str(day_interval[0]),
            "suspend": str(day_interval[1]) if day_interval[1] else None,
            "seconds": round((day_interval[1] - day_interval[0]).total_seconds(), 1) if closed else None,
        },
        "other_intervals_in_the_window": [
            {"resume": str(a), "suspend": str(b) if b else None,
             "seconds": round((b - a).total_seconds(), 1) if b else None}
            for a, b in intervals if (a, b) != day_interval
        ],
    }  # fmt: skip
    if closed and metering and all(b for _, b in intervals):
        # Compute credits only: cloud services are billed only beyond 10% of the day's compute.
        compute = sum(float(r[3]) for r in metering)
        total = sum(max((b - a).total_seconds(), 60) for a, b in intervals)  # each resume bills 60 s at least
        mine = max((day_interval[1] - day_interval[0]).total_seconds(), 60)
        out["billed"]["day_share_if_credits_follow_uptime"] = {
            "assumption": "compute credits proportional to billed uptime seconds within the window",
            "compute_credits_in_the_window": round(compute, 5),
            "billed_uptime_seconds_in_the_window": round(total, 1),
            "credits_an_hour_implied": round(compute / (total / 3600), 3),
            "share": round(mine / total, 4),
            "credits": round(compute * mine / total, 5),
        }
    if not out["billed"]["landed"]:
        out["billed"]["note"] = "not landed yet: ACCOUNT_USAGE lags up to about 3 hours; run bill again"
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("steps", nargs="+", choices=("load", "speed", "day", "bill"))
    args = ap.parse_args()
    result = json.loads(RESULT.read_text()) if RESULT.exists() else {}
    sf = Snowflake(schema=SCHEMA if "load" not in args.steps else None, query_tag="dpa-poc workload")
    result.update(version(sf))
    for step in args.steps:
        print(step, flush=True)
        if step == "bill":
            result["bill"] = step_bill(sf, result["day"])
        else:
            result[step] = {"load": step_load, "speed": step_speed, "day": step_day}[step](sf)
        write_result(RESULT, result)
        print(json.dumps(result[step], default=str)[:1500], flush=True)
    sf.close()
    print(f"wrote {RESULT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
