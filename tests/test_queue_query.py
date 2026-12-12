"""Bounded state browsing against real stores and independent committed-row oracles."""

from contextlib import closing
from dataclasses import FrozenInstanceError
from fractions import Fraction
import json
import sqlite3
from threading import Event, Thread

import plaina.durable_queue as durable_queue
import pytest

from plaina.durable_queue import DurableQueue, QueueError, QueuePage, Record


def stored_rows(path):
    """Preserve every meta/item column, including original envelope bytes."""
    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN")
        return (tuple(db.execute("SELECT * FROM meta ORDER BY singleton")),
                tuple(db.execute("SELECT * FROM items ORDER BY sequence")))


def sql_item(path, identity):
    """Decode committed JSON independently, converting only numeric schema fields."""
    def number(value):
        return (Fraction(value["numerator"], value["denominator"])
                if type(value) is dict else value)

    with closing(sqlite3.connect(path)) as db:
        row = db.execute("SELECT id,sequence,record,state,attempts FROM items WHERE id=?",
                         (identity,)).fetchone()
    assert row is not None and row[0] == identity
    item = json.loads(row[2])
    assert item["id"] == identity
    item["priority"], item["queued_at"] = number(item["priority"]), number(item["queued_at"])
    attempts = json.loads(row[4])
    for attempt in attempts:
        for key in ("claimed_at", "expires_at", "updated_at"):
            attempt[key] = number(attempt[key])
        if attempt["reconciliation"] is not None:
            attempt["reconciliation"]["at"] = number(attempt["reconciliation"]["at"])
    return dict(item, sequence=row[1], state=row[3], attempts=attempts)


def preimage(path):
    return stored_rows(path), path.with_suffix(".effect").read_bytes()


def reject(code, operation):
    with pytest.raises(QueueError) as caught:
        operation()
    assert caught.value.code == code
    assert caught.value.args == (code,)
    return caught.value


@pytest.fixture(scope="module")
def interleaved_seed(tmp_path_factory):
    """Commit the public state transitions once; tests receive private backups."""
    path = tmp_path_factory.mktemp("interleaved-seed") / "queue.sqlite3"
    with DurableQueue(path) as queue:
        queue.enqueue([
            Record(identity, {"parts": [index, {"text": "caf\u00e9"}]},
                   priority=Fraction(priority, 3), queued_at=Fraction(1, 3))
            for index, (identity, priority) in enumerate([
                ("a", -1), ("b", 8), ("c", 7), ("d", -4),
                ("e", 6), ("f", 5), ("g", -7), ("h", 4)])
        ], expected_revision=0)
        queue.cancel("g", expected_revision=1)
        claims = queue.claim(expected_revision=2, claimant="original-host",
                             now=Fraction(2, 3), lease_seconds=Fraction(7, 3), batch_size=5)
        assert [item["id"] for item in claims.items] == ["b", "c", "e", "f", "h"]
        tokens = {item["id"]: item["attempts"][-1]["token"] for item in claims.items}
        revision = claims.revision
        for identity, outcome in [("b", "failed"), ("c", "unknown"),
                                  ("e", "completed"), ("h", "unknown")]:
            revision = queue.settle(identity, expected_revision=revision, token=tokens[identity],
                now=Fraction(4, 3), outcome=outcome,
                evidence={"observation": [identity, {"receipt": "retained"}]})
        assert queue.reconcile("h", expected_revision=revision, resolution="retry",
            now=Fraction(5, 3), evidence={"readback": ["absent"], "worker": "stopped"}) == 8
    return path


@pytest.fixture
def interleaved(tmp_path, interleaved_seed):
    # Preserve real persistence and per-test isolation without repeating eight
    # durable mutations for every read-only selector case. The seed is closed
    # before backup, and no test receives its path as the queue under test.
    path = tmp_path / "queue.sqlite3"
    with closing(sqlite3.connect(interleaved_seed)) as source:
        with closing(sqlite3.connect(path)) as target:
            source.backup(target)
    assert stored_rows(path) == stored_rows(interleaved_seed)
    path.with_suffix(".effect").write_bytes(b"independent external effect sentinel")
    return path


