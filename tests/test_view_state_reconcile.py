"""Read-only reconciliation of presentation publications with lost acknowledgements."""

import json

import pytest

from plaina.view_state import ViewStateError, ViewStateStore


def state(tab="page-notes"):
    return {
        "tabs": [tab], "active_tab": tab, "selected_node": None,
        "viewport": {"x": 0, "y": 0, "zoom": 1}, "panels": {},
    }


def test_reconcile_after_unknown_publication(tmp_path, capsys):
    path = tmp_path / "view.json"
    store = ViewStateStore(path)
    proposal = state()

    absent = store.reconcile(proposal, expected_revision=None)
    assert absent.status == "absent"
    assert absent.snapshot.revision is None

    published = store.save(proposal, expected_revision=None)
    applied = ViewStateStore(path).reconcile(proposal, expected_revision=None)
    assert applied.status == "applied"
    assert applied.snapshot == published
    assert json.loads(path.read_text(encoding="utf-8"))["revision"] == published.revision

    competitor = store.save(state("page-competitor"), expected_revision=published.revision)
    conflict = ViewStateStore(path).reconcile(
        state("page-files"), expected_revision=published.revision)
    assert conflict.status == "conflict"
    assert conflict.snapshot == competitor
    assert conflict.snapshot.state == state("page-competitor")

    with capsys.disabled():
        print("applied=match conflict=conflict absent=absent")


def test_reconcile_is_read_only_and_survives_restart(tmp_path):
    path = tmp_path / "view.json"
    store = ViewStateStore(path)
    before = store.save(state(), expected_revision=None)
    proposal = state("page-files")
    path_bytes = path.read_bytes()

    absent = ViewStateStore(path).reconcile(proposal, expected_revision=before.revision)
    assert absent.status == "absent"
    assert absent.snapshot == before
    assert path.read_bytes() == path_bytes
    assert ViewStateStore(path).load() == before


def test_reconcile_reports_competing_writer_and_leaves_its_bytes_unchanged(tmp_path):
    path = tmp_path / "view.json"
    first_writer = ViewStateStore(path)
    second_writer = ViewStateStore(path)
    initial = first_writer.save(state(), expected_revision=None)
    winner = second_writer.save(state("page-winner"), expected_revision=initial.revision)
    committed_bytes = path.read_bytes()

    reconciliation = first_writer.reconcile(
        state("page-loser"), expected_revision=initial.revision)

    assert reconciliation.status == "conflict"
    assert reconciliation.snapshot == winner
    assert path.read_bytes() == committed_bytes


@pytest.mark.parametrize("proposal", [None, [], {"tabs": []}, {"tabs": ["x"]}])
def test_reconcile_rejects_malformed_proposal_without_disk_effects(tmp_path, proposal):
    path = tmp_path / "view.json"
    saved = ViewStateStore(path).save(state(), expected_revision=None)
    before = path.read_bytes()

    with pytest.raises(ViewStateError) as caught:
        ViewStateStore(path).reconcile(proposal, expected_revision=saved.revision)

    assert caught.value.code == "invalid_state"
    assert path.read_bytes() == before


def test_reconcile_rejects_stale_revision_shape_and_surfaces_malformed_file(tmp_path):
    path = tmp_path / "view.json"
    store = ViewStateStore(path)
    with pytest.raises(ViewStateError) as caught:
        store.reconcile(state(), expected_revision="stale")
    assert caught.value.code == "invalid_revision"
    assert not path.exists()

    path.write_bytes(b"not-json")
    with pytest.raises(ViewStateError) as caught:
        store.reconcile(state(), expected_revision=None)
    assert caught.value.code == "corrupt"
    assert path.read_bytes() == b"not-json"