"""The pgoutput decoder against byte fixtures written out from the protocol's message layouts
(PostgreSQL manual, "Logical Replication Message Formats"). No database, no driver."""

from datetime import UTC, datetime

import pytest

from cdc import pgoutput

# LSN 1/00000A28, commit time 2000-01-01 00:00:01 UTC, xid 742.
BEGIN = bytes.fromhex("42 0000000100000a28 00000000000f4240 000002e6")
COMMIT = bytes.fromhex("43 00 0000000100000a28 0000000100000a58 00000000000f4240")
# relation 16385 public.users, replica identity 'd', user_id bigint (key), email text
RELATION = bytes.fromhex(
    "52 00004001 7075626c696300 757365727300 64 0002"
    " 01 757365725f696400 00000014 ffffffff"
    " 00 656d61696c00 00000019 ffffffff"
)
INSERT = bytes.fromhex("49 00004001 4e 0002 74 00000001 37 74 0000000d 61406578616d706c652e636f6d")
UPDATE = bytes.fromhex("55 00004001 4e 0002 74 00000001 37 6e")
UPDATE_TOAST = bytes.fromhex("55 00004001 4e 0002 74 00000001 37 75")
UPDATE_KEY_CHANGED = bytes.fromhex("55 00004001 4b 0002 74 00000001 37 6e 4e 0002 74 00000001 38 6e")
DELETE = bytes.fromhex("44 00004001 4b 0002 74 00000001 37 6e")
TRUNCATE = bytes.fromhex("54 00000001 00 00004001")


def feed_all(*messages: bytes) -> pgoutput.Transaction:
    decoder = pgoutput.Decoder()
    result = None
    for m in messages:
        result = decoder.feed(m) or result
    assert result is not None
    return result


def test_transaction_header_and_positions():
    txn = feed_all(BEGIN, RELATION, INSERT, COMMIT)
    assert txn.xid == 742
    assert txn.commit_lsn == 0x1_00000A28
    assert txn.end_lsn == 0x1_00000A58
    assert txn.commit_ts == datetime(2000, 1, 1, 0, 0, 1, tzinfo=UTC)
    assert pgoutput.format_lsn(txn.commit_lsn) == "1/A28"
    assert pgoutput.parse_lsn("1/A28") == txn.commit_lsn


def test_insert_carries_typed_values_and_the_key():
    change = feed_all(BEGIN, RELATION, INSERT, COMMIT).changes[0]
    assert (change.seq, change.tbl, change.op) == (0, "users", "I")
    assert change.key == {"user_id": 7}
    assert change.row == {"user_id": 7, "email": "a@example.com"}


def test_changes_are_numbered_in_order_within_the_transaction():
    txn = feed_all(BEGIN, RELATION, INSERT, UPDATE, DELETE, TRUNCATE, COMMIT)
    assert [(c.seq, c.op) for c in txn.changes] == [(0, "I"), (1, "U"), (2, "D"), (3, "T")]


def test_update_without_old_tuple_takes_the_key_from_the_new_row():
    change = feed_all(BEGIN, RELATION, UPDATE, COMMIT).changes[0]
    assert change.key == {"user_id": 7}
    assert change.row == {"user_id": 7, "email": None}


def test_unchanged_toast_column_is_left_out_of_the_row():
    change = feed_all(BEGIN, RELATION, UPDATE_TOAST, COMMIT).changes[0]
    assert change.row == {"user_id": 7}


def test_update_that_changes_the_key_is_a_delete_of_the_old_key_then_the_new_row():
    txn = feed_all(BEGIN, RELATION, UPDATE_KEY_CHANGED, COMMIT)
    assert [(c.op, c.key) for c in txn.changes] == [("D", {"user_id": 7}), ("U", {"user_id": 8})]


def test_delete_row_holds_only_the_key():
    change = feed_all(BEGIN, RELATION, DELETE, COMMIT).changes[0]
    assert (change.op, change.key, change.row) == ("D", {"user_id": 7}, {"user_id": 7})


def test_truncate_names_the_table():
    change = feed_all(BEGIN, RELATION, TRUNCATE, COMMIT).changes[0]
    assert (change.tbl, change.op, change.key) == ("users", "T", {})


def test_nothing_is_returned_before_commit():
    decoder = pgoutput.Decoder()
    assert [decoder.feed(m) for m in (BEGIN, RELATION, INSERT)] == [None, None, None]
    assert decoder.feed(COMMIT) is not None


def test_relation_message_is_remembered_across_transactions():
    decoder = pgoutput.Decoder()
    decoder.feed(BEGIN)
    decoder.feed(RELATION)
    decoder.feed(COMMIT)
    decoder.feed(BEGIN)
    decoder.feed(INSERT)  # no Relation message again: Postgres sends it once per session
    assert decoder.feed(COMMIT).changes[0].tbl == "users"
    rel = decoder.relations[16385]
    assert [(c.name, c.is_key, c.type_oid) for c in rel.columns] == [
        ("user_id", True, 20),
        ("email", False, 25),
    ]


def test_truncated_message_is_an_error():
    decoder = pgoutput.Decoder()
    with pytest.raises(ValueError):
        decoder.feed(BEGIN[:-2])


def test_unknown_message_type_is_an_error():
    with pytest.raises(ValueError):
        pgoutput.Decoder().feed(b"Z")