PAGE_CASES = [
    ({}, ["a", "b", "c", "d", "e", "f", "g", "h"], 8),
    ({"limit": 8}, ["a", "b", "c", "d", "e", "f", "g", "h"], 8),
    ({"state": None, "limit": 100}, ["a", "b", "c", "d", "e", "f", "g", "h"], 8),
    ({"offset": 2, "limit": 3}, ["c", "d", "e"], 8),
    ({"offset": 6, "limit": 3}, ["g", "h"], 8),
    ({"offset": 8}, [], 8),
    ({"offset": 9}, [], 8),
    ({"offset": 2**63}, [], 8),
    ({"offset": 10**200}, [], 8),
    ({"state": "queued"}, ["a", "d", "h"], 3),
    ({"state": "queued", "limit": 1}, ["a"], 3),
    ({"state": "queued", "offset": 1, "limit": 1}, ["d"], 3),
    ({"state": "queued", "offset": 2, "limit": 1}, ["h"], 3),
    ({"state": "queued", "offset": 3, "limit": 1}, [], 3),
    ({"state": "queued", "offset": 10**200}, [], 3),
    ({"state": "failed"}, ["b"], 1),
    ({"state": "unknown"}, ["c"], 1),
    ({"state": "completed"}, ["e"], 1),
    ({"state": "leased"}, ["f"], 1),
    ({"state": "cancelled"}, ["g"], 1),
]


def test_pages_match_literal_membership_and_complete_committed_records(interleaved):
    path = interleaved
    before = preimage(path)
    assert before[0][0][0][1] == 8  # Independently committed revision.
    with DurableQueue(path) as queue:
        for selection, identities, total in PAGE_CASES:
            expected = tuple(sql_item(path, identity) for identity in identities)
            page = queue.query(**selection)
            assert page == QueuePage(8, expected, total, selection.get("offset", 0),
                                     selection.get("limit", 50)), selection
            assert type(page.items) is tuple
            assert [item["id"] for item in page.items] == identities, selection
            # Snapshot checks compatibility only; the oracle uses literal IDs
            # and independently decoded committed SQL records.
            snapshot = queue.snapshot()
            for item in page.items:
                assert item == snapshot.items[item["sequence"]], selection
            assert preimage(path) == before, selection
    assert preimage(path) == before


def test_empty_store_or_absent_state_is_a_real_empty_page(tmp_path):
    path = tmp_path / "empty.sqlite3"
    path.with_suffix(".effect").write_bytes(b"unchanged")
    states = [None, "queued", "leased", "completed", "failed", "unknown", "cancelled"]
    with DurableQueue(path) as queue:
        before = preimage(path)
        for state in states:
            assert queue.query(state=state) == QueuePage(0, (), 0, 0, 50), state
            assert queue.query(state=state, offset=10**200, limit=100) == QueuePage(
                0, (), 0, 10**200, 100), state
            assert preimage(path) == before, state
        queue.enqueue([Record("only-queued", {})], expected_revision=0)
        before = preimage(path)
        for state in states:
            expected = (sql_item(path, "only-queued"),) if state in (None, "queued") else ()
            assert queue.query(state=state) == QueuePage(1, expected, len(expected), 0, 50), state
            assert preimage(path) == before, state


def test_page_is_frozen_but_nested_payload_attempts_and_reconciliation_are_detached(interleaved):
    path = interleaved
    before = preimage(path)
    expected = tuple(sql_item(path, identity) for identity in ["a", "d", "h"])
    with DurableQueue(path) as queue:
        first, other = queue.query(state="queued"), queue.query(state="queued")
        for field, value in [("revision", 9), ("items", ()), ("total", 0),
                             ("offset", 3), ("limit", 1)]:
            with pytest.raises(FrozenInstanceError):
                setattr(first, field, value)
        assert first.items[0]["priority"] == Fraction(-1, 3)
        assert type(first.items[0]["priority"]) is Fraction
        assert first.items[0]["queued_at"] == Fraction(1, 3)
        attempt = first.items[2]["attempts"][0]
        assert attempt["claimed_at"] == Fraction(2, 3)
        assert attempt["expires_at"] == 3
        assert attempt["updated_at"] == Fraction(4, 3)
        assert attempt["state"] == "unknown"
        assert attempt["reconciliation"]["at"] == Fraction(5, 3)
        first.items[0]["payload"]["parts"][1]["text"] = "local edit"
        attempt["evidence"]["observation"][1]["receipt"] = "local edit"
        attempt["reconciliation"]["evidence"]["readback"].append("local edit")
        first.items[2]["attempts"].append({"local": True})
        assert other == QueuePage(8, expected, 3, 0, 50)
        assert queue.query(state="queued") == other
        assert queue.inspect("h").item == expected[2]
    assert preimage(path) == before


