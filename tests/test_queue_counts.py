"""Coherent stored occupancy through real SQLite and an isolated installed wheel."""

from contextlib import closing
from dataclasses import FrozenInstanceError
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from threading import Barrier, Thread

import pytest

import plaina.durable_queue as durable_queue
from plaina.durable_queue import DurableQueue, QueueCounts, QueueError


EXPECTED = {"queued": 2, "leased": 1, "completed": 1, "failed": 1,
            "unknown": 1, "cancelled": 1}
ROOT = Path(__file__).resolve().parents[1]


def stored_rows(path):
    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN")
        return (tuple(db.execute("SELECT * FROM meta")),
                tuple(db.execute("SELECT * FROM items ORDER BY sequence")))


@pytest.fixture
def authored_store(tmp_path):
    """Independent format-2 rows: no queue mutations or serializer build the oracle."""
    path = tmp_path / "counts.sqlite3"
    limits = {"max_items": 32, "max_record_bytes": 65536, "max_payload_bytes": 1048576,
              "max_evidence_bytes": 4096, "max_attempts": 4, "max_lease_seconds": 120}
    states = ["queued", "failed", "unknown", "queued", "leased", "completed", "cancelled"]
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                   "revision INTEGER NOT NULL, next_sequence INTEGER NOT NULL, limits BLOB NOT NULL)")
        db.execute("CREATE TABLE items(id TEXT PRIMARY KEY, sequence INTEGER NOT NULL UNIQUE, "
                   "record BLOB NOT NULL, state TEXT NOT NULL CHECK(state IN "
                   "('queued','leased','completed','failed','unknown','cancelled')), attempts BLOB NOT NULL)")
        db.execute("INSERT INTO meta VALUES(1,47,7,?)", (json.dumps(limits).encode(),))
        for index, state in enumerate(states):
            identity = f"item-{index}"
            record = {"id": identity, "payload": {"document": "w" * 32000},
                      "priority": 0, "queued_at": 0}
            attempts = [] if state in ("queued", "cancelled") else [{
                "token": f"token-{index}", "claimant": "original-host", "claimed_at": 0,
                "expires_at": 1, "updated_at": 0, "state": state,
                "evidence": None if state == "leased" else {"receipt": "e" * 3000},
                "reconciliation": None}]
            db.execute("INSERT INTO items VALUES(?,?,?,?,?)", (identity, index,
                json.dumps(record).encode(), state, json.dumps(attempts).encode()))
        db.execute("PRAGMA application_id=1346457905")
        db.execute("PRAGMA user_version=2")
        db.commit()
    return path


def test_authored_states_match_literal_and_independent_sql_counts(authored_store):
    path = authored_store
    before = stored_rows(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT state FROM items ORDER BY sequence").fetchall() == [
            ("queued",), ("failed",), ("unknown",), ("queued",), ("leased",),
            ("completed",), ("cancelled",)]
        assert dict(db.execute("SELECT state,count(*) FROM items GROUP BY state")) == EXPECTED
    with DurableQueue(path) as queue:
        assert queue.counts() == QueueCounts(47, 7, EXPECTED)
    assert stored_rows(path) == before


def test_empty_counts_and_detached_mutable_mapping(tmp_path):
    zeros = {"queued": 0, "leased": 0, "completed": 0, "failed": 0,
             "unknown": 0, "cancelled": 0}
    with DurableQueue(tmp_path / "empty.sqlite3") as queue:
        first, second = queue.counts(), queue.counts()
        assert first == second == QueueCounts(0, 0, zeros)
        for field, value in [("revision", 1), ("total", 1), ("counts", {})]:
            with pytest.raises(FrozenInstanceError):
                setattr(first, field, value)
        first.counts["queued"] = 100
        first.counts.pop("leased")
        first.counts["local"] = 1
        assert second.counts == zeros
        assert queue.counts() == QueueCounts(0, 0, zeros)


