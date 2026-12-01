"""Erasure by identifier matches a whole JSON value, never a part of one."""

import json

import pytest

duckdb = pytest.importorskip("duckdb")

from cdc import erase  # noqa: E402


@pytest.fixture
def con():
    con = duckdb.connect()
    con.execute("""create table raw_changes (commit_lsn bigint, xid bigint, seq_in_txn bigint,
        commit_ts timestamptz, captured_at timestamptz, tbl varchar, op varchar, key json, "row" json)""")
    return con


def add(con, tbl: str, row: dict, op: str = "U") -> None:
    con.execute(
        "insert into raw_changes values (1, 1, 1, now(), now(), ?, ?, ?, ?)",
        [tbl, op, json.dumps({"id": row.get("user_id", 0)}), json.dumps(row)],
    )


def left(con) -> list[str]:
    return sorted(r[0] for r in con.execute('select "row"::varchar from raw_changes').fetchall())


def test_a_name_is_not_found_inside_a_longer_name(con):
    add(con, "users", {"user_id": 12, "full_name": "User 12"})
    add(con, "users", {"user_id": 123, "full_name": "User 123"})
    add(con, "users", {"user_id": 99, "full_name": "Big User 12"})
    request = {"user_id": 12, "emails": [], "full_names": ["User 12"]}
    deleted = erase.delete_by_identifier(con, erase.quoted_needles(request))
    assert deleted == {"users": 1}
    assert len(left(con)) == 2
    assert all('"User 12"' not in row for row in left(con))
    assert any("User 123" in row for row in left(con))
    assert any("Big User 12" in row for row in left(con))


def test_an_address_is_not_found_inside_a_longer_address(con):
    add(con, "users", {"user_id": 1, "email": "a@x.test"})
    add(con, "users", {"user_id": 2, "email": "ba@x.test"})
    add(con, "users", {"user_id": 3, "email": "a@x.test.example"})
    request = {"user_id": 1, "emails": ["a@x.test"], "full_names": []}
    assert erase.delete_by_identifier(con, erase.quoted_needles(request)) == {"users": 1}
    rows = left(con)
    assert len(rows) == 2
    assert any("ba@x.test" in row for row in rows)
    assert any("a@x.test.example" in row for row in rows)


def test_an_email_ignores_case_and_a_name_does_not(con):
    add(con, "users", {"user_id": 1, "email": "A@X.test", "full_name": "ann lee"})
    add(con, "events", {"event_id": 7, "payload": {"to": "a@X.TEST"}})
    add(con, "users", {"user_id": 5, "email": "other@x.test", "full_name": "Ann Lee"})
    by_email = {"user_id": 1, "emails": ["a@x.test"], "full_names": []}
    assert erase.delete_by_identifier(con, erase.quoted_needles(by_email)) == {"users": 1, "events": 1}
    by_name = {"user_id": 5, "emails": [], "full_names": ["ANN LEE"]}
    assert erase.delete_by_identifier(con, erase.quoted_needles(by_name)) == {}
    assert len(left(con)) == 1


def test_a_value_with_escapes_is_found_in_either_json_spelling(con):
    name = 'Zoë "Zed" Quinn'
    con.execute(
        "insert into raw_changes values (1, 1, 1, now(), now(), 'users', 'I', '{}', ?)",
        [json.dumps({"full_name": name})],  # ASCII-escaped, the way json.dumps writes it
    )
    con.execute(
        "insert into raw_changes values (1, 1, 2, now(), now(), 'users', 'I', '{}', ?)",
        [json.dumps({"full_name": name}, ensure_ascii=False)],
    )
    request = {"user_id": 1, "emails": [], "full_names": [name]}
    assert erase.delete_by_identifier(con, erase.quoted_needles(request)) == {"users": 2}


def test_labels_name_people_in_selection_order_and_identifiers_name_no_value():
    assert [erase.label(i) for i in range(3)] == ["user A", "user B", "user C"]
    request = {"user_id": 7, "emails": ["a@x.test"], "full_names": ["Ann", "Ann B"]}
    found = erase.identifiers(request)
    assert [i["label"] for i in found] == ["email#0", "full_name#0", "full_name#1"]
    assert [i["ci"] for i in found] == [True, False, False]
    assert all(i["quoted"][0].startswith('"') and i["quoted"][0].endswith('"') for i in found)