class StringSubclass(str):
    pass


class IntegerSubclass(int):
    pass


INVALID_SELECTIONS = [
    {"state": value} for value in [False, True, 0, 1, "", "pending", "Queued",
        "queued,failed", "queued' OR 1=1 --", ["queued"], {"queued"}, {"state": "queued"},
        StringSubclass("queued"), b"queued", object()]
] + [
    {"offset": value} for value in [-1, True, False, 0.0, Fraction(0), None, "0", [],
                                     IntegerSubclass(0), -10**200]
] + [
    {"limit": value} for value in [0, -1, 101, True, False, 1.0, Fraction(1), None, "1", [],
                                    IntegerSubclass(1), 10**200]
]


def test_invalid_selection_is_payload_free_and_precedes_transaction(interleaved, monkeypatch):
    path = interleaved
    before = preimage(path)
    with DurableQueue(path) as queue:
        for selection in INVALID_SELECTIONS:
            with monkeypatch.context() as patch:
                def forbidden_transaction(*args, **kwargs):
                    pytest.fail("invalid selection touched transaction access")
                patch.setattr(queue, "_transaction", forbidden_transaction)
                reject("invalid_selection", lambda: queue.query(**selection))
            assert preimage(path) == before, selection
            assert queue.query(state="unknown").items == (sql_item(path, "c"),), selection
            assert preimage(path) == before, selection
    assert preimage(path) == before


def test_only_selected_page_envelopes_are_decoded_with_real_bounded_sql(interleaved, monkeypatch):
    path = interleaved
    with DurableQueue(path) as queue:
        revision = queue.enqueue([
            Record(f"unrelated-{index:02}", {"document": "w" * 16000}, priority=100)
            for index in range(24)
        ], expected_revision=8)
        claims = queue.claim(expected_revision=revision, claimant="bulk-host", now=2,
                             lease_seconds=10, batch_size=24)
        assert [item["id"] for item in claims.items] == [f"unrelated-{i:02}" for i in range(24)]
        revision = claims.revision
        for item in claims.items:
            revision = queue.settle(item["id"], expected_revision=revision,
                token=item["attempts"][-1]["token"], outcome="failed", now=Fraction(7, 3),
                evidence={"transport": ["refused", {"body": "e" * 3000}]})
        assert revision == 34
        before = preimage(path)
        expected = tuple(sql_item(path, identity) for identity in ["unrelated-00", "unrelated-01"])
        rows = {row[0]: row for row in before[0][1]}
        decoded, statements = [], []
        native_connect, native_decode = sqlite3.connect, durable_queue.decode_json

        class ObservedConnection(sqlite3.Connection):
            def execute(self, statement, parameters=()):
                statements.append((statement, parameters))
                return super().execute(statement, parameters)

        def connect(*args, **kwargs):
            return native_connect(*args, factory=ObservedConnection, **kwargs)

        def decode(body, **kwargs):
            decoded.append(body)
            return native_decode(body, **kwargs)

        def forbidden_operation(*args, **kwargs):
            pytest.fail("browsing invoked another queue operation")

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", connect)
            patch.setattr(durable_queue, "decode_json", decode)
            for name in ("snapshot", "inspect", "recovery", "claim", "settle", "reconcile"):
                patch.setattr(queue, name, forbidden_operation)
            assert queue.query(state="failed", offset=1, limit=2) == QueuePage(
                34, expected, 25, 1, 2)
            assert decoded == [rows["unrelated-00"][2], rows["unrelated-00"][4],
                               rows["unrelated-01"][2], rows["unrelated-01"][4]]
            decoded.clear()
            assert queue.query(state="failed", offset=10**200).items == ()
            assert decoded == []
        item_reads = [(sql, parameters) for sql, parameters in statements
                      if "FROM items" in sql and "count(" not in sql.lower()]
        assert len(item_reads) == 1
        sql, parameters = item_reads[0]
        assert "WHERE state=?" in sql and "ORDER BY sequence" in sql
        assert "LIMIT ? OFFSET ?" in sql and parameters == ("failed", 2, 1)
        assert preimage(path) == before


