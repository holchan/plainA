"""Bounded, explicit queue admission and leases for caller-owned work records.

This store does not execute work, own workspace state, or infer effect outcomes.
Every mutation uses a queue revision; expired leases require reconciliation.
"""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from fractions import Fraction
from itertools import islice
import os
from pathlib import Path
import sqlite3
import uuid

from .queue_policy import MAX_ITEMS, Item, Policy, order, plan
from .serialization import (
    JSONValue, Limits as JSONLimits, SerializationError, decode_json, encode_json,
)

_APPLICATION_ID = 0x50415131
_VERSION = 2
_MAX_COUNTER = 2**63 - 1
_STATES = {"queued", "leased", "completed", "failed", "unknown", "cancelled"}
_ITEM_COLUMNS = (
    "(id TEXT PRIMARY KEY, sequence INTEGER NOT NULL UNIQUE, "
    "record BLOB NOT NULL, state TEXT NOT NULL CHECK(state IN "
    "('queued','leased','completed','failed','unknown','cancelled')), attempts BLOB NOT NULL)"
)
_UNSET = object()


class QueueError(ValueError):
    """A rejected operation. Codes and messages contain no caller payloads."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Limits:
    """Persisted admission, evidence, attempt and lease budgets."""

    max_items: int = 1024
    max_record_bytes: int = 65_536
    max_payload_bytes: int = 4_194_304
    max_evidence_bytes: int = 4096
    max_attempts: int = 16
    max_lease_seconds: int = 86_400

    def __post_init__(self) -> None:
        bounds = (
            (self.max_items, MAX_ITEMS), (self.max_record_bytes, 1_048_576),
            (self.max_payload_bytes, 67_108_864), (self.max_evidence_bytes, 65_536),
            (self.max_attempts, 64), (self.max_lease_seconds, 604_800),
        )
        if any(type(value) is not int or not 1 <= value <= bound for value, bound in bounds):
            raise QueueError("invalid_limits")


@dataclass(frozen=True)
class Record:
    """An explicit work identity and detached-at-admission JSON payload."""

    id: str
    payload: JSONValue
    priority: int | Fraction = 0
    queued_at: int | Fraction = 0


@dataclass(frozen=True)
class Snapshot:
    """All retained items, in insertion order, at one queue revision."""

    revision: int
    items: tuple[dict, ...]


@dataclass(frozen=True)
class ItemSnapshot:
    """One retained item at a queue revision; nested JSON remains mutable."""

    revision: int
    item: dict


@dataclass(frozen=True)
class QueuePage:
    """A detached insertion-ordered page of stored states at one revision."""

    revision: int
    items: tuple[dict, ...]
    total: int
    offset: int
    limit: int


@dataclass(frozen=True)
class QueueCounts:
    """Stored occupancy at one revision; the counts dictionary is detached."""

    revision: int
    total: int
    counts: dict[str, int]


@dataclass(frozen=True)
class Claims:
    """Only the items admitted by this claim, in policy order."""

    revision: int
    items: tuple[dict, ...]


@dataclass(frozen=True)
class RecoverySnapshot:
    """Unsettled attempts; inspection neither fences nor retries live work."""

    revision: int
    items: tuple[dict, ...]


def _identifier(value: object) -> str:
    if type(value) is not str or not 1 <= len(value) <= 256:
        raise QueueError("invalid_identity")
    try:
        if len(value.encode("utf-8", "strict")) > 256 or any(
                ord(char) < 32 or ord(char) == 127 for char in value):
            raise QueueError("invalid_identity")
    except UnicodeEncodeError:
        raise QueueError("invalid_identity") from None
    return value


def _exact(value: object, *, nonnegative: bool = True) -> Fraction:
    if type(value) not in (int, Fraction):
        raise QueueError("invalid_number")
    value = Fraction(value)
    if ((nonnegative and value < 0) or value.numerator.bit_length() > 256
            or value.denominator.bit_length() > 256):
        raise QueueError("invalid_number")
    return value


def _wire(value: int | Fraction) -> int | dict:
    value = Fraction(value)
    if value.denominator == 1:
        return value.numerator
    return {"numerator": value.numerator, "denominator": value.denominator}


def _number(value: object) -> int | Fraction:
    if type(value) is int:
        return value
    if (type(value) is dict and set(value) == {"numerator", "denominator"}
            and type(value["numerator"]) is int and type(value["denominator"]) is int
            and value["denominator"] > 0):
        return Fraction(value["numerator"], value["denominator"])
    raise QueueError("invalid_store")


def _encode(value: JSONValue, maximum: int) -> bytes:
    try:
        return encode_json(value, limits=JSONLimits(max_bytes=maximum, max_depth=32,
                                                   max_values=100_000))
    except SerializationError as error:
        raise QueueError("record_too_large" if error.code == "byte_limit"
                         else "invalid_record") from error


class DurableQueue:
    """One dedicated SQLite file, shared by explicit callers and claimers.

    Connections are short-lived and transactions contain only local queue I/O.
    Separate handles and threads may operate concurrently. Close only after
    calls on that handle finish; closing does not cancel or release leases.
    """

    def __init__(self, path: str | os.PathLike[str], *, limits: Limits | None = None) -> None:
        if limits is not None and type(limits) is not Limits:
            raise QueueError("invalid_limits")
        self.path = Path(path).resolve()
        self._closed = False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction(write=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            application = db.execute("PRAGMA application_id").fetchone()[0]
            # Inspect every object before taking ownership; GLOB treats '_' literally.
            schema = tuple(db.execute(
                "SELECT type,name FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'"))
            tables = {row["name"] for row in schema if row["type"] == "table"}
            if version == 0 and application == 0 and not schema:
                self._limits = limits or Limits()
                db.execute("CREATE TABLE meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                           "revision INTEGER NOT NULL, next_sequence INTEGER NOT NULL, "
                           "limits BLOB NOT NULL)")
                db.execute("CREATE TABLE items" + _ITEM_COLUMNS)
                db.execute("INSERT INTO meta VALUES(1,0,0,?)", (_encode(asdict(self.limits), 4096),))
                db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
                db.execute(f"PRAGMA user_version={_VERSION}")
            else:
                if (version not in (1, _VERSION) or application != _APPLICATION_ID
                        or tables != {"meta", "items"}):
                    raise QueueError("unsupported_format")
                row = db.execute("SELECT limits FROM meta WHERE singleton=1").fetchone()
                if row is None:
                    raise QueueError("invalid_store")
                try:
                    self._limits = Limits(**decode_json(row[0]))
                except (TypeError, SerializationError, QueueError):
                    raise QueueError("invalid_store") from None
                if limits is not None and limits != self.limits:
                    raise QueueError("limits_mismatch")
                if version == 1:
                    # Rebuilding items can drop attached indexes and triggers.
                    # Only the original two-table schema is supported for upgrade.
                    if len(schema) != 2:
                        raise QueueError("unsupported_format")
                    # Copy BLOBs directly: migration must not reserialize evidence.
                    # DDL and the published version share this writer transaction.
                    db.execute("CREATE TABLE items_v2" + _ITEM_COLUMNS)
                    db.execute("INSERT INTO items_v2 SELECT id,sequence,record,state,attempts FROM items")
                    db.execute("DROP TABLE items")
                    db.execute("ALTER TABLE items_v2 RENAME TO items")
                    db.execute(f"PRAGMA user_version={_VERSION}")

    @property
    def limits(self) -> Limits:
        """The persisted budgets; a handle cannot reconfigure them in memory."""
        return self._limits

    @contextmanager
    def _transaction(self, *, write: bool = False):
        if self._closed:
            raise QueueError("closed")
        db = None
        try:
            db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except sqlite3.Error as error:
            code = "busy" if error.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) \
                else "storage_error"
            raise QueueError(code) from error
        finally:
            # Closing rolls back every exception path, including validation errors.
            if db is not None:
                db.close()

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> DurableQueue:
        if self._closed:
            raise QueueError("closed")
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    @staticmethod
    def _revision(db, expected: object = _UNSET) -> int:
        current = db.execute("SELECT revision FROM meta WHERE singleton=1").fetchone()
        if current is None or type(current[0]) is not int or not 0 <= current[0] <= _MAX_COUNTER:
            raise QueueError("invalid_store")
        if expected is not _UNSET:
            if type(expected) is not int or not 0 <= expected <= _MAX_COUNTER:
                raise QueueError("invalid_revision")
            if expected != current[0]:
                raise QueueError("stale_revision")
        return current[0]

    @staticmethod
    def _advance(db, revision: int) -> int:
        if revision == _MAX_COUNTER:
            raise QueueError("counter_exhausted")
        db.execute("UPDATE meta SET revision=? WHERE singleton=1", (revision + 1,))
        return revision + 1

    def _item(self, row) -> dict:
        if row is None:
            raise QueueError("missing_item")
        try:
            record = decode_json(row["record"], limits=JSONLimits(
                max_bytes=self.limits.max_record_bytes, max_depth=32))
            attempts = decode_json(row["attempts"], limits=JSONLimits(
                max_bytes=self._attempt_bytes, max_depth=40, max_values=20_000_000))
            if (type(record) is not dict or set(record) != {"id", "payload", "priority", "queued_at"}
                    or record["id"] != row["id"] or row["state"] not in _STATES
                    or type(attempts) is not list or len(attempts) > self.limits.max_attempts):
                raise QueueError("invalid_store")
            record["priority"] = _number(record["priority"])
            record["queued_at"] = _number(record["queued_at"])
            for attempt in attempts:
                for key in ("claimed_at", "expires_at", "updated_at"):
                    attempt[key] = _number(attempt[key])
                if attempt["reconciliation"] is not None:
                    attempt["reconciliation"]["at"] = _number(attempt["reconciliation"]["at"])
            return dict(record, sequence=row["sequence"], state=row["state"], attempts=attempts)
        except (SerializationError, KeyError, TypeError):
            raise QueueError("invalid_store") from None

    @property
    def _attempt_bytes(self) -> int:
        # Each attempt has at most two bounded evidence records and fixed metadata.
        return self.limits.max_attempts * (2 * self.limits.max_evidence_bytes + 4096)

    def _save(self, db, item: dict) -> None:
        attempts = []
        for original in item["attempts"]:
            attempt = dict(original)
            for key in ("claimed_at", "expires_at", "updated_at"):
                attempt[key] = _wire(attempt[key])
            if attempt["reconciliation"] is not None:
                attempt["reconciliation"] = dict(attempt["reconciliation"],
                                                 at=_wire(attempt["reconciliation"]["at"]))
            attempts.append(attempt)
        body = encode_json(attempts, limits=JSONLimits(
            max_bytes=self._attempt_bytes, max_depth=40, max_values=20_000_000))
        db.execute("UPDATE items SET state=?,attempts=? WHERE id=?",
                   (item["state"], body, item["id"]))

    def snapshot(self) -> Snapshot:
        with self._transaction() as db:
            revision = self._revision(db)
            items = tuple(self._item(row) for row in db.execute("SELECT * FROM items ORDER BY sequence"))
            return Snapshot(revision, items)

    def inspect(self, item_id: str) -> ItemSnapshot:
        """Read only the selected item and revision, without changing queue state."""
        item_id = _identifier(item_id)
        with self._transaction() as db:
            revision = self._revision(db)
            item = self._item(db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone())
            return ItemSnapshot(revision, item)

    def counts(self) -> QueueCounts:
        """Count all stored states without decoding bodies or evaluating leases."""
        with self._transaction() as db:
            revision = self._revision(db)
            counts = dict.fromkeys(_STATES, 0)
            for state, count in db.execute("SELECT state,count(*) FROM items GROUP BY state"):
                counts[state] = count
            return QueueCounts(revision, sum(counts.values()), counts)

    def query(self, *, state: str | None = None, offset: int = 0, limit: int = 50) -> QueuePage:
        """Browse stored state without recovering work or decoding unrelated bodies.

        Each call observes one revision. Restart pagination if revisions differ
        and the caller requires a consistent traversal.
        """
        if ((state is not None and (type(state) is not str or state not in _STATES))
                or type(offset) is not int or offset < 0
                or type(limit) is not int or not 1 <= limit <= 100):
            raise QueueError("invalid_selection")
        where = "" if state is None else " WHERE state=?"
        parameters = () if state is None else (state,)
        with self._transaction() as db:
            revision = self._revision(db)
            total = db.execute("SELECT count(*) FROM items" + where, parameters).fetchone()[0]
            # Do not bind arbitrarily large Python offsets to SQLite's int64.
            items = () if offset >= total else tuple(self._item(row) for row in db.execute(
                "SELECT * FROM items" + where + " ORDER BY sequence LIMIT ? OFFSET ?",
                (*parameters, limit, offset)))
            return QueuePage(revision, items, total, offset, limit)

    def enqueue(self, records: Iterable[Record], *, expected_revision: int) -> int:
        """Atomically admit an entire nonempty batch; identities remain reserved."""
        records = tuple(islice(records, self.limits.max_items + 1))
        if not records:
            raise QueueError("empty_batch")
        if len(records) > self.limits.max_items:
            raise QueueError("item_budget")
        prepared = []
        identities = set()
        payload_bytes = 0
        for record in records:
            if type(record) is not Record:
                raise QueueError("invalid_record")
            item_id = _identifier(record.id)
            if item_id in identities:
                raise QueueError("duplicate_identity")
            identities.add(item_id)
            body = _encode({"id": item_id, "payload": record.payload,
                            "priority": _wire(_exact(record.priority, nonnegative=False)),
                            "queued_at": _wire(_exact(record.queued_at))}, self.limits.max_record_bytes)
            payload_bytes += len(body)
            if payload_bytes > self.limits.max_payload_bytes:
                raise QueueError("payload_budget")
            prepared.append((item_id, body))
        with self._transaction(write=True) as db:
            revision = self._revision(db, expected_revision)
            count, size = db.execute("SELECT count(*),coalesce(sum(length(record)),0) FROM items").fetchone()
            if count + len(prepared) > self.limits.max_items:
                raise QueueError("item_budget")
            if size + payload_bytes > self.limits.max_payload_bytes:
                raise QueueError("payload_budget")
            if any(db.execute("SELECT 1 FROM items WHERE id=?", (item_id,)).fetchone()
                   for item_id, _ in prepared):
                raise QueueError("duplicate_identity")
            sequence = db.execute("SELECT next_sequence FROM meta WHERE singleton=1").fetchone()[0]
            if sequence > _MAX_COUNTER - len(prepared):
                raise QueueError("counter_exhausted")
            db.executemany("INSERT INTO items VALUES(?,?,?,'queued',?)",
                           ((item_id, sequence + offset, body, b"[]")
                            for offset, (item_id, body) in enumerate(prepared)))
            db.execute("UPDATE meta SET next_sequence=? WHERE singleton=1", (sequence + len(prepared),))
            return self._advance(db, revision)

    def reprioritize(self, item_id: str, *, priority: int | Fraction,
                     expected_revision: int) -> int:
        """Correct ordering inputs only for queued work with no prior attempt."""
        item_id = _identifier(item_id)
        priority = _exact(priority, nonnegative=False)
        with self._transaction(write=True) as db:
            revision = self._revision(db, expected_revision)
            row = db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
            item = self._item(row)
            if item["state"] != "queued" or item["attempts"]:
                raise QueueError("item_not_editable")
            if priority == item["priority"]:
                return revision
            body = _encode({"id": item_id, "payload": item["payload"],
                            "priority": _wire(priority), "queued_at": _wire(item["queued_at"])},
                           self.limits.max_record_bytes)
            size = db.execute("SELECT coalesce(sum(length(record)),0) FROM items").fetchone()[0]
            if size - len(row["record"]) + len(body) > self.limits.max_payload_bytes:
                raise QueueError("payload_budget")
            db.execute("UPDATE items SET record=? WHERE id=?", (body, item_id))
            return self._advance(db, revision)

    def cancel(self, item_id: str, *, expected_revision: int) -> int:
        """Withdraw retained work only before its first claim; release no capacity."""
        item_id = _identifier(item_id)
        with self._transaction(write=True) as db:
            revision = self._revision(db, expected_revision)
            item = self._item(db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone())
            if item["attempts"] or item["state"] not in {"queued", "cancelled"}:
                raise QueueError("item_not_editable")
            if item["state"] == "cancelled":
                return revision
            db.execute("UPDATE items SET state='cancelled' WHERE id=?", (item_id,))
            return self._advance(db, revision)

    def _expiry(self, now: Fraction, lease_seconds: int | Fraction) -> Fraction:
        duration = _exact(lease_seconds)
        if not 0 < duration <= self.limits.max_lease_seconds:
            raise QueueError("invalid_lease")
        return _exact(now + duration)

    def claim(self, *, expected_revision: int, claimant: str, now: int | Fraction,
              lease_seconds: int | Fraction, batch_size: int = 1,
              policy: Policy | None = None) -> Claims:
        """Order and claim currently queued items in one local transaction."""
        claimant = _identifier(claimant)
        now = _exact(now)
        expiry = self._expiry(now, lease_seconds)
        if type(batch_size) is not int or not 1 <= batch_size <= self.limits.max_items:
            raise QueueError("invalid_batch_size")
        policy = Policy(max_items=self.limits.max_items) if policy is None else policy
        with self._transaction(write=True) as db:
            revision = self._revision(db, expected_revision)
            items = tuple(self._item(row) for row in db.execute("SELECT * FROM items ORDER BY sequence"))
            try:
                ids = plan("batch", order((Item(item["id"], item["priority"], item["queued_at"],
                    item["sequence"], item["state"] == "queued") for item in items), now, policy), batch_size)
            except ValueError as error:
                raise QueueError("invalid_policy") from error
            selected = {item["id"]: item for item in items}
            claimed = []
            for item_id in ids:
                item = selected[item_id]
                if item["attempts"] and now < item["attempts"][-1]["reconciliation"]["at"]:
                    raise QueueError("clock_regression")
                if len(item["attempts"]) >= self.limits.max_attempts:
                    raise QueueError("attempt_budget")
                item["state"] = "leased"
                item["attempts"].append({"token": uuid.uuid4().hex, "claimant": claimant,
                    "claimed_at": now, "expires_at": expiry, "updated_at": now,
                    "state": "leased", "evidence": None, "reconciliation": None})
                self._save(db, item)
                claimed.append(item)
            return Claims(self._advance(db, revision) if claimed else revision, tuple(claimed))

    def _current_attempt(self, db, item_id: str, token: str, now: Fraction) -> tuple[dict, dict]:
        item = self._item(db.execute("SELECT * FROM items WHERE id=?", (_identifier(item_id),)).fetchone())
        if item["state"] != "leased" or not item["attempts"] or item["attempts"][-1]["token"] != token:
            raise QueueError("lease_conflict")
        attempt = item["attempts"][-1]
        if now < attempt["updated_at"]:
            raise QueueError("clock_regression")
        return item, attempt

    def renew(self, item_id: str, *, expected_revision: int, token: str,
              now: int | Fraction, lease_seconds: int | Fraction) -> int:
        now = _exact(now)
        expiry = self._expiry(now, lease_seconds)
        with self._transaction(write=True) as db:
            revision = self._revision(db, expected_revision)
            item, attempt = self._current_attempt(db, item_id, token, now)
            if now >= attempt["expires_at"]:
                raise QueueError("lease_expired")
            if expiry <= attempt["expires_at"]:
                raise QueueError("invalid_lease")
            attempt.update(expires_at=expiry, updated_at=now)
            self._save(db, item)
            return self._advance(db, revision)

    def _evidence(self, evidence: dict) -> dict:
        if type(evidence) is not dict or not evidence:
            raise QueueError("invalid_evidence")
        return decode_json(_encode(evidence, self.limits.max_evidence_bytes), limits=JSONLimits(
            max_bytes=self.limits.max_evidence_bytes, max_depth=32))

    def settle(self, item_id: str, *, expected_revision: int, token: str,
               outcome: str, evidence: dict, now: int | Fraction) -> int:
        """Publish observed completion, failure or uncertainty for a lease."""
        if type(outcome) is not str or outcome not in {"completed", "failed", "unknown"}:
            raise QueueError("invalid_outcome")
        now, evidence = _exact(now), self._evidence(evidence)
        with self._transaction(write=True) as db:
            revision = self._revision(db, expected_revision)
            item, attempt = self._current_attempt(db, item_id, token, now)
            if now >= attempt["expires_at"] and outcome != "unknown":
                raise QueueError("lease_expired")
            item["state"] = outcome
            attempt.update(state=outcome, evidence=evidence, updated_at=now)
            self._save(db, item)
            return self._advance(db, revision)

    def recovery(self, *, now: int | Fraction) -> RecoverySnapshot:
        """Expose possible effects without changing leases or invoking callbacks."""
        now = _exact(now)
        snapshot = self.snapshot()
        unresolved = []
        for item in snapshot.items:
            if item["state"] not in {"leased", "unknown"}:
                continue
            attempt = item["attempts"][-1]
            if now < attempt["updated_at"]:
                raise QueueError("clock_regression")
            expired = now >= attempt["expires_at"]
            unresolved.append({"item": item, "status": "unknown",
                "reason": "outcome_unknown" if item["state"] == "unknown" else
                          "lease_expired" if expired else "lease_unsettled",
                "reconcilable": item["state"] == "unknown" or expired})
        return RecoverySnapshot(snapshot.revision, tuple(unresolved))

    def reconcile(self, item_id: str, *, expected_revision: int, resolution: str,
                  evidence: dict, now: int | Fraction) -> int:
        """Explicitly resolve uncertainty or permit a subsequent new attempt.

        Evidence must establish the caller's chosen resolution, including remote
        quiescence before retry. The store cannot verify external consequences.
        """
        if type(resolution) is not str or resolution not in {"retry", "completed", "failed"}:
            raise QueueError("invalid_resolution")
        now, evidence = _exact(now), self._evidence(evidence)
        with self._transaction(write=True) as db:
            revision = self._revision(db, expected_revision)
            item = self._item(db.execute("SELECT * FROM items WHERE id=?", (_identifier(item_id),)).fetchone())
            if item["state"] not in {"leased", "unknown", "failed"}:
                raise QueueError("reconciliation_required")
            attempt = item["attempts"][-1]
            if now < attempt["updated_at"]:
                raise QueueError("clock_regression")
            if item["state"] == "leased" and now < attempt["expires_at"]:
                raise QueueError("lease_active")
            if item["state"] == "failed" and resolution != "retry":
                raise QueueError("invalid_resolution")
            if resolution == "retry" and len(item["attempts"]) >= self.limits.max_attempts:
                raise QueueError("attempt_budget")
            if attempt["reconciliation"] is not None:
                raise QueueError("reconciliation_required")
            attempt["reconciliation"] = {"resolution": resolution, "at": now, "evidence": evidence}
            item["state"] = "queued" if resolution == "retry" else resolution
            self._save(db, item)
            return self._advance(db, revision)