TARGET = "rewrite.person@erasure-test.example"
LIVE = "live.person@erasure-test.example"


def raw_file(directory):
    """A DuckDB file where DELETE, CHECKPOINT and VACUUM have left the deleted bytes in place."""
    path = directory / "raw.duckdb"
    con = duckdb.connect(str(path))
    con.execute("set force_compression = 'uncompressed'")
    con.execute('create table raw_changes (tbl varchar, "row" varchar)')
    con.execute("create table erasure_log (user_id bigint, rows_deleted varchar)")
    con.execute(
        "insert into raw_changes select 'users', '{\"user_id\": ' || i || ', \"email\": \"user' || i"
        " || '@example.test\"}' from range(1, 5001) r(i)"
    )
    con.execute(
        "insert into raw_changes values ('users', ?), ('users', ?), ('events', ?)",
        [json.dumps({"email": TARGET}), json.dumps({"email": TARGET}), json.dumps({"to": LIVE})],
    )
    con.execute("insert into erasure_log values (7, '{}')")
    con.execute("checkpoint")
    con.execute("delete from raw_changes where strpos(\"row\", ?) > 0 and tbl = 'users'", [TARGET])
    con.execute("checkpoint")
    con.execute("vacuum")
    con.execute("checkpoint")
    con.close()
    return path


def occurrences(path, text: str) -> int:
    return path.read_bytes().count(text.encode())


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(erase, "capture_running", lambda: None)


def uncompressed(monkeypatch):
    """Make the connections rewrite_raw opens write uncompressed segments, so that live text stays
    readable in the copy: the positive control that makes a 0 for the deleted value mean something."""
    real = duckdb.connect

    def connect(*args, **kwargs):
        con = real(*args, **kwargs)
        con.execute("set force_compression = 'uncompressed'")
        return con

    monkeypatch.setattr(erase.duckdb, "connect", connect)


def test_rewrite_drops_deleted_bytes_and_keeps_live_rows(tmp_path, quiet, monkeypatch):
    path = raw_file(tmp_path)
    assert occurrences(path, TARGET) > 0  # the control: DELETE, CHECKPOINT and VACUUM left the bytes
    assert occurrences(path, LIVE) > 0
    con = duckdb.connect(str(path), read_only=True)
    live_before = con.execute("select count(*) from raw_changes").fetchone()[0]
    con.close()
    with monkeypatch.context() as patch:
        uncompressed(patch)
        result = erase.rewrite_raw(path)
    assert occurrences(path, TARGET) == 0
    assert occurrences(path, LIVE) > 0  # the copy is readable text, so the 0 above is a real absence
    con = duckdb.connect(str(path), read_only=True)
    assert con.execute("select count(*) from raw_changes").fetchone()[0] == live_before == 5001
    assert con.execute("select count(*) from erasure_log").fetchone()[0] == 1
    con.close()
    assert result["tables_row_counts_equal"] == 2
    assert result["files_left_beside_raw"] == 0
    assert result["bytes_before"] > 0 and result["bytes_after"] > 0


def test_rewrite_leaves_nothing_else_in_the_directory(tmp_path, quiet):
    path = raw_file(tmp_path)
    (tmp_path / "raw.duckdb.rewrite").write_bytes(b"left by a run that died")
    (tmp_path / "raw.duckdb.wal").write_bytes(b"a log that must not be replayed on the copy")
    result = erase.rewrite_raw(path)
    assert sorted(f.name for f in tmp_path.iterdir()) == ["raw.duckdb"]
    assert result["old_wal_files_removed"] == 1
    con = duckdb.connect(str(path))  # opens: no stale log was left to replay
    assert con.execute("select count(*) from raw_changes").fetchone()[0] == 5001
    con.close()
    assert sorted(f.name for f in tmp_path.iterdir()) == ["raw.duckdb"]


def test_rewrite_refuses_while_capture_runs(tmp_path, monkeypatch):
    path = raw_file(tmp_path)
    monkeypatch.setattr(erase, "capture_running", lambda: "a pid file says so")
    with pytest.raises(SystemExit, match="refused"):
        erase.rewrite_raw(path)
    assert occurrences(path, TARGET) > 0  # untouched