def test_revision_total_and_rows_share_snapshot_across_real_writer_commit(interleaved, monkeypatch):
    path = interleaved
    with DurableQueue(path) as reader, DurableQueue(path) as writer:
        # WAL permits a second handle to commit while this reader remains open.
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        expected = tuple(sql_item(path, identity) for identity in ["a", "d"])
        revision_read, committed = Event(), Event()
        native_revision = reader._revision

        def paused_revision(db):
            revision = native_revision(db)
            revision_read.set()
            assert committed.wait(10), "writer failed to commit within the bound"
            return revision

        # The worker is daemonized so a broken boundary cannot hang test cleanup.
        results, errors = [], []

        def read():
            try:
                results.append(reader.query(state="queued", limit=2))
            except BaseException as error:
                errors.append(error)

        with monkeypatch.context() as patch:
            patch.setattr(reader, "_revision", paused_revision)
            thread = Thread(target=read, daemon=True)
            thread.start()
            try:
                assert revision_read.wait(10), "reader failed to establish a snapshot"
                assert writer.cancel("a", expected_revision=8) == 9
                assert sql_item(path, "a")["state"] == "cancelled"
            finally:
                committed.set()
                thread.join(timeout=15)
            assert not thread.is_alive(), "query did not clean up within the bound"
            assert errors == []
        assert results == [QueuePage(8, expected, 3, 0, 2)]
        # A later offset is a live observation, not the old page's continuation.
        assert reader.query(state="queued", offset=2, limit=2) == QueuePage(9, (), 2, 2, 2)
        assert reader.query(state="queued", limit=2) == QueuePage(
            9, tuple(sql_item(path, identity) for identity in ["d", "h"]), 2, 0, 2)


def test_native_read_fault_busy_and_closed_owner_fail_without_mutation(interleaved, monkeypatch):
    path = interleaved
    with DurableQueue(path) as queue:
        before = preimage(path)
        expected = QueuePage(8, (sql_item(path, "c"),), 1, 0, 50)
        native_connect = sqlite3.connect
        denied = []

        def authorizer(action, table, column, *_args):
            if action == sqlite3.SQLITE_READ and table == "items" and column == "record":
                denied.append((table, column))
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def connect(*args, **kwargs):
            db = native_connect(*args, **kwargs)
            db.set_authorizer(authorizer)
            return db

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", connect)
            error = reject("storage_error", lambda: queue.query(state="unknown"))
            assert isinstance(error.__cause__, sqlite3.DatabaseError)
        assert denied == [("items", "record")]
        assert preimage(path) == before
        assert queue.query(state="unknown") == expected
        with closing(native_connect(path, isolation_level=None)) as blocker:
            blocker.execute("BEGIN EXCLUSIVE")
            try:
                with monkeypatch.context() as patch:
                    def impatient_connect(*args, **kwargs):
                        return native_connect(*args, **dict(kwargs, timeout=0))
                    patch.setattr(sqlite3, "connect", impatient_connect)
                    error = reject("busy", lambda: queue.query(state="unknown"))
                    assert isinstance(error.__cause__, sqlite3.OperationalError)
            finally:
                blocker.rollback()
        assert preimage(path) == before
        assert queue.query(state="unknown") == expected
        assert queue.query(state="unknown", offset=1).items == ()
        assert preimage(path) == before
    reject("closed", lambda: queue.query(state="unknown"))
    assert preimage(path) == before
    with DurableQueue(path) as reopened:
        assert reopened.query(state="unknown") == expected
    assert preimage(path) == before