def test_aggregate_never_reads_or_decodes_bodies(authored_store, monkeypatch):
    path = authored_store
    before = stored_rows(path)
    assert sum(len(row[2]) for row in before[1]) > 220000
    assert sum(len(row[4]) for row in before[1]) > 9000
    native_connect, native_decode = sqlite3.connect, durable_queue.decode_json
    decoded, body_reads, reads = [], [], []

    def authorizer(action, table, column, *_args):
        if action == sqlite3.SQLITE_READ and table == "items":
            reads.append(column)
            if column in ("record", "attempts"):
                body_reads.append(column)
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def connect(*args, **kwargs):
        db = native_connect(*args, **kwargs)
        db.set_authorizer(authorizer)
        return db

    def decode(body, **kwargs):
        decoded.append(body)
        return native_decode(body, **kwargs)

    with DurableQueue(path) as queue, monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", connect)
        patch.setattr(durable_queue, "decode_json", decode)
        assert queue.counts() == QueueCounts(47, 7, EXPECTED)
    assert decoded == body_reads == []
    assert "state" in reads
    assert stored_rows(path) == before


def test_revision_and_counts_share_snapshot_across_writer_commit(authored_store, monkeypatch):
    path = authored_store
    with DurableQueue(path) as reader, DurableQueue(path) as writer:
        # WAL allows an actual commit between the revision and aggregate reads.
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        revision_read, writer_committed = Barrier(2), Barrier(2)
        native_revision = reader._revision
        results, errors = [], []

        def paused_revision(db):
            revision = native_revision(db)
            revision_read.wait(timeout=10)
            writer_committed.wait(timeout=10)
            return revision

        def read():
            try:
                results.append(reader.counts())
            except BaseException as error:
                errors.append(error)

        with monkeypatch.context() as patch:
            patch.setattr(reader, "_revision", paused_revision)
            thread = Thread(target=read, daemon=True)
            thread.start()
            try:
                revision_read.wait(timeout=10)
                assert writer.cancel("item-0", expected_revision=47) == 48
                with closing(sqlite3.connect(path)) as db:
                    assert db.execute("SELECT revision FROM meta").fetchone() == (48,)
                    assert db.execute("SELECT state FROM items WHERE id='item-0'").fetchone() == (
                        "cancelled",)
                writer_committed.wait(timeout=10)
            finally:
                thread.join(timeout=15)
                if thread.is_alive():
                    writer_committed.abort()
                    thread.join(timeout=5)
            assert not thread.is_alive()
            assert errors == []
        assert results == [QueueCounts(47, 7, EXPECTED)]
        assert reader.counts() == QueueCounts(48, 7, dict(EXPECTED, queued=1, cancelled=2))


def test_open_count_close_reopen_preserve_rows_effect_and_expired_lease(authored_store, monkeypatch):
    path = authored_store
    effect = path.with_suffix(".effect")
    effect.write_bytes(b"host-owned effect: one publication")
    before = stored_rows(path)

    def forbidden(*args, **kwargs):
        pytest.fail("observation invoked execution, recovery or mutation")

    with monkeypatch.context() as patch:
        for name in ("snapshot", "inspect", "query", "claim", "settle", "reconcile",
                     "recovery", "renew", "cancel", "enqueue", "reprioritize"):
            patch.setattr(DurableQueue, name, forbidden)
        for _ in range(2):
            with DurableQueue(path) as queue:
                assert queue.counts() == QueueCounts(47, 7, EXPECTED)
            assert stored_rows(path) == before
            assert effect.read_bytes() == b"host-owned effect: one publication"

    # Explicit host time is beyond expiry; observation still reports stored leased.
    with DurableQueue(path) as queue:
        recovery = {entry["item"]["id"]: entry for entry in queue.recovery(now=100).items}
        assert recovery["item-4"]["reason"] == "lease_expired"
        assert queue.counts().counts["leased"] == 1
        assert stored_rows(path) == before
        assert queue.reconcile("item-4", expected_revision=47, resolution="completed", now=100,
            evidence={"readback": "published", "worker": "stopped"}) == 48
        assert queue.counts() == QueueCounts(48, 7, dict(EXPECTED, leased=0, completed=2))


