"""Bounded undo/redo for detached graph snapshots.

``EditHistory`` only stores presentation state.  It returns snapshots for the
editor to apply; it has no callback, command, process, or runtime integration
that could replay an operation or reverse an external effect.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TypeAlias

from plaina.serialization import Limits, SerializationError, decode_json, encode_json


JSONValue: TypeAlias = None | bool | int | float | str | list["JSONValue"] | dict[str, "JSONValue"]

# Bound both retained edit count and each snapshot's serialized payload.
SNAPSHOT_LIMITS = Limits(max_bytes=1_048_576, max_depth=64, max_values=100_000)
DEFAULT_MAX_EDITS = 100
MAX_LABEL_BYTES = 256


class _Unset:
    pass


_UNSET = _Unset()


class EditHistoryError(ValueError):
    """A snapshot or history operation was rejected."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Edit:
    """One atomic presentation transition, with detached snapshots."""

    before: JSONValue
    after: JSONValue
    label: str | None = None


def _detach(value: object) -> JSONValue:
    """Validate a JSON value and return a fresh copy with no user references."""
    try:
        return decode_json(encode_json(value, limits=SNAPSHOT_LIMITS), limits=SNAPSHOT_LIMITS)
    except SerializationError as error:
        raise EditHistoryError(error.code) from None


def _same(left: JSONValue, right: JSONValue) -> bool:
    # Python equality aliases True with 1, including inside lists and mappings.
    # Retain scalar types while ignoring object key insertion order.
    if type(left) is not type(right):
        return False
    if type(left) is dict:
        return left.keys() == right.keys() and all(_same(left[key], right[key]) for key in left)
    if type(left) is list:
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    return left == right


def _validate_label(label: object) -> None:
    if label is None:
        return
    if type(label) is not str:
        raise EditHistoryError("invalid_label")
    try:
        if len(label) > MAX_LABEL_BYTES or len(label.encode("utf-8")) > MAX_LABEL_BYTES:
            raise EditHistoryError("invalid_label")
    except UnicodeEncodeError:
        raise EditHistoryError("invalid_label") from None


