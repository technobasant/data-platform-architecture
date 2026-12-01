"""The Snowflake half of the proof of concept (poc/snowflake): its pure functions.

Nothing here connects to Snowflake: the SQL builders, the percentile and uptime arithmetic, the
Terraform environment, and the guard that keeps the account out of a results file.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
POC = ROOT / "poc" / "snowflake"


def load(name: str):
    """A poc/snowflake module by file name (the directory is not a package)."""
    sys.path.insert(0, str(POC))
    spec = importlib.util.spec_from_file_location(f"snowflake_poc_{name}", POC / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


conn = load("conn")
run = load("run")
workload = load("workload")
terraform = load("terraform")

ACCOUNT, USER = "ACMEORG-DATA42", "SERVICE_PERSON"


@pytest.fixture
def identity(monkeypatch):
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", ACCOUNT)
    monkeypatch.setenv("SNOWFLAKE_USER", USER)


def at(minutes: float) -> datetime:
    return datetime(2026, 12, 1, 12, 0, tzinfo=UTC) + timedelta(minutes=minutes)


# conn.py ------------------------------------------------------------------------------


def test_the_connector_is_imported_late() -> None:
    """The tests, and any caller that only builds SQL, need not have the snowflake group installed."""
    tree = ast.parse((POC / "conn.py").read_text())
    top = [n for n in tree.body if isinstance(n, ast.Import | ast.ImportFrom)]
    assert not [n for n in top if "snowflake" in ast.dump(n)]


def test_error_format_keeps_the_code_and_one_line() -> None:
    text = conn.format_error(2003, "42S02", "SQL compilation error:\n  Object 'X' does not exist.")
    assert text == "002003 (42S02): SQL compilation error: Object 'X' does not exist."
    assert conn.format_error(None, None, "plain\nmessage") == "plain message"


def test_pseudonym_is_the_databricks_one() -> None:
    """The two halves pseudonymise readers alike: the function is copied, and this keeps the copies equal."""
    source = (ROOT / "poc" / "databricks" / "governance.py").read_text()
    functions = [n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef)]
    node = next(n for n in functions if n.name == "pseudonym")
    scope: dict = {}
    exec("import hashlib\n" + ast.unparse(node), scope)
    for who in ("alice@example.test", "SOME_ROLE", "", None):
        assert conn.pseudonym(who) == scope["pseudonym"](who)
    assert conn.pseudonym("alice@example.test").startswith("principal-")
    assert conn.pseudonym(None) == "unknown"


def test_forbidden_words_are_the_account_its_parts_and_the_user(identity) -> None:
    words = conn.forbidden()
    assert {ACCOUNT, "ACMEORG", "DATA42", USER, "/Users/", "/home/"} <= set(words)


def test_leaks_ignore_case(identity) -> None:
    assert conn.leaks("the acmeorg-data42 account", conn.forbidden())
    assert not conn.leaks("Snowflake Enterprise, AWS", conn.forbidden())


def test_a_results_file_with_the_account_is_refused(identity, tmp_path) -> None:
    with pytest.raises(RuntimeError, match="identifying"):
        conn.write_result(tmp_path / "r.json", {"note": f"connected to {ACCOUNT}"})
    with pytest.raises(RuntimeError, match="identifying"):
        conn.write_result(tmp_path / "r.json", {"path": "/Users/someone/key.p8"})
    assert not (tmp_path / "r.json").exists()
    conn.write_result(tmp_path / "ok.json", {"region": "AWS_AP_SOUTH_1", "tick": "✔"})
    assert json.loads((tmp_path / "ok.json").read_text())["tick"] == "✔"


def test_redact_blanks_the_account_the_user_and_paths(identity) -> None:
    text = f"401 for {USER} on {ACCOUNT.lower()} reading /Users/someone/.snowflake/key.p8 failed"
    out = conn.redact(text)
    assert not conn.leaks(out, conn.forbidden())
    assert "<path>" in out
    assert out.count("<redacted>") == 2


# run.py -------------------------------------------------------------------------------


def test_the_policy_body_masks_personal_for_everyone_outside_the_readers() -> None:
    body = run.mask_body()
    assert "SYSTEM$GET_TAG_ON_CURRENT_COLUMN('DPA_POC.POC.CLASS') = 'personal'" in body
    assert "NOT IS_ROLE_IN_SESSION('DPA_POC_PERSONAL_READERS')" in body
    assert body.endswith("ELSE v END")
    assert "THEN '***'" in body
    assert "THEN NULL" in run.mask_body(mask="NULL")


def test_contract_types_map_to_snowflake_types() -> None:
    assert run.TYPES == {
        "integer": "NUMBER(38,0)",
        "string": "VARCHAR",
        "number": "NUMBER(10,2)",
        "timestamp": "TIMESTAMP_NTZ",
    }


def test_sample_values_have_the_column_type() -> None:
    assert run.sample({"logicalType": "integer", "name": "n"}) == "1"
    assert run.sample({"logicalType": "string", "name": "email"}) == "'email-value'"
    assert run.sample({"logicalType": "timestamp", "name": "t"}).endswith("::TIMESTAMP_NTZ")


# workload.py: SQL builders ------------------------------------------------------------


def test_ids_come_from_the_generator() -> None:
    sql = workload.rows_of(5, 15)
    assert "SEQ8()" in sql
    assert "GENERATOR(ROWCOUNT => 10)" in sql
    assert sql.startswith("SELECT 5 + SEQ8() AS id")


def test_events_are_a_deterministic_function_of_the_id() -> None:
    sql = workload.events_select(0, 350_000)
    assert "HASH(id, 'type')" in sql and "HASH(id, 'user')" in sql
    assert "RANDOM" not in sql.upper()
    assert "GENERATOR(ROWCOUNT => 350000)" in sql
    assert "2026-07-02" in sql


def test_the_event_clock_spans_ninety_days() -> None:
    """Event 31,500,000 would land at day 90: the step is 90 days of microseconds over the count."""
    a, b = map(int, re.search(r"id \* (\d+) / (\d+)", workload.STEP).groups())
    assert a * workload.DAYS * workload.EVENTS_A_DAY / b == pytest.approx(workload.DAYS * 86_400 * 1_000_000)


def test_the_mart_select_filters_only_when_given_a_date() -> None:
    assert "WHERE" not in workload.mart_select()
    assert "WHERE e.event_at >= '2026-09-28 00:00:00'::TIMESTAMP_NTZ" in workload.mart_select("2026-09-28")
    assert workload.mart_select().strip().endswith("GROUP BY ALL")


def test_the_daily_build_is_three_steps_two_of_them_transactions() -> None:
    steps = dict(workload.daily_build())
    assert list(steps) == ["load_the_day", "replace_the_mart_window", "contract_quality_check"]
    load_day, replace, quality = steps.values()
    assert load_day[0].startswith("DELETE FROM events") and load_day[1].startswith("INSERT INTO events")
    assert "2026-09-30" in load_day[0]
    assert replace[0].startswith("DELETE FROM fct_daily_usage")
    assert "DATE '2026-09-28'" in replace[0]  # the two-day look-back of decision 0008
    assert replace[1].startswith("INSERT INTO fct_daily_usage")
    assert len(quality) == 1 and "select" in quality[0].lower()


def test_the_new_day_follows_the_last_loaded_event() -> None:
    first = workload.DAYS * workload.EVENTS_A_DAY
    assert f"{first} + SEQ8()" in dict(workload.daily_build())["load_the_day"][1]


def test_the_four_bi_queries_are_the_baselines_in_snowflake_dialect() -> None:
    queries = workload.bi_queries()
    assert len(queries) == 4
    for sql in queries.values():
        assert "timestamptz" not in sql.lower()
        assert not sql.endswith(";")
    assert any("::TIMESTAMP_NTZ" in sql for sql in queries.values())


# workload.py: arithmetic --------------------------------------------------------------


def test_percentile_is_the_databricks_p95() -> None:
    values = list(range(1, 101))
    assert workload.percentile(values, 0.95) == 96
    assert workload.percentile(values, 0.5) == 51
    assert workload.percentile([3.0], 0.95) == 3.0
    assert workload.percentile([4, 1, 3, 2], 1.0) == 4  # never past the end


def history_row(total: int, execution: int, queued: int = 0, status: str = "SUCCESS") -> dict:
    return {"EXECUTION_STATUS": status, "TOTAL_ELAPSED_TIME": total, "EXECUTION_TIME": execution,
            "QUEUED_OVERLOAD_TIME": queued, "BYTES_SCANNED": 1000}  # fmt: skip


def test_summarize_takes_times_from_the_history_and_counts_cache_hits() -> None:
    log = [{"query": "a", "query_id": f"a{i}"} for i in range(4)] + [{"query": "b", "query_id": "b0"}]
    seen = {
        "a0": history_row(1000, 900),
        "a1": history_row(2000, 1800),
        "a2": history_row(3000, 2700, queued=500),
        "a3": history_row(4000, 3600),
        "b0": history_row(10_000, 9000),
    }
    out = workload.summarize(log, seen, cache_hits={"a3"})
    assert (out["queries"], out["in_history"], out["from_result_cache"], out["executed"]) == (5, 5, 1, 5)
    a = out["by_query"]["a"]
    assert a["runs"] == 4
    assert a["seconds_median"] == 2.5  # of 1, 2, 3, 4 s
    assert a["seconds_p95"] == 4.0
    assert a["queued_seconds_max"] == 0.5
    assert a["executing_seconds_median"] == 2.25
    assert out["by_query"]["b"]["seconds_median"] == 10.0
    assert out["queued_seconds_total"] == 0.5


def test_summarize_skips_statements_the_history_does_not_show() -> None:
    log = [{"query": "a", "query_id": "x"}, {"query": "a", "query_id": "y"}]
    out = workload.summarize(log, {"x": history_row(1000, 1000)}, set())
    assert (out["queries"], out["in_history"]) == (2, 1)


def test_busy_time_is_the_union_of_the_intervals() -> None:
    spans = [(at(0), at(10)), (at(5), at(12)), (at(20), at(21)), (at(20.5), at(20.75))]
    assert workload.busy_seconds(spans) == (12 + 1) * 60
    assert workload.busy_seconds([]) == 0


def test_uptime_intervals_run_from_each_resume_to_the_suspend_after_it() -> None:
    events = [
        ("SUSPEND_WAREHOUSE", "STARTED", at(30)),  # already suspended: ignored
        ("RESUME_WAREHOUSE", "STARTED", at(0)),
        ("RESUME_WAREHOUSE", "STARTED", at(5)),  # already running: not a new start
        ("SUSPEND_WAREHOUSE", "STARTED", at(19)),  # the history records suspends only as STARTED
        ("WAREHOUSE_CONSISTENT", "COMPLETED", at(19)),
        ("RESUME_WAREHOUSE", "STARTED", at(40)),  # never suspended in the window: open
    ]
    assert workload.uptime_intervals(events) == [(at(0), at(19)), (at(40), None)]
    assert workload.uptime_intervals([]) == []


def test_derived_uptime_is_the_statements_plus_the_auto_suspend_wait() -> None:
    out = workload.derived_uptime(at(0), at(0.5), 60)  # 30 s of statements, then 60 s of waiting
    assert out["uptime_seconds"] == 90
    assert out["credits"] == pytest.approx(90 / 3600 * 1.35)  # an X-Small Gen2 warehouse's rate
    assert out["auto_suspend_wait_share_of_uptime"] == pytest.approx(0.667, abs=0.001)
    # a resume is billed for at least 60 s
    assert workload.derived_uptime(at(0), at(0), 10)["billed_seconds_with_the_minimum"] == 60


def test_credits_are_priced_from_the_cost_model() -> None:
    assert workload.credit_price() == pytest.approx(3.9)


def test_the_warehouse_rate_is_the_cost_models() -> None:
    prices = workload.yaml.safe_load(workload.PRICES.read_text())["snowflake"]
    assert prices["xsmall_gen2_warehouse_credits_per_hour"]["value"] == workload.CREDITS_AN_HOUR


# terraform.py -------------------------------------------------------------------------


def test_the_account_is_split_into_organisation_and_name() -> None:
    assert terraform.account_parts("ACMEORG-DATA42") == ("ACMEORG", "DATA42")
    assert terraform.account_parts("ORG-ACCOUNT-WITH-DASHES") == ("ORG", "ACCOUNT-WITH-DASHES")
    with pytest.raises(ValueError, match="ORGANISATION-ACCOUNT"):
        terraform.account_parts("xy12345")


def test_the_provider_environment_is_key_pair_with_the_account_in_two_parts() -> None:
    env = {
        "SNOWFLAKE_ACCOUNT": "ORG-ACC",
        "SNOWFLAKE_PRIVATE_KEY_FILE": "/somewhere/key.p8",
        "SNOWFLAKE_USER": "U",
        "SNOWFLAKE_ROLE": "R",
        "SNOWFLAKE_WAREHOUSE": "WH",
        "PATH": "/bin",
    }
    out = terraform.provider_env(env, "KEY-CONTENTS")
    assert out["SNOWFLAKE_ORGANIZATION_NAME"] == "ORG" and out["SNOWFLAKE_ACCOUNT_NAME"] == "ACC"
    assert out["SNOWFLAKE_AUTHENTICATOR"] == "SNOWFLAKE_JWT"
    assert out["SNOWFLAKE_PRIVATE_KEY"] == "KEY-CONTENTS"
    assert out["TF_VAR_warehouse"] == "WH"
    assert "SNOWFLAKE_ACCOUNT" not in out and "SNOWFLAKE_PRIVATE_KEY_FILE" not in out
    assert out["PATH"] == "/bin"


def test_the_state_list_gives_the_resource_types() -> None:
    state = ["snowflake_tag.class", 'snowflake_tag_association.class["personal"]', "snowflake_schema.poc", ""]
    assert terraform.kinds_of(state) == {"snowflake_tag", "snowflake_tag_association", "snowflake_schema"}


def test_coverage_ticks_what_the_state_holds() -> None:
    covered = terraform.coverage({"snowflake_schema", "snowflake_tag"})
    assert covered["the schema"] == terraform.OK
    assert covered["the policy attached to the tag"] == terraform.OK  # an argument of the tag
    assert covered["the masking policy, its body inside the resource"] == terraform.NO
    assert set(covered) == set(terraform.OBJECTS)


def test_the_configuration_pins_the_provider_and_holds_no_connection() -> None:
    main = (POC / "terraform" / "main.tf").read_text()
    assert 'source  = "snowflakedb/snowflake"' in main and 'version = "2.24.0"' in main
    provider = main.split('provider "snowflake" {')[1].split("\n}")[0]
    for secret in ("private_key", "password", "organization_name", "account_name", "user"):
        assert secret not in provider


QUERY_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def test_no_results_file_holds_a_snowflake_query_id() -> None:
    """A query id carries the deployment's identifiers: the day's ids stay in the local state file."""
    files = sorted((ROOT / "results").glob("poc-snowflake*.json"))
    assert files
    for path in files:
        assert not QUERY_ID.findall(path.read_text()), f"{path.name} holds a query id"


def test_bill_reads_the_days_ids_from_the_local_state_file(monkeypatch, tmp_path) -> None:
    state = tmp_path / "state" / "day-ids.json"
    monkeypatch.setattr(workload, "STATE", state)
    monkeypatch.setattr(workload, "ROOT", tmp_path)
    day = {"statements": 3}
    with pytest.raises(SystemExit, match="day-ids.json is missing"):
        workload.load_day_ids(day)
    workload.save_day_ids({"load": ["a", "b"]}, ["c"])
    assert workload.load_day_ids(day) == ({"load": ["a", "b"]}, ["c"])
    with pytest.raises(SystemExit, match="from another run"):
        workload.load_day_ids({"statements": 4})
