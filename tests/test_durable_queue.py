"""Real queue transactions, concurrent handles and process-death recovery."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from fractions import Fraction
from itertools import count
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Barrier

import plaina
import pytest

from plaina.durable_queue import DurableQueue, Limits, QueueError, Record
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
