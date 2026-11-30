"""cdc/reports.py: the platform reader answers all three reports, whichever named parameters each uses."""

from datetime import UTC, datetime

import duckdb

from cdc import reports


def staging_file(path):
    con = duckdb.connect(str(path))
    con.execute("set TimeZone = 'UTC'")
    con.execute("create table stg_plans (plan_id int, plan_name varchar)")
    con.execute("insert into stg_plans values (1, 'free'), (2, 'pro')")
    con.execute(
        "create table stg_accounts (account_id int, plan_id int, signup_at timestamptz, is_current bool)"
    )
    con.execute(
        "insert into stg_accounts values (1, 1, '2026-01-01', true), (2, 2, '2026-02-01', true),"
        " (2, 1, '2026-01-15', false), (3, 2, '2026-12-31', true)"
    )
    con.execute(
        "create table stg_events (event_id int, account_id int, user_id int, event_day date,"
        " event_at timestamptz, received_at timestamptz)"
    )
    con.execute(
        "insert into stg_events values"
        " (1, 1, 10, '2026-11-29', '2026-11-29 10:00:00+00', '2026-11-29 10:00:01+00'),"
        " (2, 2, 20, '2026-11-29', '2026-11-29 11:00:00+00', '2026-11-29 11:00:01+00'),"
        " (3, 2, 21, '2026-11-30', '2026-11-30 09:00:00+00', '2026-11-30 09:00:01+00'),"
        " (4, 2, 22, '2026-11-30', '2026-11-30 12:00:00+00', '2026-11-30 12:00:01+00'),"
        " (5, 1, 10, '2026-10-01', '2026-10-01 10:00:00+00', '2026-10-01 10:00:01+00')"
    )
    con.close()


def test_platform_reader_answers_every_report(tmp_path, monkeypatch):
    staging_file(tmp_path / "staging.duckdb")
    monkeypatch.setattr(reports, "STAGING", tmp_path / "staging.duckdb")
    out = reports.run(datetime(2026, 11, 30, 10, tzinfo=UTC), days=7, reader="platform")
    assert out["answered_from"] == "platform"
    assert set(out["answers"]) == set(reports.DUCK)
    # events received after the as-of time and events before the window are left out
    assert out["answers"]["events_per_day_per_plan"] == [
        ["2026-11-29", "free", "1"],
        ["2026-11-29", "pro", "1"],
        ["2026-11-30", "pro", "1"],
    ]
    assert out["answers"]["active_users_per_account"] == [["2", "2"], ["1", "1"]]
    # the account that signs up after the as-of time is not counted
    assert out["answers"]["accounts_per_plan"] == [["free", "1"], ["pro", "1"]]


def test_reader_switch_is_one_config_line(tmp_path, monkeypatch):
    monkeypatch.setattr(reports, "OUT", tmp_path)
    monkeypatch.setattr(reports, "CONFIG", tmp_path / "reports.json")
    assert reports.get_reader() == "replica"
    reports.set_reader("platform")
    assert reports.get_reader() == "platform"
    reports.set_reader("replica")
    assert reports.get_reader() == "replica"