class EditHistory:
    """A bounded, local undo/redo history over JSON-compatible snapshots.

    The optional ``initial`` snapshot establishes the editor's current state.
    If it is omitted, the ``before`` value of the first :meth:`record` call is
    used as the initial state.  ``max_edits`` limits retained transitions; when
    it is reached, the oldest undo step is discarded.
    """

    def __init__(self, initial: object = _UNSET, *, max_edits: int = DEFAULT_MAX_EDITS) -> None:
        if type(max_edits) is not int or max_edits < 1:
            raise EditHistoryError("invalid_max_edits")
        self._max_edits = max_edits
        self._edits: list[Edit] = []
        self._cursor = 0
        self._current: JSONValue | _Unset = _UNSET
        self._group_start: JSONValue | _Unset = _UNSET
        self._group_label: str | None = None
        if initial is not _UNSET:
            self._current = _detach(initial)

    @property
    def max_edits(self) -> int:
        return self._max_edits

    @property
    def has_current(self) -> bool:
        """Whether an initial or recorded snapshot exists, including JSON null."""
        return self._current is not _UNSET

    @property
    def current(self) -> JSONValue | None:
        """Return a detached copy of the current snapshot, or ``None`` empty."""
        if self._current is _UNSET:
            return None
        return _detach(self._current)

    @property
    def can_undo(self) -> bool:
        return self._cursor > 0

    @property
    def can_redo(self) -> bool:
        return self._cursor < len(self._edits)

    @property
    def undo_count(self) -> int:
        return self._cursor

    @property
    def redo_count(self) -> int:
        return len(self._edits) - self._cursor

    @property
    def edits(self) -> tuple[Edit, ...]:
        """Detached retained edits, useful for an inspector or test oracle."""
        return tuple(Edit(_detach(edit.before), _detach(edit.after), edit.label)
                     for edit in self._edits)

    def __len__(self) -> int:
        return len(self._edits)

    def __iter__(self) -> Iterator[Edit]:
        return iter(self.edits)

    def _require_not_grouped(self) -> None:
        if self._group_start is not _UNSET:
            raise EditHistoryError("group_active")

    def _establish_before(self, before: JSONValue) -> None:
        if self._current is _UNSET:
            self._current = before
        elif not _same(self._current, before):
            raise EditHistoryError("stale_before")

    def record(self, before: object, after: object, *, label: str | None = None) -> bool:
        """Record one edit and return whether it created a history entry.

        ``before`` must equal the history's current state.  A no-op is accepted
        as an observed edit but is coalesced and returns ``False``. A changed
        edit after undo discards the redo branch. During a group, the result
        indicates a changed preview; only ``end_group`` creates an entry.
        """
        _validate_label(label)
        before_copy = _detach(before)
        after_copy = _detach(after)
        if self._group_start is not _UNSET:
            self._establish_before(before_copy)
            if self._group_label is None:
                self._group_label = label
            changed = not _same(self._current, after_copy)
            self._current = after_copy
            return changed
        self._establish_before(before_copy)
        return self._record_edit(before_copy, after_copy, label)

    def _record_edit(self, before: JSONValue, after: JSONValue, label: str | None) -> bool:
        """Publish already validated, privately owned snapshots as one transition."""
        self._current = after
        if _same(before, after):
            return False
        if self._cursor < len(self._edits):
            del self._edits[self._cursor:]
        self._edits.append(Edit(before, after, label))
        self._cursor = len(self._edits)
        if len(self._edits) > self._max_edits:
            excess = len(self._edits) - self._max_edits
            del self._edits[:excess]
            self._cursor -= excess
        return True

    def undo(self) -> JSONValue | None:
        """Move to the previous snapshot and return it; return ``None`` at the start."""
        self._require_not_grouped()
        if not self.can_undo:
            return None
        self._cursor -= 1
        self._current = self._edits[self._cursor].before
        return self.current

    def redo(self) -> JSONValue | None:
        """Move to the next snapshot and return it; return ``None`` at the end."""
        self._require_not_grouped()
        if not self.can_redo:
            return None
        self._current = self._edits[self._cursor].after
        self._cursor += 1
        return self.current

    def begin_group(self, before: object = _UNSET, *, label: str | None = None) -> None:
        """Start an explicit group, such as the successive positions of a drag."""
        if self._group_start is not _UNSET:
            raise EditHistoryError("group_active")
        _validate_label(label)
        if before is not _UNSET:
            before_copy = _detach(before)
            self._establish_before(before_copy)
        elif self._current is _UNSET:
            raise EditHistoryError("missing_initial")
        self._group_start = self._current
        self._group_label = label

    def update_group(self, snapshot: object) -> bool:
        """Set the current grouped snapshot; return whether it changed."""
        if self._group_start is _UNSET:
            raise EditHistoryError("no_group")
        value = _detach(snapshot)
        changed = not _same(self._current, value)
        self._current = value
        return changed

    def end_group(self, after: object = _UNSET, *, label: str | None = None) -> bool:
        """Commit a group as one edit, optionally supplying its final snapshot."""
        if self._group_start is _UNSET:
            raise EditHistoryError("no_group")
        start = self._group_start
        try:
            _validate_label(label)
            final = self._current if after is _UNSET else _detach(after)
            chosen_label = label if label is not None else self._group_label
            return self._record_edit(start, final, chosen_label)
        except Exception:
            self._current = start
            raise
        finally:
            self._group_start = _UNSET
            self._group_label = None

    @contextmanager
    def group(self, before: object = _UNSET, *, label: str | None = None) -> Iterator[EditHistory]:
        """Context manager committing all :meth:`update_group` calls as one edit."""
        self.begin_group(before, label=label)
        try:
            yield self
        except BaseException:
            self.cancel_group()
            raise
        else:
            self.end_group()

    def cancel_group(self) -> JSONValue | None:
        """Discard an active group and restore its starting snapshot."""
        if self._group_start is _UNSET:
            raise EditHistoryError("no_group")
        self._current = self._group_start
        self._group_start = _UNSET
        self._group_label = None
        return self.current


GraphEditHistory = EditHistory


__all__ = ["Edit", "EditHistory", "EditHistoryError", "GraphEditHistory", "SNAPSHOT_LIMITS"]
