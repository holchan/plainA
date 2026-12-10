"""Real queue transactions, concurrent handles and process-death recovery."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import FrozenInstanceError
from fractions import Fraction
from itertools import count
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Barrier, Event

import plaina
import plaina.durable_queue as durable_queue
import pytest

from plaina.durable_queue import DurableQueue, ItemSnapshot, Limits, QueueError, Record
from plaina.queue_policy import Policy


def lease(queue, revision, *, now=30, batch_size=1, claimant="worker", lease_seconds=10, **kwargs):
    return queue.claim(expected_revision=revision, claimant=claimant, now=now,
                       lease_seconds=lease_seconds, batch_size=batch_size, **kwargs)


def token(item):
    return item["attempts"][-1]["token"]


def reject(code, operation):
    with pytest.raises(QueueError) as caught:
        operation()
    assert caught.value.code == code


def child_env():
    return {**os.environ, "PYTHONPATH": str(Path(plaina.__file__).resolve().parent.parent)}


def child_options():
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def stored_rows(path):
    """Read canonical bytes and counters independently of queue projections."""
    with closing(sqlite3.connect(path)) as db:
        return (tuple(db.execute("SELECT * FROM meta ORDER BY singleton")),
                tuple(db.execute("SELECT * FROM items ORDER BY sequence")))


def stored_image(path):
    """Include schema and format identity as well as every retained row."""
    with closing(sqlite3.connect(path)) as db:
        schema = tuple(db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY name"))
        version = db.execute("PRAGMA user_version").fetchone()[0]
        application = db.execute("PRAGMA application_id").fetchone()[0]
    return version, application, schema, stored_rows(path)


def test_cancel_non_head_preserves_exact_rows_order_and_detached_snapshot(tmp_path):
    path, effect = tmp_path / "q", tmp_path / "effect.txt"
    effect.write_bytes(b"original external observation")
    assert effect.read_bytes() == b"original external observation"
    with DurableQueue(path) as queue:
        assert stored_image(path)[0] == 2
        queue.enqueue([
            Record("head", {}, priority=2),
            Record("withdraw", "\u00e9", priority=Fraction(1, 2), queued_at=Fraction(1, 3)),
            Record("tail", {}, priority=-1),
        ], expected_revision=0)
        before = queue.snapshot()
        meta, rows = stored_rows(path)
        encoded = (b'{"id":"withdraw","payload":"\xc3\xa9","priority":'
                   b'{"numerator":1,"denominator":2},"queued_at":'
                   b'{"numerator":1,"denominator":3}}')
        assert rows[1] == ("withdraw", 1, encoded, "queued", b"[]")
        assert queue.cancel("withdraw", expected_revision=1) == 2
        assert stored_rows(path) == (
            ((1, 2, 3, meta[0][3]),),
            (rows[0], ("withdraw", 1, encoded, "cancelled", b"[]"), rows[2]))
        expected = tuple(dict(item, state="cancelled") if item["id"] == "withdraw" else item
                         for item in before.items)
        assert queue.snapshot().items == expected
        assert before.revision == 1
        assert before.items[1]["state"] == "queued" and before.items[1]["attempts"] == []
        assert effect.read_bytes() == b"original external observation"
    with DurableQueue(path) as queue:
        assert queue.snapshot().items == expected
        image = stored_image(path)
        for _ in range(2):
            assert queue.cancel("withdraw", expected_revision=2) == 2
            assert stored_image(path) == image
        reject("stale_revision", lambda: queue.cancel("withdraw", expected_revision=1))
        reject("duplicate_identity", lambda: queue.enqueue(
            [Record("withdraw", {})], expected_revision=2))
        reject("item_not_editable", lambda: queue.reprioritize(
            "withdraw", priority=1, expected_revision=2))
        reject("reconciliation_required", lambda: queue.reconcile(
            "withdraw", expected_revision=2, resolution="retry", now=1,
            evidence={"effect": "absent"}))
        assert stored_image(path) == image
        assert queue.enqueue([Record("new", {}, priority=-2)], expected_revision=2) == 3
        assert queue.snapshot().items[-1]["sequence"] == 3
        claimed = lease(queue, 3, now=1, batch_size=4)
        assert [item["id"] for item in claimed.items] == ["head", "tail", "new"]
        assert lease(queue, claimed.revision, now=1).items == ()
        assert queue.snapshot().items[1] == expected[1]
        assert before.items[1]["state"] == "queued" and before.items[1]["attempts"] == []
    assert effect.read_bytes() == b"original external observation"


@pytest.mark.parametrize("budget", ["items", "bytes"])
def test_cancel_retains_admission_capacity(tmp_path, budget):
    path = tmp_path / "q"
    encoded = b'{"id":"a","payload":"\xc3\xa9","priority":0,"queued_at":0}'
    limits = Limits(max_items=3 if budget == "items" else 4,
                    max_payload_bytes=3 * len(encoded) if budget == "bytes" else 4096)
    with DurableQueue(path, limits=limits) as queue:
        queue.enqueue([Record(name, "\u00e9") for name in ("a", "b", "c")], expected_revision=0)
        assert queue.cancel("b", expected_revision=1) == 2
    with DurableQueue(path) as queue:
        assert queue.limits == limits
        image = stored_image(path)
        assert sum(len(row[2]) for row in image[3][1]) == 3 * len(encoded)
        reject("item_budget" if budget == "items" else "payload_budget",
               lambda: queue.enqueue([Record("d", "\u00e9")], expected_revision=2))
        assert stored_image(path) == image


@pytest.mark.parametrize("first", ["cancel", "claim", "race"])
def test_cancel_and_claim_have_one_revision_winner(tmp_path, first):
    path = tmp_path / "q"
    with DurableQueue(path) as queue, DurableQueue(path) as other:
        revision = queue.enqueue([Record("target", {}, priority=2), Record("other", {})],
                                 expected_revision=0)
        barrier = Barrier(2)

        def act(action):
            if first == "race":
                barrier.wait(timeout=10)
            try:
                return (queue.cancel("target", expected_revision=revision) if action == "cancel"
                        else lease(other, revision, now=0))
            except QueueError as error:
                return error.code

        if first == "race":
            with ThreadPoolExecutor(max_workers=2) as pool:
                cancelled, claimed = list(pool.map(act, ("cancel", "claim")))
        elif first == "cancel":
            cancelled, claimed = act("cancel"), act("claim")
        else:
            claimed, cancelled = act("claim"), act("cancel")
        assert (cancelled, claimed).count("stale_revision") == 1
        # Inspect the committed result before correcting any stale request.
        snapshot = queue.snapshot()
        assert snapshot.revision == 2
        image = stored_image(path)
        if cancelled == "stale_revision":
            assert claimed.revision == 2
            assert [item["id"] for item in claimed.items] == ["target"]
            assert snapshot.items[0] == claimed.items[0]
            assert snapshot.items[0]["state"] == "leased"
            reject("item_not_editable", lambda: queue.cancel("target", expected_revision=2))
            assert stored_image(path) == image  # Includes the exact lease token and attempt BLOB.
        else:
            assert cancelled == 2 and claimed == "stale_revision"
            assert snapshot.items[0]["state"] == "cancelled"
            assert snapshot.items[0]["attempts"] == []
        assert [item["id"] for item in lease(other, 2, now=0, batch_size=2).items] == ["other"]


@pytest.mark.parametrize("outcome", ["leased", "completed", "failed", "unknown", "expired"])
def test_cancel_refuses_all_attempted_states_and_explicit_retry(tmp_path, outcome):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        queue.enqueue([Record("work", {})], expected_revision=0)
        claimed = lease(queue, 1, now=0)
        revision = claimed.revision
        if outcome not in {"leased", "expired"}:
            revision = queue.settle("work", expected_revision=revision, token=token(claimed.items[0]),
                outcome=outcome, evidence={"observed": outcome}, now=1)
        before = queue.snapshot()
    with DurableQueue(path) as queue:
        assert queue.snapshot() == before
        image = stored_image(path)
        reject("item_not_editable", lambda: queue.cancel("work", expected_revision=revision))
        assert stored_image(path) == image
        if outcome in {"leased", "completed"}:
            return
        revision = queue.reconcile("work", expected_revision=revision, resolution="retry",
            evidence={"effect": "absent", "worker": "quiescent"}, now=10)
        retried = queue.snapshot()
        assert retried.items[0]["state"] == "queued"
        assert retried.items[0]["attempts"] == [dict(before.items[0]["attempts"][0],
            reconciliation={"resolution": "retry", "at": 10,
                            "evidence": {"effect": "absent", "worker": "quiescent"}})]
    with DurableQueue(path) as queue:
        assert queue.snapshot() == retried
        image = stored_image(path)
        reject("item_not_editable", lambda: queue.cancel("work", expected_revision=revision))
        assert stored_image(path) == image


@pytest.mark.parametrize("identity, code", [
    ("absent", "missing_item"), ("", "invalid_identity"), (True, "invalid_identity"),
    (None, "invalid_identity"), (1, "invalid_identity"), ("bad\n", "invalid_identity"),
    ("\ud800", "invalid_identity"), ("\u00e9" * 129, "invalid_identity"),
    ("x" * 257, "invalid_identity"), ("bad\x7f", "invalid_identity"),
])
def test_cancel_validates_identity_without_any_change(tmp_path, identity, code):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        queue.enqueue([Record("a", {})], expected_revision=0)
        image = stored_image(path)
        reject(code, lambda: queue.cancel(identity, expected_revision=1))
        assert stored_image(path) == image


def test_reprioritize_preserves_records_snapshots_sequence_and_exact_claim_order(tmp_path):
    path = tmp_path / "q"
    workspace = tmp_path / "workspace.json"
    workspace.write_bytes(b'{"draft":"unsent"}')
    with DurableQueue(path) as queue:
        queue.enqueue([
            Record("old", {"workspace": str(workspace), "output": "export.txt"},
                   queued_at=Fraction(1, 3)),
            Record("first", {}, priority=Fraction(1, 2), queued_at=Fraction(46, 3)),
            Record("later", "\u00e9", priority=-2, queued_at=Fraction(46, 3)),
            Record("last", {}, priority=-1, queued_at=Fraction(46, 3)),
        ], expected_revision=0)
        before = queue.snapshot()
        rows_before = stored_rows(path)
        assert queue.reprioritize("later", priority=Fraction(2, 4), expected_revision=1) == 2
        assert before.items[2]["priority"] == -2
        assert before.revision == 1 and all(item["attempts"] == [] for item in before.items)
        assert workspace.read_bytes() == b'{"draft":"unsent"}'
        assert {entry.name for entry in tmp_path.iterdir()} == {"q", "workspace.json"}
        expected_items = tuple(dict(item, priority=Fraction(1, 2)) if item["id"] == "later"
                               else item for item in before.items)
        assert queue.snapshot().items == expected_items
    with DurableQueue(path) as queue:
        assert queue.snapshot().revision == 2
        assert queue.snapshot().items == expected_items
        meta, rows = stored_rows(path)
        old_meta, old_rows = rows_before
        assert meta == ((1, 2, 4, old_meta[0][3]),)
        # Independently authored compact UTF-8 rational/Unicode record oracle.
        encoded = (b'{"id":"later","payload":"\xc3\xa9","priority":'
                   b'{"numerator":1,"denominator":2},"queued_at":'
                   b'{"numerator":46,"denominator":3}}')
        assert rows == old_rows[:2] + (("later", 2, encoded, "queued", b"[]"),) + old_rows[3:]
        # Current-revision equal edits publish nothing, even after reopening.
        for _ in range(3):
            assert queue.reprioritize("later", priority=Fraction(1, 2), expected_revision=2) == 2
            assert stored_rows(path) == (meta, rows)
        revision = queue.enqueue([Record("new", {}, priority=-10)], expected_revision=2)
        assert queue.snapshot().items[-1]["sequence"] == 4
        # At 46/3, old has aged exactly 1/2 point. All three leaders tie;
        # insertion sequence breaks both the age tie and the first/later tie.
        claimed = lease(queue, revision, now=Fraction(46, 3), batch_size=5)
        assert [item["id"] for item in claimed.items] == ["old", "first", "later", "last", "new"]
        assert claimed.items[2]["priority"] == Fraction(1, 2)
        assert before.items[2]["priority"] == -2 and before.items[2]["attempts"] == []


def test_claim_and_reprioritize_race_publish_exactly_one_revision(tmp_path):
    path = tmp_path / "q"
    with DurableQueue(path) as queue, DurableQueue(path) as other:
        revision = queue.enqueue([Record("target", {}, priority=2), Record("other", {})],
                                 expected_revision=0)
        barrier = Barrier(2)

        def contend(action):
            barrier.wait(timeout=10)
            try:
                if action == "edit":
                    return queue.reprioritize("target", priority=Fraction(7, 3),
                                              expected_revision=revision)
                return lease(other, revision, now=0)
            except QueueError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            edited, claimed = list(pool.map(contend, ("edit", "claim")))
        assert (edited, claimed).count("stale_revision") == 1
        assert queue.snapshot().revision == 2
        if edited == "stale_revision":
            assert claimed.revision == 2
            assert claimed.items[0]["priority"] == 2
            rows = stored_rows(path)
            reject("item_not_editable", lambda: queue.reprioritize(
                "target", priority=Fraction(7, 3), expected_revision=2))
            assert stored_rows(path) == rows
            assert claimed.items[0]["priority"] == 2
        else:
            assert edited == 2 and claimed == "stale_revision"
            claimed = lease(other, 2, now=0)
            assert claimed.items[0]["priority"] == Fraction(7, 3)
        assert [item["id"] for item in claimed.items] == ["target"]
        original = claimed.items[0]
        revision = queue.settle("target", expected_revision=claimed.revision, token=token(original),
            outcome="completed", evidence={"receipt": "observed"}, now=1)
    with DurableQueue(path) as queue:
        item = queue.snapshot().items[0]
        assert item["priority"] == original["priority"]
        assert item["attempts"] == [dict(original["attempts"][0], state="completed", updated_at=1,
                                        evidence={"receipt": "observed"})]
        rows = stored_rows(path)
        reject("item_not_editable", lambda: queue.reprioritize(
            "target", priority=original["priority"], expected_revision=revision))
        assert stored_rows(path) == rows


@pytest.mark.parametrize("outcome", ["completed", "failed", "unknown", "expired"])
def test_reprioritize_never_rewrites_attempted_work_or_retry_evidence(tmp_path, outcome):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        queue.enqueue([Record("a", {}), Record("b", {})], expected_revision=0)
        revision = queue.reprioritize("a", priority=Fraction(-5, 3), expected_revision=1)
        claimed = lease(queue, revision, now=0, batch_size=2)
        captured = claimed.items[1]
        assert captured["id"] == "a" and captured["priority"] == Fraction(-5, 3)

        def refuse_edit():
            rows = stored_rows(path)
            for priority in (0, Fraction(-5, 3)):
                reject("item_not_editable", lambda: queue.reprioritize(
                    "a", priority=priority, expected_revision=revision))
                assert stored_rows(path) == rows

        revision = claimed.revision
        refuse_edit()  # A live lease refuses even an equal-priority no-op.
        if outcome != "expired":
            revision = queue.settle("a", expected_revision=revision, token=token(captured),
                outcome=outcome, evidence={"observation": outcome}, now=1)
        refuse_edit()
        before = queue.snapshot()
        if outcome in {"unknown", "expired"}:
            recovery = queue.recovery(now=10)
            recovered = next(row for row in recovery.items if row["item"]["id"] == "a")
            assert recovered["reason"] == ("outcome_unknown" if outcome == "unknown" else "lease_expired")
            assert recovered["item"] == before.items[0]
            assert queue.snapshot() == before
    with DurableQueue(path) as queue:
        assert queue.snapshot() == before
        refuse_edit()
        if outcome == "completed":
            return
        revision = queue.reconcile("a", expected_revision=revision, resolution="retry",
            evidence={"effect": "absent", "worker": "quiescent"}, now=10)
        retry = queue.snapshot().items[0]
        assert retry["state"] == "queued" and retry["priority"] == captured["priority"]
        assert retry["attempts"] == [dict(before.items[0]["attempts"][0], reconciliation={
            "resolution": "retry", "at": 10,
            "evidence": {"effect": "absent", "worker": "quiescent"}})]
        refuse_edit()
    with DurableQueue(path) as queue:
        assert queue.snapshot().items[0] == retry
        refuse_edit()
        again = lease(queue, revision, now=10)
        assert again.items[0]["id"] == "a"
        assert again.items[0]["priority"] == captured["priority"]
        assert again.items[0]["attempts"][0] == retry["attempts"][0]
        assert len(again.items[0]["attempts"]) == 2


class IntSubclass(int):
    pass


class FractionSubclass(Fraction):
    pass


@pytest.mark.parametrize("priority", [
    True, False, 1.0, float("nan"), float("inf"), "1", None, {},
    IntSubclass(1), FractionSubclass(1, 2), 2**256, -(2**256), Fraction(1, 2**256),
])
def test_reprioritize_rejects_malformed_priorities_without_any_row_change(tmp_path, priority):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        queue.enqueue([Record("a", {}), Record("b", {})], expected_revision=0)
        before = stored_rows(path)
        reject("invalid_number", lambda: queue.reprioritize("a", priority=priority, expected_revision=1))
        assert stored_rows(path) == before
        assert queue.reprioritize("a", priority=-1, expected_revision=1) == 2


@pytest.mark.parametrize("priority", [2**256 - 1, -(2**256 - 1), Fraction(-1, 2**256 - 1)])
def test_reprioritize_accepts_signed_256_bit_rational_boundaries(tmp_path, priority):
    with DurableQueue(tmp_path / "q") as queue:
        queue.enqueue([Record("a", {})], expected_revision=0)
        assert queue.reprioritize("a", priority=priority, expected_revision=1) == 2
        assert queue.snapshot().items[0]["priority"] == priority


@pytest.mark.parametrize("expected, code", [
    (0, "stale_revision"), (2, "stale_revision"), (None, "invalid_revision"),
    (True, "invalid_revision"), (1.0, "invalid_revision"), ("1", "invalid_revision"),
    (IntSubclass(1), "invalid_revision"), (-1, "invalid_revision"), (2**63, "invalid_revision"),
])
def test_reprioritize_validates_revision_even_for_equal_priority(tmp_path, expected, code):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        queue.enqueue([Record("a", {}), Record("b", {})], expected_revision=0)
        before = stored_rows(path)
        reject(code, lambda: queue.reprioritize("a", priority=Fraction(0), expected_revision=expected))
        assert stored_rows(path) == before
        assert queue.reprioritize("a", priority=Fraction(2, 1), expected_revision=1) == 2
        assert stored_rows(path)[1][0][2] == b'{"id":"a","payload":{},"priority":2,"queued_at":0}'


@pytest.mark.parametrize("identity, code", [
    ("absent", "missing_item"), ("", "invalid_identity"), (True, "invalid_identity"),
    ("bad\n", "invalid_identity"), ("\ud800", "invalid_identity"), ("\u00e9" * 129, "invalid_identity"),
])
def test_reprioritize_validates_identity_even_for_equal_priority(tmp_path, identity, code):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        queue.enqueue([Record("a", {}), Record("b", {})], expected_revision=0)
        before = stored_rows(path)
        reject(code, lambda: queue.reprioritize(identity, priority=0, expected_revision=1))
        assert stored_rows(path) == before
        assert queue.reprioritize("a", priority=1, expected_revision=1) == 2


@pytest.mark.parametrize("budget", ["record", "aggregate"])
def test_reprioritize_recalculates_exact_record_and_aggregate_byte_budgets(tmp_path, budget):
    path = tmp_path / "q"
    encoded = (b'{"id":"a","payload":"\xc3\xa9","priority":'
               b'{"numerator":1,"denominator":2},"queued_at":0}')
    other = b'{"id":"b","payload":{},"priority":0,"queued_at":0}'
    limits = Limits(max_record_bytes=len(encoded) + (10 if budget == "aggregate" else 0),
                    max_payload_bytes=len(encoded) + 2 * len(other) + (10 if budget == "record" else 0))
    with DurableQueue(path, limits=limits) as queue:
        queue.enqueue([Record("a", "\u00e9"), Record("b", {}), Record("c", {})], expected_revision=0)
        assert queue.reprioritize("a", priority=Fraction(1, 2), expected_revision=1) == 2
        before = stored_rows(path)
        assert before[1][0][2] == encoded
        assert sum(len(row[2]) for row in before[1]) == len(encoded) + 2 * len(other)
        for _ in range(3):
            assert queue.reprioritize("a", priority=Fraction(2, 4), expected_revision=2) == 2
            assert stored_rows(path) == before
        # Exactly one additional decimal byte exceeds the selected inclusive bound.
        reject("record_too_large" if budget == "record" else "payload_budget",
               lambda: queue.reprioritize("a", priority=Fraction(1, 20), expected_revision=2))
        assert stored_rows(path) == before
        # Shrinking releases actual bytes; repeated edits do not accumulate charges.
        assert queue.reprioritize("a", priority=1, expected_revision=2) == 3
        assert queue.reprioritize("a", priority=Fraction(1, 2), expected_revision=3) == 4
    with DurableQueue(path) as queue:
        assert queue.snapshot().revision == 4
        assert stored_rows(path)[1] == before[1]


def test_reprioritize_native_refusal_rolls_back_record_and_revision(tmp_path):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        queue.enqueue([Record("a", {}), Record("b", {})], expected_revision=0)
        before = stored_rows(path)
        with closing(sqlite3.connect(path)) as db:
            # Refuse revision publication after the item record has been updated.
            db.execute("CREATE TRIGGER reject_revision BEFORE UPDATE OF revision ON meta "
                       "BEGIN SELECT RAISE(ABORT, 'injected storage refusal'); END")
            db.commit()
        reject("storage_error", lambda: queue.reprioritize("a", priority=Fraction(1, 2),
                                                          expected_revision=1))
        assert stored_rows(path) == before
    with DurableQueue(path) as queue:
        assert stored_rows(path) == before
        # Equal values do not attempt publication even when writes would be refused.
        assert queue.reprioritize("a", priority=Fraction(0), expected_revision=1) == 1
        with closing(sqlite3.connect(path)) as db:
            db.execute("DROP TRIGGER reject_revision")
            db.commit()
        assert queue.reprioritize("a", priority=Fraction(1, 2), expected_revision=1) == 2


def test_close_reopen_preserves_identity_policy_inputs_leases_and_terminal_evidence(tmp_path):
    path = tmp_path / "queue.sqlite3"
    payload = {"workspace": "notes", "node": "summarize", "inputs": ["caf\u00e9", None]}
    with DurableQueue(path) as queue:
        assert queue.snapshot().revision == 0
        revision = queue.enqueue([
            Record("ordinary", payload, queued_at=Fraction(1, 2)),
            Record("urgent", {"file": "report.txt"}, priority=1, queued_at=Fraction(61, 2)),
            Record("last", {"operation": "export"}, priority=-2, queued_at=1),
        ], expected_revision=0)
        payload["inputs"].clear()
        claimed = lease(queue, revision, now=Fraction(61, 2), batch_size=2)
        # Exact tie: the ordinary item has aged one priority point.
        assert [item["id"] for item in claimed.items] == ["ordinary", "urgent"]
        evidence = {"receipt": "export-1", "bytes": 80}
        revision = queue.settle("ordinary", expected_revision=claimed.revision,
            token=token(claimed.items[0]), outcome="completed", evidence=evidence, now=31)
        evidence["receipt"] = "mutated"
        before = queue.snapshot()
        assert revision == 3
        assert before.items[0]["payload"]["inputs"] == ["caf\u00e9", None]
    with DurableQueue(path) as reopened:
        assert reopened.snapshot() == before
        ordinary, urgent, last = reopened.snapshot().items
        assert [ordinary["sequence"], urgent["sequence"], last["sequence"]] == [0, 1, 2]
        assert ordinary["priority"] == 0 and ordinary["queued_at"] == Fraction(1, 2)
        assert ordinary["state"] == "completed"
        assert ordinary["attempts"][0]["evidence"] == {"receipt": "export-1", "bytes": 80}
        assert urgent["state"] == "leased"
        assert urgent["attempts"][0]["claimant"] == "worker"
        assert urgent["attempts"][0]["expires_at"] == Fraction(81, 2)
        assert last["state"] == "queued"
        # Returned projections cannot change the authoritative records.
        urgent["attempts"][0]["claimant"] = "mutated"
        assert reopened.snapshot() == before
        next_claim = lease(reopened, revision, now=32)
        assert [item["id"] for item in next_claim.items] == ["last"]


def test_ordering_reuses_exact_policy_and_sequence_ties(tmp_path):
    with DurableQueue(tmp_path / "q") as queue:
        revision = queue.enqueue([
            Record("low", {}, priority=2**53), Record("high", {}, priority=2**53 + 1),
            Record("first", {}, priority=-1), Record("second", {}, priority=-1),
        ], expected_revision=0)
        claimed = lease(queue, revision, now=Fraction(1, 3), batch_size=4,
                        policy=Policy(aging_seconds=Fraction(2, 3)))
        assert [item["id"] for item in claimed.items] == ["high", "low", "first", "second"]


def test_concurrent_claimers_admit_each_item_at_most_once(tmp_path):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        revision = queue.enqueue([Record("alpha", {}), Record("beta", {}), Record("gamma", {})],
                                 expected_revision=0)
        handles = [DurableQueue(path) for _ in range(6)]
        try:
            for expected_id in ("alpha", "beta", "gamma"):
                barrier = Barrier(len(handles))

                def contender(index):
                    barrier.wait(timeout=10)
                    try:
                        return lease(handles[index], revision, claimant=f"worker-{index}")
                    except QueueError as error:
                        return error.code

                with ThreadPoolExecutor(max_workers=len(handles)) as pool:
                    outcomes = list(pool.map(contender, range(len(handles))))
                winners = [result for result in outcomes if result != "stale_revision"]
                assert len(winners) == 1
                assert [item["id"] for item in winners[0].items] == [expected_id]
                revision = winners[0].revision
            snapshot = queue.snapshot()
            assert [len(item["attempts"]) for item in snapshot.items] == [1, 1, 1]
            assert len({token(item) for item in snapshot.items}) == 3
            assert lease(queue, revision).items == ()
            assert queue.snapshot().revision == revision
        finally:
            for handle in handles:
                handle.close()


def test_concurrent_enqueues_share_capacity_and_sequence_atomically(tmp_path):
    path = tmp_path / "q"
    limits = Limits(max_items=1)
    with DurableQueue(path, limits=limits) as queue, DurableQueue(path) as other:
        barrier = Barrier(2)

        def admit(pair):
            handle, item_id = pair
            barrier.wait(timeout=10)
            try:
                return handle.enqueue([Record(item_id, {})], expected_revision=0)
            except QueueError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(admit, [(queue, "left"), (other, "right")]))
        assert outcomes.count(1) == 1 and outcomes.count("stale_revision") == 1
        before = queue.snapshot()
        reject("item_budget", lambda: other.enqueue([Record("third", {})], expected_revision=1))
        assert queue.snapshot() == before
        assert before.items[0]["sequence"] == 0


def test_expired_lease_requires_reconciliation_and_old_owner_is_fenced(tmp_path):
    with DurableQueue(tmp_path / "q") as queue:
        revision = queue.enqueue([Record("export", {"target": "output.txt"})], expected_revision=0)
        first = lease(queue, revision, now=10)
        old_token = token(first.items[0])
        reject("lease_active", lambda: queue.reconcile("export", expected_revision=2,
            resolution="retry", evidence={"check": "pending"}, now=19))
        reject("lease_expired", lambda: queue.renew("export", expected_revision=2,
            token=old_token, now=20, lease_seconds=10))
        reject("lease_expired", lambda: queue.settle("export", expected_revision=2,
            token=old_token, outcome="completed", evidence={"receipt": "late"}, now=20))
        assert lease(queue, 2, now=20).items == ()
        recovery = queue.recovery(now=20)
        assert recovery.revision == 2
        assert [(row["status"], row["reason"], row["reconcilable"]) for row in recovery.items] == [
            ("unknown", "lease_expired", True)]
        revision = queue.reconcile("export", expected_revision=2, resolution="retry",
            evidence={"effect": "absent", "prior_worker": "stopped"}, now=20)
        second = lease(queue, revision, now=20)
        assert token(second.items[0]) != old_token
        assert len(second.items[0]["attempts"]) == 2
        assert second.items[0]["attempts"][0]["reconciliation"] == {
            "resolution": "retry", "at": 20,
            "evidence": {"effect": "absent", "prior_worker": "stopped"}}
        reject("lease_conflict", lambda: queue.settle("export", expected_revision=second.revision,
            token=old_token, outcome="completed", evidence={"receipt": "obsolete"}, now=21))
        assert queue.snapshot().revision == second.revision


def test_retry_claim_cannot_precede_persisted_reconciliation(tmp_path):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        queue.enqueue([Record("retried", {})], expected_revision=0)
        lease(queue, 1, now=10)
        revision = queue.reconcile("retried", expected_revision=2, resolution="retry",
            evidence={"effect": "absent", "prior_worker": "stopped"}, now=30)
        revision = queue.enqueue([Record("fresh", {}, priority=1)], expected_revision=revision)
        before = queue.snapshot()
    with DurableQueue(path) as queue:
        # The fresh item sorts first; rejecting the retry must also undo its claim.
        reject("clock_regression", lambda: lease(queue, revision, now=29, batch_size=2))
        assert queue.snapshot() == before
        claimed = lease(queue, revision, now=30, batch_size=2)
        assert [item["id"] for item in claimed.items] == ["fresh", "retried"]
        assert [len(item["attempts"]) for item in claimed.items] == [1, 2]


def test_renewed_lease_survives_another_handle_and_reopen_does_not_revoke_it(tmp_path):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        revision = queue.enqueue([Record("work", {})], expected_revision=0)
        claimed = lease(queue, revision, now=0)
        revision = queue.renew("work", expected_revision=claimed.revision,
                               token=token(claimed.items[0]), now=5, lease_seconds=10)
        with DurableQueue(path) as other:
            recovery = other.recovery(now=10)
            assert recovery.items[0]["reason"] == "lease_unsettled"
            assert recovery.items[0]["reconcilable"] is False
            assert lease(other, revision, now=10).items == ()
        reject("stale_revision", lambda: queue.settle("work", expected_revision=claimed.revision,
            token=token(claimed.items[0]), outcome="completed", evidence={"receipt": "r"}, now=10))
        queue.settle("work", expected_revision=revision, token=token(claimed.items[0]),
                     outcome="completed", evidence={"receipt": "r"}, now=10)
    with DurableQueue(path) as queue:
        assert queue.snapshot().items[0]["attempts"][0]["expires_at"] == 15
        assert queue.recovery(now=100).items == ()


@pytest.mark.parametrize("outcome", ["completed", "failed", "unknown"])
def test_settled_items_never_automatically_retry_and_evidence_is_retained(tmp_path, outcome):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        revision = queue.enqueue([Record("work", {})], expected_revision=0)
        claimed = lease(queue, revision)
        revision = queue.settle("work", expected_revision=claimed.revision, token=token(claimed.items[0]),
            outcome=outcome, evidence={"observation": "provider-result", "outcome": outcome}, now=31)
    with DurableQueue(path) as queue:
        assert lease(queue, revision, now=1000).items == ()
        assert queue.snapshot().items[0]["state"] == outcome
        assert queue.snapshot().items[0]["attempts"][0]["evidence"]["outcome"] == outcome
        reject("duplicate_identity", lambda: queue.enqueue([Record("work", {})], expected_revision=revision))
        if outcome == "completed":
            reject("reconciliation_required", lambda: queue.reconcile("work", expected_revision=revision,
                resolution="retry", evidence={"check": "attempted-repeat"}, now=1000))
        else:
            revision = queue.reconcile("work", expected_revision=revision, resolution="retry",
                evidence={"effect": "absent", "remote": "quiescent"}, now=1000)
            assert len(lease(queue, revision, now=1000).items) == 1


def test_unknown_can_be_reconciled_completed_without_rewriting_original_evidence(tmp_path):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        revision = queue.enqueue([Record("publish", {})], expected_revision=0)
        claimed = lease(queue, revision, now=0)
        revision = queue.settle("publish", expected_revision=claimed.revision, token=token(claimed.items[0]),
            outcome="unknown", evidence={"transport": "acknowledgement_lost"}, now=1)
        revision = queue.reconcile("publish", expected_revision=revision, resolution="completed",
            evidence={"readback": "target-has-published-bytes"}, now=2)
    with DurableQueue(path) as queue:
        item = queue.snapshot().items[0]
        assert item["state"] == "completed"
        assert item["attempts"][0]["state"] == "unknown"
        assert item["attempts"][0]["evidence"] == {"transport": "acknowledgement_lost"}
        assert item["attempts"][0]["reconciliation"] == {
            "resolution": "completed", "at": 2,
            "evidence": {"readback": "target-has-published-bytes"}}
        assert lease(queue, revision, now=1000).items == ()


def test_process_death_after_effect_is_unknown_and_reopen_never_replays_it(tmp_path):
    path, effect = tmp_path / "q", tmp_path / "published.txt"
    script = """