def assert_error(code, operation):
    with pytest.raises(QueueError) as caught:
        operation()
    assert caught.value.code == code
    assert caught.value.args == (code,)
    return caught.value


def test_native_refusal_busy_and_closed_reads_stay_visible_then_explicit_reopen(
        authored_store, monkeypatch):
    path = authored_store
    before = stored_rows(path)
    native_connect = sqlite3.connect
    denied = []

    def authorizer(action, table, column, *_args):
        if action == sqlite3.SQLITE_READ and table == "items" and column == "state":
            denied.append(column)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def connect(*args, **kwargs):
        db = native_connect(*args, **kwargs)
        db.set_authorizer(authorizer)
        return db

    with DurableQueue(path) as queue:
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", connect)
            error = assert_error("storage_error", queue.counts)
            assert isinstance(error.__cause__, sqlite3.DatabaseError)
        assert denied
        assert stored_rows(path) == before
    with DurableQueue(path) as reopened:
        assert reopened.counts() == QueueCounts(47, 7, EXPECTED)
        with closing(native_connect(path, isolation_level=None)) as blocker:
            blocker.execute("BEGIN EXCLUSIVE")
            try:
                with monkeypatch.context() as patch:
                    def impatient_connect(*args, **kwargs):
                        return native_connect(*args, **dict(kwargs, timeout=0))
                    patch.setattr(sqlite3, "connect", impatient_connect)
                    error = assert_error("busy", reopened.counts)
                    assert isinstance(error.__cause__, sqlite3.OperationalError)
            finally:
                blocker.rollback()
    assert_error("closed", reopened.counts)
    with DurableQueue(path) as reopened_again:
        assert reopened_again.counts() == QueueCounts(47, 7, EXPECTED)
    assert stored_rows(path) == before


def test_isolated_installed_wheel_public_counts_and_reopen(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    shutil.copytree(ROOT / "src", source / "src",
                    ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"))
    for name in ("pyproject.toml", "README.md"):
        shutil.copyfile(ROOT / name, source / name)

    def run(arguments, cwd):
        result = subprocess.run([sys.executable, "-B", *arguments], cwd=cwd,
            capture_output=True, text=True, encoding="utf-8", timeout=120,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    run(["-I", "-c", "from setuptools.build_meta import build_wheel; build_wheel('wheels')"], source)
    wheel, = (source / "wheels").glob("*.whl")
    target = tmp_path / "installed"
    run(["-I", "-m", "pip", "install", "--no-index", "--no-deps", "--no-compile",
         "--target", str(target), str(wheel)], tmp_path)
    observed = json.loads(run(["-I", "-c", '''
import json
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
import plaina.durable_queue as module
from plaina.durable_queue import DurableQueue, QueueCounts, Record
assert Path(module.__file__).resolve().is_relative_to(Path(sys.argv[1]))
zeros = dict(queued=0, leased=0, completed=0, failed=0, unknown=0, cancelled=0)
with DurableQueue('public.sqlite3') as queue:
    assert queue.counts() == QueueCounts(0, 0, zeros)
    assert queue.enqueue([Record('a', {'text': 'retained'}), Record('b', None)],
                         expected_revision=0) == 1
    assert queue.cancel('b', expected_revision=1) == 2
    claims = queue.claim(expected_revision=2, claimant='host', now=0, lease_seconds=1)
    assert queue.counts() == QueueCounts(3, 2, dict(zeros, leased=1, cancelled=1))
with DurableQueue('public.sqlite3') as reopened:
    observed = reopened.counts()
    assert observed == QueueCounts(3, 2, dict(zeros, leased=1, cancelled=1))
print(json.dumps({'module': str(Path(module.__file__).resolve()),
                  'revision': observed.revision, 'total': observed.total,
                  'counts': observed.counts}))
''', str(target)], tmp_path))
    assert Path(observed["module"]).read_bytes() == (ROOT / "src/plaina/durable_queue.py").read_bytes()
    assert observed["revision"] == 3 and observed["total"] == 2
    assert observed["counts"] == {"queued": 0, "leased": 1, "completed": 0,
                                  "failed": 0, "unknown": 0, "cancelled": 1}