def test_discover_inspect_reopen_and_explicitly_reconcile_unknown_effect(tmp_path):
    path = tmp_path / "recovery.sqlite3"
    effect = path.with_suffix(".effect")
    # This test host performs and reads back a real scratch effect. The queue
    # only stores the host's later evidence; browsing never invokes a callback.
    effect.write_bytes(b"host-owned publication receipt 17")
    with DurableQueue(path) as queue:
        queue.enqueue([Record("publication-17", {"target": str(effect), "parts": [17]})],
                      expected_revision=0)
        claimed = queue.claim(expected_revision=1, claimant="test-host", now=Fraction(1, 3),
                              lease_seconds=1)
        queue.settle("publication-17", expected_revision=claimed.revision,
            token=claimed.items[0]["attempts"][-1]["token"], outcome="unknown",
            now=Fraction(2, 3), evidence={"transport": ["acknowledgement lost"]})
        before = preimage(path)
        original = sql_item(path, "publication-17")
        discovered = queue.query(state="unknown", limit=1)
        assert discovered == QueuePage(3, (original,), 1, 0, 1)
        identity = discovered.items[0]["id"]
        inspected = queue.inspect(identity)
        assert inspected.revision == 3 and inspected.item == original
        assert inspected.item["attempts"][0]["evidence"] == {
            "transport": ["acknowledgement lost"]}
        assert preimage(path) == before
    with DurableQueue(path) as reopened:
        assert reopened.query(state="unknown", limit=1) == discovered
        assert reopened.inspect(identity) == inspected
        assert preimage(path) == before
        assert effect.read_bytes() == b"host-owned publication receipt 17"
        host_evidence = {"readback": effect.read_bytes().decode("ascii"), "host": "stopped"}
        assert reopened.reconcile(identity, expected_revision=discovered.revision,
            resolution="completed", now=1, evidence=host_evidence) == 4
        assert discovered == QueuePage(3, (original,), 1, 0, 1)
        assert inspected.item == original
        assert reopened.query(state="unknown") == QueuePage(4, (), 0, 0, 50)
        fresh = reopened.query(state="completed")
        assert fresh == QueuePage(4, (sql_item(path, identity),), 1, 0, 50)
        assert fresh.items[0]["attempts"][0]["state"] == "unknown"
        assert fresh.items[0]["attempts"][0]["evidence"] == original["attempts"][0]["evidence"]
        assert fresh.items[0]["attempts"][0]["reconciliation"] == {
            "resolution": "completed", "at": 1, "evidence": host_evidence}
        after = preimage(path)
        reject("stale_revision", lambda: reopened.enqueue([Record("later", {})],
            expected_revision=discovered.revision))
        assert preimage(path) == after
        fresh.items[0]["payload"]["parts"].append("local edit")
        fresh.items[0]["attempts"][0]["reconciliation"]["evidence"]["host"] = "local edit"
        assert reopened.query(state="completed").items == (sql_item(path, identity),)
        assert effect.read_bytes() == before[1]


def test_expired_stored_lease_stays_leased_and_cannot_be_retried_by_browsing(tmp_path):
    path = tmp_path / "expired.sqlite3"
    path.with_suffix(".effect").write_bytes(b"no new effect")
    with DurableQueue(path) as queue:
        queue.enqueue([Record("expired", {})], expected_revision=0)
        claimed = queue.claim(expected_revision=1, claimant="prior-host", now=0, lease_seconds=1)
    with DurableQueue(path) as reopened:
        before = preimage(path)
        assert reopened.query(state="leased") == QueuePage(2, (sql_item(path, "expired"),), 1, 0, 50)
        assert reopened.query(state="unknown") == QueuePage(2, (), 0, 0, 50)
        assert reopened.claim(expected_revision=2, claimant="new-host", now=100,
                              lease_seconds=1).items == ()
        assert reopened.query(state="leased").items == claimed.items
        assert preimage(path) == before