import os, sys
from pathlib import Path
from plaina.durable_queue import DurableQueue, Record
queue = DurableQueue(sys.argv[1])
revision = queue.enqueue([Record('publish', {'destination': 'published.txt'})], expected_revision=0)
queue.claim(expected_revision=revision, claimant='child', now=10, lease_seconds=10)
with Path(sys.argv[2]).open('xb') as output:
    output.write(b'one externally observed effect')
    output.flush()
    os.fsync(output.fileno())
os._exit(23)
"""
    child = subprocess.run([sys.executable, "-B", "-c", script, str(path), str(effect)],
        env=child_env(), capture_output=True, text=True, timeout=20, **child_options())
    assert child.returncode == 23, child.stderr
    original_effect = effect.read_bytes()
    assert original_effect == b"one externally observed effect"
    with DurableQueue(path) as queue:
        assert queue.snapshot().items[0]["state"] == "leased"
        observed = queue.recovery(now=11)
        assert observed.items[0]["status"] == "unknown"
        assert observed.items[0]["item"]["attempts"][0]["claimant"] == "child"
        assert observed.items[0]["reconcilable"] is False
        assert lease(queue, observed.revision, now=100).items == ()
        # Even after lease expiry, reconciliation is required before any new claim.
        assert queue.recovery(now=100).items[0]["reason"] == "lease_expired"
        revision = queue.reconcile("publish", expected_revision=observed.revision,
            resolution="completed", evidence={"readback": "published.txt contains the effect"}, now=100)
        assert lease(queue, revision, now=101).items == ()
    with DurableQueue(path) as queue:
        assert queue.snapshot().items[0]["state"] == "completed"
        assert queue.recovery(now=102).items == ()
        assert effect.read_bytes() == original_effect


@pytest.mark.parametrize("bad_record", [
    {"id": "dict-is-not-a-record", "payload": {}}, Record("", {}), Record(True, {}),
    Record("bad\ud800", {}), Record("a" * 257, {}), Record("bad\nidentity", {}),
    Record("bad", (), 0), Record("bad", {1: "key"}), Record("bad", float("nan")),
    Record("bad", float("inf")), Record("bad", {"nested": {1, 2}}),
    Record("bad", {}, priority=1.0), Record("bad", {}, priority=True),
    Record("bad", {}, queued_at=-1), Record("bad", {}, queued_at=False),
    Record("bad", {}, priority=2**257),
])
def test_invalid_schemas_reject_whole_batch_without_publication(tmp_path, bad_record):
    with DurableQueue(tmp_path / "q") as queue:
        before = queue.snapshot()
        with pytest.raises(QueueError):
            queue.enqueue([Record("valid-prefix", {}), bad_record], expected_revision=0)
        assert queue.snapshot() == before
        queue.enqueue([Record("after", {})], expected_revision=0)
        assert queue.snapshot().items[0]["sequence"] == 0


def test_cyclic_and_deep_payloads_are_rejected_without_partial_admission(tmp_path):
    cycle = []
    cycle.append(cycle)
    deep = []
    for _ in range(33):
        deep = [deep]
    with DurableQueue(tmp_path / "q") as queue:
        for invalid in (cycle, deep):
            reject("invalid_record", lambda: queue.enqueue(
                [Record("prefix", {}), Record("bad", invalid)], expected_revision=0))
            assert queue.snapshot().items == ()


def test_duplicate_identities_inside_batch_and_against_store_are_atomic(tmp_path):
    with DurableQueue(tmp_path / "q") as queue:
        reject("duplicate_identity", lambda: queue.enqueue(
            [Record("same", {}), Record("same", {"other": 1})], expected_revision=0))
        revision = queue.enqueue([Record("same", {})], expected_revision=0)
        before = queue.snapshot()
        reject("duplicate_identity", lambda: queue.enqueue(
            [Record("prefix", {}), Record("same", {})], expected_revision=revision))
        assert queue.snapshot() == before


def test_item_budget_bounds_infinite_input_and_rejects_without_partial_admission(tmp_path):
    seen = []

    def records():
        for index in count():
            seen.append(index)
            yield Record(str(index), {})

    with DurableQueue(tmp_path / "q", limits=Limits(max_items=2)) as queue:
        reject("item_budget", lambda: queue.enqueue(records(), expected_revision=0))
        assert seen == [0, 1, 2]
        assert queue.snapshot().items == ()
        queue.enqueue([Record("a", {}), Record("b", {})], expected_revision=0)
        assert len(queue.snapshot().items) == 2


def test_byte_budgets_use_actual_compact_utf8_record_bytes(tmp_path):
    # This literal is an independent oracle for the documented record encoding.
    encoded = b'{"id":"a","payload":"\xc3\xa9","priority":0,"queued_at":0}'
    assert len(encoded) == 52
    limits = Limits(max_record_bytes=len(encoded), max_payload_bytes=2 * len(encoded))
    path = tmp_path / "q"
    with DurableQueue(path, limits=limits) as queue:
        reject("record_too_large", lambda: queue.enqueue(
            [Record("a", "\u00e9"), Record("b", "\u00e9x")], expected_revision=0))
        assert queue.snapshot().items == ()
        revision = queue.enqueue([Record("a", "\u00e9")], expected_revision=0)
        before = queue.snapshot()
        reject("payload_budget", lambda: queue.enqueue(
            [Record("b", "\u00e9"), Record("c", "\u00e9")], expected_revision=revision))
        assert queue.snapshot() == before
    with DurableQueue(path) as queue:
        assert queue.limits == limits
        queue.enqueue([Record("b", "\u00e9")], expected_revision=revision)
        assert len(queue.snapshot().items) == 2
        reject("payload_budget", lambda: queue.enqueue([Record("c", "\u00e9")], expected_revision=2))


@pytest.mark.parametrize("expected, code", [(0, "stale_revision"), (None, "invalid_revision"),
    (True, "invalid_revision"), (1.0, "invalid_revision"), (-1, "invalid_revision")])
def test_revision_checks_reject_enqueue_and_claim_atomically(tmp_path, expected, code):
    with DurableQueue(tmp_path / "q") as queue:
        queue.enqueue([Record("original", {})], expected_revision=0)
        before = queue.snapshot()
        reject(code, lambda: queue.enqueue([Record("new", {})], expected_revision=expected))
        reject(code, lambda: lease(queue, expected))
        assert queue.snapshot() == before


def test_evidence_budget_and_invalid_settlements_leave_lease_unchanged(tmp_path):
    with DurableQueue(tmp_path / "q", limits=Limits(max_evidence_bytes=32)) as queue:
        revision = queue.enqueue([Record("a", {})], expected_revision=0)
        claimed = lease(queue, revision)
        before = queue.snapshot()
        for outcome, evidence, code in [
            ("success", {"receipt": "r"}, "invalid_outcome"),
            ("completed", {}, "invalid_evidence"), ("completed", [], "invalid_evidence"),
            ("unknown", {"message": "x" * 100}, "record_too_large"),
            ("failed", {"unsupported": b"bytes"}, "invalid_record"),
        ]:
            reject(code, lambda: queue.settle("a", expected_revision=claimed.revision,
                token=token(claimed.items[0]), outcome=outcome, evidence=evidence, now=31))
            assert queue.snapshot() == before


def test_attempt_budget_blocks_retry_but_allows_final_reconciliation(tmp_path):
    with DurableQueue(tmp_path / "q", limits=Limits(max_attempts=1)) as queue:
        revision = queue.enqueue([Record("a", {})], expected_revision=0)
        claimed = lease(queue, revision)
        revision = queue.settle("a", expected_revision=claimed.revision, token=token(claimed.items[0]),
            outcome="unknown", evidence={"observation": "timeout"}, now=31)
        before = queue.snapshot()
        reject("attempt_budget", lambda: queue.reconcile("a", expected_revision=revision,
            resolution="retry", evidence={"effect": "absent"}, now=41))
        assert queue.snapshot() == before
        queue.reconcile("a", expected_revision=revision, resolution="failed",
                        evidence={"effect": "absent", "decision": "stop"}, now=41)
        assert queue.snapshot().items[0]["state"] == "failed"


@pytest.mark.parametrize("changes", [
    {"max_items": 0}, {"max_items": 4097}, {"max_items": True}, {"max_record_bytes": 0},
    {"max_payload_bytes": -1}, {"max_evidence_bytes": 65_537}, {"max_attempts": 65},
    {"max_lease_seconds": 604_801},
])
def test_invalid_limits_are_rejected(changes):
    reject("invalid_limits", lambda: Limits(**changes))


def test_persisted_limits_cannot_be_silently_changed_and_foreign_stores_are_untouched(tmp_path):
    path = tmp_path / "q"
    with DurableQueue(path, limits=Limits(max_items=2)) as queue:
        queue.enqueue([Record("a", {})], expected_revision=0)
        with pytest.raises(AttributeError):
            queue.limits = Limits(max_items=3)
    reject("limits_mismatch", lambda: DurableQueue(path, limits=Limits(max_items=3)))
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA user_version=99")
    original = path.read_bytes()
    reject("unsupported_format", lambda: DurableQueue(path))
    assert path.read_bytes() == original
    foreign = tmp_path / "workspace.sqlite3"
    with closing(sqlite3.connect(foreign)) as db:
        db.execute("CREATE TABLE workspace_objects(id TEXT PRIMARY KEY)")
        db.commit()
    original = foreign.read_bytes()
    reject("unsupported_format", lambda: DurableQueue(foreign))
    assert foreign.read_bytes() == original


@pytest.mark.parametrize("schema", [
    "CREATE VIEW foreign_view AS SELECT 1 AS value",
    "CREATE TABLE sqliteBackup (id INTEGER PRIMARY KEY)",
], ids=["view-only", "literal-reserved-prefix"])
def test_foreign_schema_is_rejected_without_changing_file_bytes(tmp_path, schema):
    path = tmp_path / "foreign.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute(schema)
        db.commit()
        assert db.execute("PRAGMA application_id").fetchone()[0] == 0
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
    original = path.read_bytes()
    reject("unsupported_format", lambda: DurableQueue(path))
    assert path.read_bytes() == original


@pytest.mark.parametrize("now", [-1, True, 1.0, float("inf"), "30"])
def test_invalid_clocks_do_not_change_queue(tmp_path, now):
    with DurableQueue(tmp_path / "q") as queue:
        queue.enqueue([Record("a", {})], expected_revision=0)
        reject("invalid_number", lambda: lease(queue, 1, now=now))
        reject("invalid_number", lambda: queue.recovery(now=now))
        assert queue.snapshot().revision == 1


def test_clock_regression_wrong_tokens_and_future_policy_inputs_are_visible(tmp_path):
    with DurableQueue(tmp_path / "q") as queue:
        queue.enqueue([Record("a", {}, queued_at=30)], expected_revision=0)
        reject("invalid_policy", lambda: lease(queue, 1, now=29))
        claimed = lease(queue, 1, now=30)
        reject("clock_regression", lambda: queue.renew("a", expected_revision=2,
            token=token(claimed.items[0]), now=29, lease_seconds=20))
        reject("lease_conflict", lambda: queue.settle("a", expected_revision=2, token="wrong",
            outcome="completed", evidence={"receipt": "r"}, now=31))
        reject("invalid_lease", lambda: queue.renew("a", expected_revision=2,
            token=token(claimed.items[0]), now=31, lease_seconds=1))
        reject("invalid_lease", lambda: lease(queue, 2, now=31, lease_seconds=100_000))
        assert queue.snapshot().revision == 2


def test_close_prevents_further_io(tmp_path):
    queue = DurableQueue(tmp_path / "q")
    queue.close()
    queue.close()
    reject("closed", queue.snapshot)
    reject("closed", lambda: queue.enqueue([Record("a", {})], expected_revision=0))


def test_native_transaction_failure_rolls_back_every_claim_in_batch(tmp_path):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        revision = queue.enqueue([Record("a", {}), Record("b", {})], expected_revision=0)
        before = queue.snapshot()
        # A real SQLite failure after the first update must roll back that update.
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TRIGGER reject_second BEFORE UPDATE ON items "
                       "WHEN NEW.id='b' BEGIN SELECT RAISE(ABORT, 'injected storage refusal'); END")
            db.commit()
        reject("storage_error", lambda: lease(queue, revision, batch_size=2))
        assert queue.snapshot() == before
    with DurableQueue(path) as queue:
        assert queue.snapshot() == before


def test_all_state_mutations_require_the_current_queue_revision(tmp_path):
    with DurableQueue(tmp_path / "q") as queue:
        queue.enqueue([Record("a", {})], expected_revision=0)
        claimed = lease(queue, 1)
        current_token = token(claimed.items[0])
        before = queue.snapshot()
        reject("stale_revision", lambda: queue.renew("a", expected_revision=1,
            token=current_token, now=31, lease_seconds=20))
        reject("stale_revision", lambda: queue.settle("a", expected_revision=1,
            token=current_token, outcome="unknown", evidence={"check": "timeout"}, now=31))
        reject("stale_revision", lambda: queue.reconcile("a", expected_revision=1,
            resolution="retry", evidence={"check": "absent"}, now=41))
        assert queue.snapshot() == before


@pytest.mark.parametrize("batch_size", [0, -1, True, 1.0, 1025])
def test_invalid_claim_batch_is_rejected_without_publication(tmp_path, batch_size):
    with DurableQueue(tmp_path / "q") as queue:
        queue.enqueue([Record("a", {})], expected_revision=0)
        reject("invalid_batch_size", lambda: lease(queue, 1, batch_size=batch_size))
        assert queue.snapshot().revision == 1


def test_expired_worker_may_record_uncertainty_and_reconciliation_retains_it(tmp_path):
    with DurableQueue(tmp_path / "q") as queue:
        queue.enqueue([Record("a", {})], expected_revision=0)
        claimed = lease(queue, 1, now=0)
        revision = queue.settle("a", expected_revision=2, token=token(claimed.items[0]),
            outcome="unknown", evidence={"transport": "timeout"}, now=11)
        before = queue.snapshot()
        reject("record_too_large", lambda: queue.reconcile("a", expected_revision=revision,
            resolution="retry", evidence={"body": "x" * 4096}, now=12))
        assert queue.snapshot() == before
        queue.reconcile("a", expected_revision=revision, resolution="failed",
                        evidence={"readback": "absent", "decision": "stop"}, now=12)
        attempt = queue.snapshot().items[0]["attempts"][0]
        assert attempt["evidence"] == {"transport": "timeout"}
        assert attempt["reconciliation"]["resolution"] == "failed"


@pytest.mark.parametrize("expected, code", [
    (0, "stale_revision"), (1, "stale_revision"), (3, "stale_revision"),
    (None, "invalid_revision"), (True, "invalid_revision"), (1.0, "invalid_revision"),
    ("2", "invalid_revision"), (IntSubclass(2), "invalid_revision"),
    (-1, "invalid_revision"), (2**63, "invalid_revision"),
])
def test_cancel_checks_revision_even_on_repeat(tmp_path, expected, code):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        queue.enqueue([Record("a", {})], expected_revision=0)
        assert queue.cancel("a", expected_revision=1) == 2
        image = stored_image(path)
        reject(code, lambda: queue.cancel("a", expected_revision=expected))
        assert stored_image(path) == image


def test_cancel_counter_exhaustion_rolls_back_and_noop_needs_no_counter(tmp_path):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        queue.enqueue([Record("a", {}), Record("b", {})], expected_revision=0)
        queue.cancel("a", expected_revision=1)
        with closing(sqlite3.connect(path)) as db:
            db.execute("UPDATE meta SET revision=?,next_sequence=?", (2**63 - 1, 2**63 - 1))
            db.commit()
        image = stored_image(path)
        assert queue.cancel("a", expected_revision=2**63 - 1) == 2**63 - 1
        assert stored_image(path) == image
        reject("counter_exhausted", lambda: queue.cancel("b", expected_revision=2**63 - 1))
        assert stored_image(path) == image
        reject("counter_exhausted", lambda: queue.enqueue(
            [Record("c", {})], expected_revision=2**63 - 1))
        assert stored_image(path) == image


def test_cancel_native_refusal_rolls_back_state_before_revision_publication(tmp_path):
    path = tmp_path / "q"
    with DurableQueue(path) as queue:
        queue.enqueue([Record("a", {}), Record("b", {})], expected_revision=0)
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TRIGGER reject_revision BEFORE UPDATE OF revision ON meta "
                       "BEGIN SELECT RAISE(ABORT, 'injected storage refusal'); END")
            db.commit()
        image = stored_image(path)
        reject("storage_error", lambda: queue.cancel("b", expected_revision=1))
        assert stored_image(path) == image
    with DurableQueue(path) as queue:
        assert stored_image(path) == image
        with closing(sqlite3.connect(path)) as db:
            db.execute("DROP TRIGGER reject_revision")
            db.commit()
        assert queue.cancel("b", expected_revision=1) == 2
    reject("closed", lambda: queue.cancel("b", expected_revision=2))


def create_version_one_store(path):
    """Author the original schema and noncanonical evidence without queue writers."""
    limits = {"max_items": 12, "max_record_bytes": 2048, "max_payload_bytes": 20000,
              "max_evidence_bytes": 1024, "max_attempts": 4, "max_lease_seconds": 120}
    states = ("queued", "leased", "completed", "failed", "unknown", "queued")
    expected_items = []
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                   "revision INTEGER NOT NULL, next_sequence INTEGER NOT NULL, limits BLOB NOT NULL)")
        db.execute("CREATE TABLE items(id TEXT PRIMARY KEY, sequence INTEGER NOT NULL UNIQUE, "
                   "record BLOB NOT NULL, state TEXT NOT NULL CHECK(state IN "
                   "('queued','leased','completed','failed','unknown')), attempts BLOB NOT NULL)")
        db.execute("INSERT INTO meta VALUES(1,37,19,?)",
                   (json.dumps(limits, indent=2).encode("utf-8"),))
        for index, state in enumerate(states):
            identity = "eligible" if index == 0 else f"history-{index}"
            record = {"id": identity, "payload": {"text": "caf\u00e9", "input": [index, None]},
                      "priority": {"numerator": -2, "denominator": 4},
                      "queued_at": {"numerator": 1, "denominator": 3}}
            attempts = []
            if index:
                attempt_state = "failed" if index == 5 else state
                reconciliation = ({"resolution": "retry", "at": 12,
                    "evidence": {"effect": "absent", "worker": "quiescent", "note": "\u00e9"}}
                    if index == 5 else None)
                attempts = [{"token": f"original-token-{index}", "claimant": "original-owner",
                    "claimed_at": 1, "expires_at": 11, "updated_at": 2,
                    "state": attempt_state, "evidence": None if state == "leased" else
                    {"observation": attempt_state, "bytes": "\u00e9"},
                    "reconciliation": reconciliation}]
            # Whitespace, UTF-8 and unreduced rationals must survive byte-for-byte.
            db.execute("INSERT INTO items VALUES(?,?,?,?,?)", (
                identity, index + 7, json.dumps(record, ensure_ascii=False, indent=1).encode("utf-8"),
                state, json.dumps(attempts, ensure_ascii=False, indent=2).encode("utf-8")))
            expected_items.append(dict(record, priority=Fraction(-1, 2), queued_at=Fraction(1, 3),
                                       sequence=index + 7, state=state, attempts=attempts))
        db.execute("PRAGMA application_id=1346457905")  # Original PAQ1 identity.
        db.execute("PRAGMA user_version=1")
        db.commit()
    return Limits(**limits), tuple(expected_items)


def test_version_one_upgrade_preserves_original_bytes_and_all_observations(tmp_path):
    path, effect = tmp_path / "q", tmp_path / "effect.txt"
    effect.write_bytes(b"unchanged effect sentinel")
    assert effect.read_bytes() == b"unchanged effect sentinel"
    limits, expected = create_version_one_store(path)
    original = stored_image(path)
    assert original[:2] == (1, 0x50415131)
    with DurableQueue(path, limits=limits) as queue:
        assert queue.limits == limits
        assert queue.snapshot().revision == 37
        assert queue.snapshot().items == expected
        migrated = stored_image(path)
        assert migrated[:2] == (2, original[1])
        assert migrated[3] == original[3]
        assert "'cancelled'" in next(row[3] for row in migrated[2] if row[1] == "items")
        assert [row["item"]["id"] for row in queue.recovery(now=12).items] == [
            "history-1", "history-4"]
        assert stored_image(path) == migrated
    with DurableQueue(path) as queue:
        assert queue.snapshot().items == expected
        assert stored_image(path) == migrated  # Version 2 reopen is unchanged.
        assert queue.cancel("eligible", expected_revision=37) == 38
        old_meta, old_rows = original[3]
        row = old_rows[0]
        assert stored_rows(path) == (((1, 38, 19, old_meta[0][3]),),
            ((row[0], row[1], row[2], "cancelled", row[4]),) + old_rows[1:])
        retained = queue.snapshot()
    with DurableQueue(path) as queue:
        assert queue.snapshot() == retained
        assert queue.snapshot().items[1:] == expected[1:]
        assert queue.snapshot().items[0]["attempts"] == []
    assert effect.read_bytes() == b"unchanged effect sentinel"


@pytest.mark.parametrize("schema", [
    "CREATE VIEW retained_view AS SELECT id,state FROM items",
    "CREATE INDEX retained_index ON items(state)",
    "CREATE TRIGGER retained_guard BEFORE UPDATE OF state ON items "
    "BEGIN SELECT RAISE(ABORT, 'retained state guard'); END",
    "CREATE TRIGGER retained_guard BEFORE UPDATE OF revision ON meta "
    "BEGIN SELECT RAISE(ABORT, 'retained revision guard'); END",
], ids=["view", "index", "item-trigger", "meta-trigger"])
def test_version_one_extra_schema_objects_are_refused_intact(tmp_path, schema):
    path = tmp_path / "q"
    create_version_one_store(path)
    with closing(sqlite3.connect(path)) as db:
        db.execute(schema)
        db.commit()
    original, file_bytes = stored_image(path), path.read_bytes()
    assert original[0] == 1
    # Establish that each native trigger really enforces a retained constraint.
    if schema.startswith("CREATE TRIGGER"):
        with closing(sqlite3.connect(path)) as db:
            with pytest.raises(sqlite3.IntegrityError, match="retained .* guard"):
                db.execute("UPDATE items SET state='leased' WHERE id='eligible'"
                           if "ON items" in schema else "UPDATE meta SET revision=38")
        assert stored_image(path) == original
        assert path.read_bytes() == file_bytes
    reject("unsupported_format", lambda: DurableQueue(path))
    assert stored_image(path) == original
    assert path.read_bytes() == file_bytes


@pytest.mark.parametrize("failure_statement", ["DROP TABLE items", "PRAGMA user_version=2"])
def test_version_one_migration_late_failure_rolls_back_schema_version_and_bytes(
        tmp_path, monkeypatch, failure_statement):
    path = tmp_path / "q"
    limits, expected = create_version_one_store(path)
    original = stored_image(path)
    connect = sqlite3.connect
    executed = []

    class FailingConnection:
        """Delegate native SQLite work, then fail at a specified migration boundary."""

        def __init__(self, *args, **kwargs):
            self.db = connect(*args, **kwargs)

        @property
        def row_factory(self):
            return self.db.row_factory

        @row_factory.setter
        def row_factory(self, value):
            self.db.row_factory = value

        def __getattr__(self, name):
            return getattr(self.db, name)

        def execute(self, statement, *args):
            result = self.db.execute(statement, *args)
            executed.append(statement)
            if statement == failure_statement:
                error = sqlite3.OperationalError("injected late migration refusal")
                error.sqlite_errorcode = sqlite3.SQLITE_IOERR
                raise error
            return result

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", FailingConnection)
        reject("storage_error", lambda: DurableQueue(path))
    assert any(sql.startswith("INSERT INTO items_v2 SELECT") for sql in executed)
    assert "DROP TABLE items" in executed
    assert stored_image(path) == original
    with DurableQueue(path, limits=limits) as queue:
        assert queue.snapshot().revision == 37
        assert queue.snapshot().items == expected
        assert stored_image(path)[0] == 2
        assert stored_rows(path) == original[3]


@pytest.mark.parametrize("damage, code", [
    ("mismatched_limits", "limits_mismatch"), ("invalid_limits", "invalid_store"),
    ("malformed_limits", "invalid_store"), ("missing_limits", "invalid_store"),
    ("foreign_application", "unsupported_format"), ("unsupported_version", "unsupported_format"),
    ("foreign_table", "unsupported_format"),
])
def test_version_one_refusals_preserve_complete_store_preimage(tmp_path, damage, code):
    path = tmp_path / "q"
    create_version_one_store(path)
    with closing(sqlite3.connect(path)) as db:
        if damage == "invalid_limits":
            db.execute("UPDATE meta SET limits=?", (b'{"max_items":0}',))
        elif damage == "malformed_limits":
            db.execute("UPDATE meta SET limits=?", (b'not JSON',))
        elif damage == "missing_limits":
            db.execute("DELETE FROM meta")
        elif damage == "foreign_application":
            db.execute("PRAGMA application_id=123")
        elif damage == "unsupported_version":
            db.execute("PRAGMA user_version=99")
        elif damage == "foreign_table":
            db.execute("CREATE TABLE workspace(id TEXT)")
        db.commit()
    original, file_bytes = stored_image(path), path.read_bytes()
    reject(code, lambda: DurableQueue(path, **(
        {"limits": Limits(max_items=3)} if damage == "mismatched_limits" else {})))
    assert stored_image(path) == original
    assert path.read_bytes() == file_bytes


def read_sql_item(path, item_id):
    """Independent committed-row oracle using stdlib JSON and exact rationals."""
    def rational(value):
        if set(value) == {"numerator", "denominator"}:
            return Fraction(value["numerator"], value["denominator"])
        return value

    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN")
        revision = db.execute("SELECT revision FROM meta").fetchone()[0]
        identity, sequence, record, state, attempts = db.execute(
            "SELECT id,sequence,record,state,attempts FROM items WHERE id=?", (item_id,)).fetchone()
    item = json.loads(record, object_hook=rational)
    assert item["id"] == identity
    return revision, dict(item, sequence=sequence, state=state,
                          attempts=json.loads(attempts, object_hook=rational))


@pytest.fixture
def inspection_store(tmp_path):
    """Author a format-2 store independently, including substantial other work."""
    path = tmp_path / "inspection.sqlite3"
    limits = {"max_items": 32, "max_record_bytes": 65536, "max_payload_bytes": 1048576,
              "max_evidence_bytes": 4096, "max_attempts": 4, "max_lease_seconds": 120}
    selected_id = "chosen' OR 1=1 --"
    evidence = {"transport": ["acknowledgement lost", {"body": "e" * 2000}]}
    reconciliation = {"resolution": "retry", "at": {"numerator": 7, "denominator": 3},
                      "evidence": {"effect": "absent", "worker": ["stopped"]}}
    first = {"token": "retained-first", "claimant": "original-worker",
             "claimed_at": {"numerator": 1, "denominator": 3},
             "expires_at": {"numerator": 4, "denominator": 3},
             "updated_at": {"numerator": 2, "denominator": 3},
             "state": "unknown", "evidence": evidence, "reconciliation": reconciliation}
    second = {"token": "retained-second", "claimant": "second-worker",
              "claimed_at": 3, "expires_at": 5, "updated_at": 4, "state": "failed",
              "evidence": {"failure": ["refused"]}, "reconciliation": {
                  "resolution": "retry", "at": {"numerator": 13, "denominator": 3},
                  "evidence": {"decision": ["try again"], "effect": "absent"}}}
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                   "revision INTEGER NOT NULL, next_sequence INTEGER NOT NULL, limits BLOB NOT NULL)")
        db.execute("CREATE TABLE items(id TEXT PRIMARY KEY, sequence INTEGER NOT NULL UNIQUE, "
                   "record BLOB NOT NULL, state TEXT NOT NULL CHECK(state IN "
                   "('queued','leased','completed','failed','unknown','cancelled')), attempts BLOB NOT NULL)")
        db.execute("INSERT INTO meta VALUES(1,47,29,?)", (json.dumps(limits).encode(),))
        for index in range(13):
            identity = selected_id if index == 6 else f"unrelated-{index}"
            record = {"id": identity, "payload": {"document": "w" * 16000, "parts": [index, None]},
                      "priority": {"numerator": -6, "denominator": 8},
                      "queued_at": {"numerator": 1, "denominator": 3}}
            db.execute("INSERT INTO items VALUES(?,?,?,?,?)", (identity, index + 11,
                json.dumps(record, indent=1).encode(), "queued",
                json.dumps([first, second], indent=2).encode()))
        db.execute("PRAGMA application_id=1346457905")
        db.execute("PRAGMA user_version=2")
        db.commit()
    expected = {"id": selected_id, "payload": {"document": "w" * 16000, "parts": [6, None]},
                "priority": Fraction(-3, 4), "queued_at": Fraction(1, 3), "sequence": 17,
                "state": "queued", "attempts": [dict(first, claimed_at=Fraction(1, 3),
                    expires_at=Fraction(4, 3), updated_at=Fraction(2, 3),
                    reconciliation=dict(reconciliation, at=Fraction(7, 3))),
                    dict(second, reconciliation=dict(second["reconciliation"], at=Fraction(13, 3)))]}
    return path, selected_id, expected


def test_inspect_authored_store_matches_literal_sql_and_snapshot_without_effects(inspection_store, tmp_path):
    path, identity, expected = inspection_store
    effect = tmp_path / "effect.txt"
    effect.write_bytes(b"independent effect sentinel")
    before = stored_rows(path)
    assert read_sql_item(path, identity) == (47, expected)
    with DurableQueue(path) as queue:
        result = queue.inspect(identity)
        assert result == ItemSnapshot(47, expected)
        assert result.item == queue.snapshot().items[6]
        assert type(result.item["priority"]) is Fraction
        assert type(result.item["queued_at"]) is Fraction
        assert type(result.item["attempts"][0]["claimed_at"]) is Fraction
        assert type(result.item["attempts"][1]["reconciliation"]["at"]) is Fraction
        with pytest.raises(FrozenInstanceError):
            result.revision = 48
        with pytest.raises(FrozenInstanceError):
            result.item = {}
    with DurableQueue(path) as reopened:
        assert reopened.inspect(identity) == result
    assert stored_rows(path) == before
    assert effect.read_bytes() == b"independent effect sentinel"


def test_inspect_decodes_only_selected_envelopes_with_parameterized_sql(inspection_store, monkeypatch):
    path, identity, expected = inspection_store
    with DurableQueue(path) as queue:
        before = stored_rows(path)
        selected = next(row for row in before[1] if row[0] == identity)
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

        def forbidden_snapshot():
            pytest.fail("point inspection materialized the queue")

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", connect)
            patch.setattr(durable_queue, "decode_json", decode)
            patch.setattr(queue, "snapshot", forbidden_snapshot)
            assert queue.inspect(identity) == ItemSnapshot(47, expected)
        assert decoded == [selected[2], selected[4]]
        assert [entry for entry in statements if "FROM items" in entry[0]] == [
            ("SELECT * FROM items WHERE id=?", (identity,))]
        assert stored_rows(path) == before


def test_inspect_results_detach_payload_attempts_and_reconciliation(inspection_store):
    path, identity, expected = inspection_store
    with DurableQueue(path) as queue:
        first, other = queue.inspect(identity), queue.inspect(identity)
        snapshot = queue.snapshot()
        first.item["payload"]["parts"].append("local edit")
        first.item["attempts"][0]["evidence"]["transport"][1]["body"] = "local edit"
        first.item["attempts"][0]["reconciliation"]["evidence"]["worker"].append("local edit")
        first.item["attempts"].reverse()
        first.item["attempts"].append({"local": True})
        assert other == ItemSnapshot(47, expected)
        assert snapshot.items[6] == expected
        snapshot.items[6]["attempts"].clear()
        assert queue.inspect(identity) == other
    assert read_sql_item(path, identity) == (47, expected)


def test_inspect_public_states_retains_exact_history_after_committed_ack_loss(tmp_path, monkeypatch):
    path, effect = tmp_path / "q", tmp_path / "effect.txt"
    effect.write_bytes(b"effect observed independently")
    identities = ("leased", "completed", "failed", "unknown", "retry", "queued", "cancelled")
    with DurableQueue(path) as queue:
        revision = queue.enqueue([Record(identity, {"parts": [index, "caf\u00e9"]},
            priority=10 - index, queued_at=Fraction(1, 3)) for index, identity in enumerate(identities)],
            expected_revision=0)
        revision = queue.cancel("cancelled", expected_revision=revision)
        claimed = lease(queue, revision, now=Fraction(5, 3), lease_seconds=Fraction(7, 3), batch_size=5)
        assert [item["id"] for item in claimed.items] == list(identities[:5])
        tokens = {item["id"]: token(item) for item in claimed.items}
        revision = claimed.revision
        for outcome in ("completed", "failed", "unknown", "retry"):
            revision = queue.settle(outcome, expected_revision=revision, token=tokens[outcome],
                now=2, outcome="unknown" if outcome == "retry" else outcome,
                evidence={"original": [outcome, {"receipt": "retained"}]})
        revision = queue.reconcile("retry", expected_revision=revision, resolution="retry",
            now=Fraction(7, 3), evidence={"readback": ["absent"], "worker": "stopped"})
        retried = lease(queue, revision, now=3, lease_seconds=2)
        assert retried.items[0]["id"] == "retry"
        revision = queue.settle("retry", expected_revision=retried.revision,
            token=token(retried.items[0]), now=Fraction(10, 3), outcome="unknown",
            evidence={"second": ["timeout"]})
        native_connect = sqlite3.connect

        class LostAcknowledgement(sqlite3.Connection):
            def commit(self):
                super().commit()  # The real durable publication precedes the simulated loss.
                error = sqlite3.OperationalError("injected acknowledgement loss after commit")
                error.sqlite_errorcode = sqlite3.SQLITE_IOERR
                raise error

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", lambda *args, **kwargs: native_connect(
                *args, factory=LostAcknowledgement, **kwargs))
            reject("storage_error", lambda: queue.reconcile("retry", expected_revision=revision,
                resolution="retry", now=Fraction(11, 3),
                evidence={"readback": ["absent again"], "worker": "stopped"}))
        assert read_sql_item(path, "retry")[0] == revision + 1
    with DurableQueue(path) as queue, DurableQueue(path) as writer:
        before = stored_rows(path)
        snapshot = queue.snapshot()
        for identity in identities:
            expected_revision, expected = read_sql_item(path, identity)
            result = queue.inspect(identity)
            assert result == ItemSnapshot(expected_revision, expected)
            assert result.item == next(item for item in snapshot.items if item["id"] == identity)
        retry = queue.inspect("retry")
        assert retry.item["state"] == "queued"
        assert [attempt["state"] for attempt in retry.item["attempts"]] == ["unknown", "unknown"]
        assert [attempt["evidence"] for attempt in retry.item["attempts"]] == [
            {"original": ["retry", {"receipt": "retained"}]}, {"second": ["timeout"]}]
        assert [attempt["reconciliation"] for attempt in retry.item["attempts"]] == [
            {"resolution": "retry", "at": Fraction(7, 3),
             "evidence": {"readback": ["absent"], "worker": "stopped"}},
            {"resolution": "retry", "at": Fraction(11, 3),
             "evidence": {"readback": ["absent again"], "worker": "stopped"}}]
        assert stored_rows(path) == before
        assert effect.read_bytes() == b"effect observed independently"
        observed = queue.inspect("queued")
        writer.enqueue([Record("unrelated", {})], expected_revision=observed.revision)
        before = stored_rows(path)
        reject("stale_revision", lambda: queue.cancel("queued", expected_revision=observed.revision))
        assert stored_rows(path) == before


@pytest.mark.parametrize("identity", [None, True, 3, "", "x" * 257, "\u00e9" * 129,
                                    "bad\nidentity", "bad\x7fidentity", "\ud800"])
def test_inspect_invalid_identity_precedes_transaction_and_can_be_corrected(
        inspection_store, tmp_path, monkeypatch, identity):
    path, valid, expected = inspection_store
    effect = tmp_path / "effect.txt"
    effect.write_bytes(b"unchanged")
    with DurableQueue(path) as queue:
        before = stored_rows(path)
        with monkeypatch.context() as patch:
            def forbidden_connect(*args, **kwargs):
                pytest.fail("malformed identity opened a transaction")
            patch.setattr(sqlite3, "connect", forbidden_connect)
            reject("invalid_identity", lambda: queue.inspect(identity))
        assert stored_rows(path) == before
        assert effect.read_bytes() == b"unchanged"
        assert queue.inspect(valid) == ItemSnapshot(47, expected)
        assert stored_rows(path) == before


def test_inspect_missing_closed_and_native_read_refusal_leave_store_and_effect_intact(
        inspection_store, tmp_path, monkeypatch):
    path, identity, expected = inspection_store
    effect = tmp_path / "effect.txt"
    effect.write_bytes(b"unchanged")
    with DurableQueue(path) as queue:
        before = stored_rows(path)
        reject("missing_item", lambda: queue.inspect("not retained"))
        assert stored_rows(path) == before
        assert effect.read_bytes() == b"unchanged"
        assert queue.inspect(identity) == ItemSnapshot(47, expected)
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
            with pytest.raises(QueueError) as caught:
                queue.inspect(identity)
            assert caught.value.code == "storage_error"
            assert isinstance(caught.value.__cause__, sqlite3.DatabaseError)
        assert denied == [("items", "record")]
        assert stored_rows(path) == before
        assert effect.read_bytes() == b"unchanged"
        assert queue.inspect(identity) == ItemSnapshot(47, expected)
        # Use a native exclusive lock with a zero wait, rather than simulating SQLITE_BUSY.
        with closing(native_connect(path, isolation_level=None)) as blocker:
            blocker.execute("BEGIN EXCLUSIVE")
            with monkeypatch.context() as patch:
                def impatient_connect(*args, **kwargs):
                    return native_connect(*args, **dict(kwargs, timeout=0))
                patch.setattr(sqlite3, "connect", impatient_connect)
                reject("busy", lambda: queue.inspect(identity))
            blocker.rollback()
        assert stored_rows(path) == before
        assert effect.read_bytes() == b"unchanged"
        assert queue.inspect(identity) == ItemSnapshot(47, expected)
    reject("closed", lambda: queue.inspect(identity))
    assert stored_rows(path) == before
    assert effect.read_bytes() == b"unchanged"


def test_inspect_expired_lease_does_not_grant_retry(tmp_path):
    path, effect = tmp_path / "q", tmp_path / "effect.txt"
    effect.write_bytes(b"no new effect")
    with DurableQueue(path) as queue:
        queue.enqueue([Record("expired", {})], expected_revision=0)
        claimed = lease(queue, 1, now=0, lease_seconds=1)
    with DurableQueue(path) as queue:
        before = stored_rows(path)
        assert queue.inspect("expired") == ItemSnapshot(2, claimed.items[0])
        assert lease(queue, 2, now=100).items == ()
        assert queue.inspect("expired").item["state"] == "leased"
        assert stored_rows(path) == before
        assert effect.read_bytes() == b"no new effect"


def test_inspect_revision_and_item_share_read_snapshot_during_writer_commit(tmp_path, monkeypatch):
    path = tmp_path / "q"
    with DurableQueue(path) as reader, DurableQueue(path) as writer:
        reader.enqueue([Record("selected", {"parts": [1]}), Record("other", {})], expected_revision=0)
        # WAL permits a real writer commit while the old read transaction stays open.
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        old_revision, old_item = read_sql_item(path, "selected")
        revision_read, committed = Event(), Event()
        native_revision = reader._revision

        def paused_revision(db):
            revision = native_revision(db)
            revision_read.set()
            assert committed.wait(10), "writer did not finish within the bound"
            return revision

        monkeypatch.setattr(reader, "_revision", paused_revision)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(reader.inspect, "selected")
            try:
                assert revision_read.wait(10), "reader did not establish its snapshot"
                assert writer.cancel("selected", expected_revision=old_revision) == old_revision + 1
                assert read_sql_item(path, "selected")[1]["state"] == "cancelled"
            finally:
                committed.set()
            result = future.result(timeout=15)
        assert result == ItemSnapshot(old_revision, old_item)
        assert reader.inspect("selected") == ItemSnapshot(old_revision + 1, dict(old_item, state="cancelled"))
