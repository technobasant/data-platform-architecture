"""Decoder for PostgreSQL's `pgoutput` logical replication messages, protocol version 1.

Pure Python, no database driver: the capture process feeds it the payload of each
replication message and gets back one finished transaction at a time, at Commit. Version 1
sends a transaction only once it has committed, so a Transaction here is always whole.

Message layouts (integers are big-endian), from the PostgreSQL manual, "Logical Replication
Message Formats":

    Begin     'B'  int64 final_lsn, int64 commit_time, int32 xid
    Commit    'C'  int8 flags, int64 commit_lsn, int64 end_lsn, int64 commit_time
    Relation  'R'  int32 relid, str namespace, str name, int8 identity, int16 n,
                   n x (int8 flags, str column, int32 type_oid, int32 type_mod)
    Insert    'I'  int32 relid, 'N' tuple
    Update    'U'  int32 relid, ['K' | 'O' tuple], 'N' tuple
    Delete    'D'  int32 relid, 'K' | 'O' tuple
    Truncate  'T'  int32 n, int8 options, n x int32 relid
    tuple          int16 n, n x ('n' | 'u' | 't' int32 length bytes)

Times are microseconds since 2000-01-01 UTC. Column values arrive as text; integers and
booleans become JSON numbers and booleans, everything else stays the text Postgres sent.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

PG_EPOCH = datetime(2000, 1, 1, tzinfo=UTC)
INT_OIDS = {20, 21, 23, 26}  # int8, int2, int4, oid
BOOL_OID = 16


def pg_time(microseconds: int) -> datetime:
    return PG_EPOCH + timedelta(microseconds=microseconds)


def format_lsn(lsn: int) -> str:
    return f"{lsn >> 32:X}/{lsn & 0xFFFFFFFF:X}"


def parse_lsn(text: str) -> int:
    high, low = text.split("/")
    return (int(high, 16) << 32) | int(low, 16)


def convert(oid: int, raw: bytes):
    text = raw.decode()
    if oid in INT_OIDS:
        return int(text)
    if oid == BOOL_OID:
        return text == "t"
    return text


class Reader:
    def __init__(self, data: bytes):
        self.data, self.pos = data, 0

    def take(self, n: int) -> bytes:
        chunk = self.data[self.pos : self.pos + n]
        if len(chunk) != n:
            raise ValueError("pgoutput message ends early")
        self.pos += n
        return chunk

    def unpack(self, fmt: str):
        return struct.unpack(">" + fmt, self.take(struct.calcsize(">" + fmt)))[0]

    def u8(self) -> int:
        return self.unpack("B")

    def i16(self) -> int:
        return self.unpack("h")

    def i32(self) -> int:
        return self.unpack("i")

    def i64(self) -> int:
        return self.unpack("q")

    def char(self) -> str:
        return self.take(1).decode()

    def cstring(self) -> str:
        end = self.data.index(b"\x00", self.pos)
        text = self.data[self.pos : end].decode()
        self.pos = end + 1
        return text


@dataclass
class Column:
    name: str
    is_key: bool
    type_oid: int
    type_mod: int


@dataclass
class Relation:
    relid: int
    schema: str
    name: str
    identity: str
    columns: list[Column]

    @property
    def table(self) -> str:
        return self.name if self.schema == "public" else f"{self.schema}.{self.name}"


@dataclass
class Change:
    seq: int  # position in the transaction, from 0
    tbl: str
    op: str  # I, U, D or T
    key: dict
    row: dict


@dataclass
class Transaction:
    commit_lsn: int
    end_lsn: int
    xid: int
    commit_ts: datetime
    changes: list[Change] = field(default_factory=list)


def read_tuple(r: Reader, rel: Relation) -> dict:
    """Column values by name. Unchanged TOASTed columns ('u') are left out."""
    n = r.i16()
    if n != len(rel.columns):
        raise ValueError(f"tuple has {n} columns, relation {rel.table} has {len(rel.columns)}")
    values = {}
    for col in rel.columns:
        kind = r.char()
        if kind == "n":
            values[col.name] = None
        elif kind == "u":
            continue
        elif kind in ("t", "b"):
            raw = r.take(r.i32())
            values[col.name] = convert(col.type_oid, raw) if kind == "t" else raw.hex()
        else:
            raise ValueError(f"unknown tuple column kind {kind!r}")
    return values


def key_of(rel: Relation, values: dict) -> dict:
    return {c.name: values[c.name] for c in rel.columns if c.is_key and c.name in values}


class Decoder:
    """Stateful: remembers Relation messages and the open transaction."""

    def __init__(self, on_relation=None) -> None:
        self.relations: dict[int, Relation] = {}
        self.on_relation = on_relation  # called with each Relation message, before its first change
        self._txn: Transaction | None = None

    def feed(self, payload: bytes) -> Transaction | None:
        """Take one message; return the finished Transaction when it was a Commit."""
        r = Reader(payload)
        kind = r.char()
        if kind == "B":
            final_lsn, ts, xid = r.i64(), r.i64(), r.i32()
            self._txn = Transaction(final_lsn, final_lsn, xid, pg_time(ts))
        elif kind == "C":
            r.u8()
            commit_lsn, end_lsn, _ts = r.i64(), r.i64(), r.i64()
            txn, self._txn = self._need_txn(), None
            if txn.commit_lsn != commit_lsn:
                raise ValueError("Commit LSN differs from the Begin's final LSN")
            txn.end_lsn = end_lsn
            return txn
        elif kind == "R":
            relid = r.i32()
            schema, name, identity = r.cstring(), r.cstring(), r.char()
            columns = []
            for _ in range(r.i16()):
                flags = r.u8()
                columns.append(Column(r.cstring(), bool(flags & 1), r.i32(), r.i32()))
            self.relations[relid] = Relation(relid, schema, name, identity, columns)
            if self.on_relation is not None:
                self.on_relation(self.relations[relid])
        elif kind == "I":
            rel = self.relations[r.i32()]
            r.char()  # 'N'
            row = read_tuple(r, rel)
            self._add(rel.table, "I", key_of(rel, row), row)
        elif kind == "U":
            rel = self.relations[r.i32()]
            old, marker = None, r.char()
            if marker in ("K", "O"):
                old, marker = read_tuple(r, rel), r.char()
            row = read_tuple(r, rel)
            key = key_of(rel, row)
            if old is not None and key_of(rel, old) != key:
                # The key changed: the old key is gone, the new one appears.
                self._add(rel.table, "D", key_of(rel, old), key_of(rel, old))
            self._add(rel.table, "U", key, row)
        elif kind == "D":
            rel = self.relations[r.i32()]
            r.char()  # 'K' or 'O'
            old = read_tuple(r, rel)
            self._add(rel.table, "D", key_of(rel, old), key_of(rel, old))
        elif kind == "T":
            count, _options = r.i32(), r.u8()
            for _ in range(count):
                self._add(self.relations[r.i32()].table, "T", {}, {})
        elif kind in ("Y", "O", "M"):
            pass  # type, origin and logical-message records carry no table change
        else:
            raise ValueError(f"unknown pgoutput message {kind!r}")
        return None

    def _need_txn(self) -> Transaction:
        if self._txn is None:
            raise ValueError("change outside a transaction")
        return self._txn

    def _add(self, tbl: str, op: str, key: dict, row: dict) -> None:
        txn = self._need_txn()
        txn.changes.append(Change(len(txn.changes), tbl, op, key, row))
