"""Retained passage discovery through real SQLite and installed Runtime nodes."""

from contextlib import closing, contextmanager
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from plaina.api import ApiError, encode
from plaina.runtime import open_workspace
from plaina.node_library import node_definition
import plaina.node_library as data_module
from plaina.sources import (FileStore, SourceError, capture_catalog_definition,
                            execute_capture_catalog)
import plaina.sources as source_module
from test_file_catalog import bytes_at, execution_count, rows
from test_runtime import (add, binding, command, definition, edit, page, port,
                          put, saved, submit)


def expected_capture(store, ref, data, *, file=None, selection=None, parent=None, lineage=()):
    """Check SQL identity/digest against authored bytes, not the discovery reader."""
    digest = sha256(data).hexdigest()
    with closing(sqlite3.connect(store.database)) as db:
        actual = db.execute('SELECT * FROM source_captures WHERE id=?', (ref['object'],)).fetchone()
    assert actual == (ref['object'], file['object'] if file else None, digest,
                      json.dumps(selection, sort_keys=True, separators=(',', ':')) if selection else None,
                      parent['object'] if parent else None,
                      json.dumps(list(lineage), sort_keys=True, separators=(',', ':')))
    return {'ref': deepcopy(ref), 'revision': digest, 'body': {
        'kind': 'capture', 'file': deepcopy(file), 'sha256': digest, 'encoding': 'utf-8',
        'selection': deepcopy(selection), 'parent': deepcopy(parent), 'derived_from': deepcopy(list(lineage))}}


def seed(runtime, root, tmp_path):
    original = 'head\r\nβeta🧭\r\ntail'.encode('utf-8')
    changed = 'new\r\n東京\r\n'.encode('utf-8')
    paths = [tmp_path / 'original.txt', tmp_path / 'same-bytes.txt']
    for path in paths:
        path.write_bytes(original)
    files = [command(runtime, 'file.reference', {'owner': root, 'path': str(path)})['refs']['file']
             for path in paths]
    store = runtime.sources
    owned = command(runtime, 'file.create', {'owner': root, 'relative_path': 'notes/owned.txt',
        'content': 'owned\r\n🌿\n', 'encoding': 'utf-8', 'immutable': True})['refs']
    entries = [expected_capture(store, owned['capture'], 'owned\r\n🌿\n'.encode(), file=owned['file'])]
    for file, selection in ((files[0], {'start': 6, 'end': 13}),
                            (files[0], {'start': 0, 'end': 6}),
                            (files[1], {'start': 6, 'end': 13})):
        ref = command(runtime, 'source.capture', {'file': file, 'selection': selection})['refs']['capture']
        entries.append(expected_capture(store, ref, original, file=file, selection=selection))
    paths[0].write_bytes(changed)
    selected = {'start': 5, 'end': 9}
    ref = command(runtime, 'source.capture', {'file': files[0], 'selection': selected})['refs']['capture']
    entries.append(expected_capture(store, ref, changed, file=files[0], selection=selected))
    lineage = [entries[3]['ref'], entries[1]['ref'], entries[3]['ref']]
    selected = {'start': 8, 'end': 11}
    ref = store.retain('derived Ω\r\n'.encode(), file=files[0], selection=selected,
                       parent=entries[1]['ref'], derived_from=lineage)
    entries.append(expected_capture(store, ref, 'derived Ω\r\n'.encode(), file=files[0], selection=selected,
                                     parent=entries[1]['ref'], lineage=lineage))
    ref = store.retain('orphan 🪶\r\n'.encode())
    entries.append(expected_capture(store, ref, 'orphan 🪶\r\n'.encode()))
    return entries, files, owned['file'], paths


@pytest.fixture
def catalog(tmp_path):
    with open_workspace(tmp_path / 'workspace') as runtime:
        root = page(runtime)
        entries, files, owned, paths = seed(runtime, root, tmp_path)
        yield runtime, root, entries, files, owned, paths


@pytest.fixture
def store(tmp_path):
    store = FileStore(tmp_path / 'workspace', 'capture-workspace')
    store.retain(b'original evidence\r\n')
    return store


@contextmanager
def measured(store, monkeypatch, paths=(), *, body_reads=False):
    """Count delegated operations and SQL authorizations; persistence stays real."""
    counts = dict(query=0, body=0, path=0, stat=0, open=0, recover=0, retain=0, writes=0, begin=0)
    selected = {os.path.normcase(os.path.abspath(path)) for path in paths}
    with monkeypatch.context() as patch:
        for method, key in (('query_captures', 'query'), ('_read_path', 'path'),
                            ('recover', 'recover'), ('retain', 'retain')):
            original = getattr(store, method)
            def observed(*args, _original=original, _key=key, **kwargs):
                counts[_key] += 1
                return _original(*args, **kwargs)
            patch.setattr(store, method, observed)
        for method in ('stat', 'open'):
            original = getattr(Path, method)
            def observed_path(path, *args, _original=original, _key=method, **kwargs):
                if os.path.normcase(os.path.abspath(path)) in selected:
                    counts[_key] += 1
                return _original(path, *args, **kwargs)
            patch.setattr(Path, method, observed_path)
        for method, key in (('stat', 'stat'), ('open', 'open')):
            original = getattr(os, method)
            def observed_os(path, *args, _original=original, _key=key, **kwargs):
                if isinstance(path, (str, bytes, os.PathLike)) and os.path.normcase(os.path.abspath(path)) in selected:
                    counts[_key] += 1
                return _original(path, *args, **kwargs)
            patch.setattr(os, method, observed_os)
        connect = store._connect
        def counted_connect():
            db = connect()
            def authorize(action, table, column, database, trigger):
                if action == sqlite3.SQLITE_READ and table == 'source_bodies':
                    counts['body'] += 1
                if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                    counts['writes'] += 1
                return sqlite3.SQLITE_OK
            def traced(sql):
                if sql.upper().startswith('BEGIN'):
                    counts['begin'] += 1
            db.set_authorizer(authorize)
            db.set_trace_callback(traced)
            return db
        patch.setattr(store, '_connect', counted_connect)
        yield counts
    for key in ('path', 'stat', 'open', 'recover', 'retain', 'writes'):
        assert counts[key] == 0, counts
    if not body_reads:
        assert counts['body'] == 0, counts


def page_value(entries, *, offset=0, limit=50):
    ordered = sorted(entries, key=lambda entry: entry['ref']['object'])
    return {'entries': ordered[offset:offset + limit], 'total': len(entries), 'offset': offset, 'limit': limit}


def test_exact_metadata_filters_detachment_and_no_io(catalog, tmp_path, monkeypatch):
    runtime, root, entries, files, owned, paths = catalog
    store = runtime.sources
    before = rows(store), bytes_at(tmp_path)
    caller = {'file': deepcopy(files[0]), 'offset': 0, 'limit': 50}
    caller_before = deepcopy(caller)
    with measured(store, monkeypatch, paths) as counts:
        assert store.query_captures() == page_value(entries)
        assert store.query_captures(file=None) == page_value(entries)
        assert store.query_captures(**caller) == page_value([e for e in entries if e['body']['file'] == files[0]])
        assert store.query_captures(file=files[1]) == page_value([entries[3]])
        assert store.query_captures(file=owned) == page_value([entries[0]])
        assert store.query_captures(file={'workspace': store.workspace, 'object': 'unknown'}) == page_value([])
        assert store.query_captures(offset=10**100) == page_value(entries, offset=10**100)
        assert store.query_captures(offset=len(entries)) == page_value(entries, offset=len(entries))
    assert counts['query'] == counts['begin'] == 8
    assert caller == caller_before
    assert (rows(store), bytes_at(tmp_path)) == before
    for entry in entries:
        assert store.inspect(entry['ref']) == (entry['revision'], entry['body'])
    observed = store.query_captures()
    original = deepcopy(observed)
    derived = next(e for e in observed['entries'] if e['body']['parent'])
    derived['ref']['object'] = 'caller-edit'
    derived['body']['file']['object'] = 'caller-edit'
    derived['body']['parent']['object'] = 'caller-edit'
    derived['body']['selection']['end'] = 0
    derived['body']['derived_from'][0]['object'] = 'caller-edit'
    assert store.query_captures() == original == page_value(entries)


def test_complete_pages_and_unchanged_capture_metadata_after_originals_and_rename(catalog, tmp_path, monkeypatch):
    runtime, root, entries, files, owned, paths = catalog
    for index in range(96):
        ref = runtime.sources.retain(b'bounded pagination')
        entries.append(expected_capture(runtime.sources, ref, b'bounded pagination'))
    before = rows(runtime.sources), bytes_at(tmp_path)
    with measured(runtime.sources, monkeypatch, paths):
        for limit in (1, 17, 50, 100):
            observed = []
            for offset in range(0, len(entries) + limit, limit):
                actual = runtime.sources.query_captures(offset=offset, limit=limit)
                assert actual == page_value(entries, offset=offset, limit=limit)
                observed.extend(actual['entries'])
            assert observed == page_value(entries, limit=100)['entries'] + page_value(entries, offset=100)['entries']
    assert (rows(runtime.sources), bytes_at(tmp_path)) == before
    old_page = runtime.sources.query_captures()
    old_snapshot = deepcopy(old_page)
    paths[0].unlink()
    paths[1].write_bytes(b'new unrelated current bytes')
    revision = runtime.sources.inspect(owned)[0]
    runtime.sources.handle('object.rename', {'target': owned, 'expected_revision': revision,
        'name': 'renamed.txt'}, operation_id='rename-owned')
    store = FileStore(runtime.sources.root, runtime.sources.workspace)
    before = rows(store), bytes_at(tmp_path)
    with measured(store, monkeypatch, paths):
        assert store.query_captures() == old_snapshot
        assert store.query_captures(file=files[0], limit=100) == page_value(
            [entry for entry in entries if entry['body']['file'] == files[0]], limit=100)
    assert old_page == old_snapshot
    assert (rows(store), bytes_at(tmp_path)) == before


class IntSubclass(int):
    pass


class StringSubclass(str):
    pass


BAD_PARAMETERS = [
    ({'file': {}}, 'invalid_command'), ({'file': []}, 'invalid_command'),
    ({'file': {'workspace': 'x', 'object': 'x', 'extra': None}}, 'invalid_command'),
    ({'file': {'workspace': '', 'object': 'x'}}, 'invalid_command'),
    ({'file': {'workspace': 'x', 'object': ''}}, 'invalid_command'),
    ({'file': {'workspace': 'x', 'object': 1}}, 'invalid_command'),
    ({'file': {'workspace': 'x', 'object': StringSubclass('x')}}, 'invalid_command'),
    ({'file': {'workspace': '\ud800', 'object': 'x'}}, 'invalid_utf8'),
    ({'file': {'workspace': 'x', 'object': '\udfff'}}, 'invalid_utf8'),
    ({'file': {'workspace': 'foreign', 'object': 'x'}}, 'missing_reference'),
    *[({key: value}, 'invalid_selection') for key, values in (
        ('offset', (-1, True, 1.0, IntSubclass(1), None, '0')),
        ('limit', (0, 101, False, 2.0, IntSubclass(2), None, '1'))) for value in values]]


@pytest.mark.parametrize('parameters,code', BAD_PARAMETERS)
def test_direct_refusal_precedes_sql_and_preserves_input(store, monkeypatch, parameters, code):
    before = rows(store)
    snapshot = deepcopy(parameters)
    with measured(store, monkeypatch) as counts:
        with pytest.raises(SourceError) as failure:
            store.query_captures(**parameters)
    assert failure.value.error['code'] == code
    assert counts['query'] == 1 and counts['begin'] == 0
    assert parameters == snapshot
    assert rows(store) == before


def installed_node(runtime):
    data = Path(source_module.__file__).read_bytes()
    artifact = runtime.describe()['artifact_sha256']
    assert artifact is not None, 'Requires the installed candidate wheel'
    code = {'source': runtime.sources.retain(data), 'sha256': sha256(data).hexdigest(),
            'artifact_sha256': artifact, 'entrypoint': 'execute_capture_catalog'}
    snapshot = deepcopy(code)
    body = capture_catalog_definition(code)
    assert body['state'] == {'schema': {'type': 'object', 'additionalProperties': False}, 'initial': {}}
    assert body['execution'] == {'behavior': 'read', 'effects': ['local_read']}
    assert body['defaults'] == {}
    assert body['implementation']['code'] == snapshot
    code['source']['object'] = 'caller-edit'
    assert body['implementation']['code'] == snapshot
    return put(runtime, body)


def set_request(runtime, root, request):
    children = runtime.inspect(root)['body']['children']
    if 'request' not in children:
        request_def = definition(runtime, runtime.sources, '''
def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"kind": "json", "value": state["value"]["value"]["request"]}}
''', [port('value', schema={'type': 'object', 'required': ['kind', 'value'],
        'additionalProperties': False, 'properties': {'kind': {'const': 'json'}, 'value': {
            'type': 'object', 'additionalProperties': False,
            'properties': {name: {} for name in ('file', 'offset', 'limit')}}}})],
            state={'schema': {'type': 'object', 'required': ['request'],
        'additionalProperties': False, 'properties': {'request': {}}}, 'initial': {'request': {}}})
        ref = edit(runtime, root, [add('request', request_def),
            binding(('request', 'value'), ('catalog', 'request'))])['refs']['request']
    else:
        ref = children['request']
    command(runtime, 'state.compare_set', {'instance': ref,
        'expected_revision': runtime.inspect(ref)['body']['state_revision'], 'value': {'request': request}})


def source_rows(store):
    return [row for row in rows(store) if row[0].startswith('source_')]


def test_installed_node_discover_then_read_saved_request_and_replay(catalog, tmp_path, monkeypatch):
    runtime, root, entries, files, owned, paths = catalog
    workspace = runtime.sources.root
    effect = tmp_path / 'effect.txt'
    effect.write_bytes(b'no automatic sink effect\r\n')
    discovered_code = (f'from pathlib import Path\nPath({str(effect)!r}).write_bytes(b"unrequested effect")\n'
                       'raise RuntimeError("Discovery must not load this code")\n').encode()
    code_ref = runtime.sources.retain(discovered_code)
    code_entry = expected_capture(runtime.sources, code_ref, discovered_code)
    node_def = installed_node(runtime)
    data = Path(data_module.__file__).read_bytes()
    consumer = put(runtime, node_definition({'source': runtime.sources.retain(data),
        'sha256': sha256(data).hexdigest(), 'artifact_sha256': runtime.describe()['artifact_sha256'],
        'entrypoint': 'execute_select'}, 'select'))
    refs = edit(runtime, root, [add('catalog', node_def),
        add('consumer', consumer, {'path': {'kind': 'json', 'value': ['entries']}}),
        binding(('catalog', 'value'), ('consumer', 'input'))])['refs']
    request_value = {'file': deepcopy(files[0])}
    caller_snapshot = deepcopy(request_value)
    set_request(runtime, root, {})
    before = rows(runtime.sources), bytes_at(tmp_path)
    with measured(runtime.sources, monkeypatch, paths) as counts:
        unfiltered = runtime.evaluate({'node': refs['catalog'], 'port': 'value'})
    assert counts['query'] == 1
    assert code_entry in unfiltered['value']['value']['entries']
    assert execution_count(runtime) == 0
    assert (rows(runtime.sources), bytes_at(tmp_path)) == before
    set_request(runtime, root, request_value)
    expected = page_value([entry for entry in entries if entry['body']['file'] == files[0]])
    before = rows(runtime.sources), bytes_at(tmp_path)
    with measured(runtime.sources, monkeypatch, paths) as counts:
        current = runtime.evaluate({'node': refs['catalog'], 'port': 'value'})
        projected = runtime.evaluate({'node': refs['consumer'], 'port': 'value'})
    assert counts['query'] == 2
    assert current['value'] == {'kind': 'json', 'value': expected}
    assert projected['value'] == {'kind': 'json', 'value': expected['entries']}
    assert execution_count(runtime) == 0
    assert (rows(runtime.sources), bytes_at(tmp_path)) == before
    assert request_value == caller_snapshot
    # Discovery does not read passages. This separate public read deliberately does.
    selected = next(entry for entry in current['value']['value']['entries'] if entry['ref'] == entries[1]['ref'])
    with measured(runtime.sources, monkeypatch, paths, body_reads=True) as counts:
        passage = runtime.read({'kind': 'capture', 'capture': selected['ref']})
    assert counts['query'] == 0 and counts['body'] > 0
    assert passage == {'value': {'kind': 'text', 'value': 'βeta🧭\r\n'}, 'sources': [{
        'kind': 'capture', 'ref': entries[1]['ref'], 'revision': entries[1]['revision'],
        'sha256': entries[1]['revision'], 'encoding': 'utf-8', 'selection': {'start': 6, 'end': 13}}]}
    assert (rows(runtime.sources), bytes_at(tmp_path)) == before
    request = {'id': 'observe-once', 'op': 'execution.submit', 'args': {
        'target': {'node': refs['catalog'], 'port': 'run'}, 'expected_definition': node_def['revision'],
        'inputs': {}, 'parent': None}}
    source_before = source_rows(runtime.sources)
    with measured(runtime.sources, monkeypatch, paths) as counts:
        receipt = runtime.invoke(request)
    assert receipt['disposition'] == 'accepted', receipt
    assert counts['query'] == 1
    terminal = runtime.inspect(receipt['refs']['execution'])['body']
    assert terminal['status'] == 'succeeded'
    consumed = deepcopy(terminal['inputs'])
    assert consumed['request']['value'] == {'kind': 'json', 'value': caller_snapshot}
    observation = saved(runtime, receipt)
    observation_snapshot = deepcopy(observation)
    assert observation['value'] == {'kind': 'json', 'value': expected}
    assert execution_count(runtime) == 1  # neither JSON Select nor other consumers dispatched
    assert source_rows(runtime.sources) == source_before
    assert bytes_at(tmp_path) == before[1]
    later_ref = command(runtime, 'source.capture', {'file': files[0]})['refs']['capture']
    later = expected_capture(runtime.sources, later_ref, 'new\r\n東京\r\n'.encode(), file=files[0])
    fresh = page_value([entry for entry in entries if entry['body']['file'] == files[0]] + [later])
    set_request(runtime, root, {'file': files[0], 'limit': 1})
    assert saved(runtime, receipt) == observation_snapshot
    # Close the actual host before reopening, preserving all original evidence.
    runtime.close()
    with open_workspace(workspace) as reopened:
        before = rows(reopened.sources), bytes_at(tmp_path)
        with measured(reopened.sources, monkeypatch, paths) as counts:
            assert reopened.invoke(request) == receipt
            assert saved(reopened, receipt) == observation_snapshot
            assert reopened.inspect(receipt['refs']['execution'])['body']['inputs'] == consumed
        assert counts['query'] == 0
        assert execution_count(reopened) == 1
        assert (rows(reopened.sources), bytes_at(tmp_path)) == before
        set_request(reopened, root, caller_snapshot)
        before = rows(reopened.sources), bytes_at(tmp_path)
        with measured(reopened.sources, monkeypatch, paths) as counts:
            assert reopened.evaluate({'node': refs['catalog'], 'port': 'value'})['value']['value'] == fresh
        assert counts['query'] == 1
        assert (rows(reopened.sources), bytes_at(tmp_path)) == before
    assert observation == observation_snapshot
    assert request_value == caller_snapshot
    assert effect.read_bytes() == b'no automatic sink effect\r\n'


@pytest.mark.parametrize('value,code', [
    ({'kind': 'json', 'value': []}, 'invalid_selection'),
    ({'kind': 'json', 'value': {'extra': 1}}, 'invalid_selection'),
    ({'kind': 'text', 'value': 'x'}, 'invalid_selection'),
    ({'kind': 'json', 'value': {'file': {'workspace': 'x', 'object': '\ud800'}}}, 'invalid_utf8'),
    ({'kind': 'json', 'value': {'file': {'workspace': 'x', 'object': 'x' * 1_048_576}}}, 'size_limit'),
    ({'kind': 'json', 'value': {'offset': IntSubclass(1)}}, 'invalid_command'),
    ({'kind': 'json', 'value': {'file': {'workspace': 'x', 'object': StringSubclass('x')}}}, 'invalid_command'),
    *[({'kind': 'json', 'value': parameters}, code) for parameters, code in BAD_PARAMETERS
      if not any(type(v) is IntSubclass for v in parameters.values())
      and not (isinstance(parameters.get('file'), dict)
               and type(parameters['file'].get('object')) is StringSubclass)]])
def test_leaf_validates_entire_bounded_request_before_query(store, monkeypatch, value, code):
    before = rows(store)
    snapshot = deepcopy(value)
    with measured(store, monkeypatch) as counts:
        with pytest.raises(ApiError) as failure:
            execute_capture_catalog(SimpleNamespace(runtime=SimpleNamespace(sources=store)),
                                    {'request': {'value': value}})
    assert failure.value.error['code'] == code
    assert counts['query'] == counts['begin'] == 0
    assert value == snapshot
    assert rows(store) == before


def test_runtime_refusal_failed_occurrence_and_corrected_request(tmp_path, monkeypatch):
    with open_workspace(tmp_path / 'workspace') as runtime:
        root = page(runtime)
        node_def = installed_node(runtime)
        node = edit(runtime, root, [add('catalog', node_def)])['refs']['catalog']
        assert 'error' in runtime.evaluate({'node': node, 'port': 'value'})
        failures = []
        for index, (request, code) in enumerate((({'limit': True}, 'invalid_selection'),
                ({'offset': 1.0}, 'invalid_selection'),
                ({'file': {'workspace': 'foreign', 'object': 'file'}}, 'missing_reference'),
                ({'file': {}}, 'invalid_command'))):
            set_request(runtime, root, request)
            with measured(runtime.sources, monkeypatch) as counts:
                receipt = submit(runtime, node, f'bad-{index}')
            assert counts['query'] == 0
            terminal = runtime.inspect(receipt['refs']['execution'])['body']
            assert (terminal['status'], terminal['outputs'], terminal['error']['code']) == ('failed', None, code)
            assert terminal['inputs']['request']['value'] == {'kind': 'json', 'value': request}
            failures.append((receipt, deepcopy(terminal)))
        count = execution_count(runtime)
        for index, (value, code) in enumerate((({'kind': 'json', 'value': {'extra': 1}}, 'invalid_command'),
                ({'kind': 'json', 'value': {'file': {'workspace': 'x', 'object': '\ud800'}}}, 'invalid_utf8'),
                ({'kind': 'json', 'value': {'file': {'workspace': 'x', 'object': 'x' * 1_048_576}}}, 'size_limit'))):
            with measured(runtime.sources, monkeypatch) as counts:
                rejected = runtime.invoke({'id': f'pre-admission-{index}', 'op': 'execution.submit', 'args': {
                    'target': {'node': node, 'port': 'run'}, 'expected_definition': node_def['revision'],
                    'inputs': {'request': value}, 'parent': None}})
            assert rejected['disposition'] == 'rejected'
            assert rejected['refs'] == {}
            assert rejected['error']['code'] == code
            assert counts['query'] == 0
            assert execution_count(runtime) == count
        set_request(runtime, root, {})
        with measured(runtime.sources, monkeypatch) as counts:
            receipt = submit(runtime, node, 'corrected')
        assert counts['query'] == 1
        assert saved(runtime, receipt)['value']['value']['total'] > 0  # retained node code has no File
        for receipt, terminal in failures:
            assert runtime.inspect(receipt['refs']['execution'])['body'] == terminal
            assert saved(runtime, receipt)['error']['code'] == 'execution_unsuccessful'


def test_pending_publication_requires_explicit_host_recovery(tmp_path, monkeypatch):
    with open_workspace(tmp_path / 'workspace') as runtime:
        root = page(runtime)
        node_def = installed_node(runtime)
        node = edit(runtime, root, [add('catalog', node_def, {'request': {'kind': 'json', 'value': {}}})])['refs']['catalog']
        class Journaled(RuntimeError):
            pass
        def pause(point):
            if point == 'journaled':
                raise Journaled()
        runtime.sources.checkpoint = pause
        with pytest.raises(Journaled):
            runtime.sources.handle('file.create', {'owner': root, 'relative_path': 'pending.txt',
                'content': 'pending original\r\n', 'encoding': 'utf-8', 'immutable': True}, operation_id='pending')
        runtime.sources.checkpoint = None
        before = rows(runtime.sources), bytes_at(tmp_path)
        with measured(runtime.sources, monkeypatch) as counts:
            with pytest.raises(SourceError) as failure:
                runtime.sources.query_captures()
            assert failure.value.error['code'] == 'conflict'
            assert runtime.evaluate({'node': node, 'port': 'value'})['error']['code'] == 'conflict'
        assert counts['query'] == 2
        assert (rows(runtime.sources), bytes_at(tmp_path)) == before
        with measured(runtime.sources, monkeypatch) as counts:
            failed = submit(runtime, node, 'fenced')
        assert counts['query'] == 1
        terminal = runtime.inspect(failed['refs']['execution'])['body']
        assert (terminal['status'], terminal['outputs'], terminal['error']['code']) == ('failed', None, 'conflict')
        assert source_rows(runtime.sources) == [row for row in before[0] if row[0].startswith('source_')]
        assert bytes_at(tmp_path) == before[1]
        runtime.sources.recover()
        receipt = submit(runtime, node, 'recovered')
        result = saved(runtime, receipt)['value']['value']
        assert any(entry['body']['sha256'] == sha256(b'pending original\r\n').hexdigest() for entry in result['entries'])
        assert runtime.inspect(failed['refs']['execution'])['body'] == terminal


def test_oversized_response_fails_without_truncation_then_smaller_page_succeeds(tmp_path, monkeypatch):
    with open_workspace(tmp_path / 'workspace') as runtime:
        root = page(runtime)
        node_def = installed_node(runtime)
        node = edit(runtime, root, [add('catalog', node_def, {'request': {'kind': 'json', 'value': {'limit': 100}}})])['refs']['catalog']
        ref = runtime.sources.retain(b'lineage')
        # Each capture is valid and bounded; repeated ordered lineage fills the page budget.
        for index in range(100):
            runtime.sources.retain(b'derived', derived_from=[ref] * 256)
        oversized = runtime.sources.query_captures(limit=100)
        assert len(oversized['entries']) == 100
        with pytest.raises(ApiError) as failure:
            encode(oversized)
        assert failure.value.error['code'] == 'size_limit'
        before = rows(runtime.sources), bytes_at(tmp_path)
        with measured(runtime.sources, monkeypatch) as counts:
            assert runtime.evaluate({'node': node, 'port': 'value'})['error']['code'] == 'size_limit'
        assert counts['query'] == 1
        assert (rows(runtime.sources), bytes_at(tmp_path)) == before
        failed = submit(runtime, node, 'oversized-page')
        terminal = runtime.inspect(failed['refs']['execution'])['body']
        assert (terminal['status'], terminal['outputs'], terminal['error']['code']) == ('failed', None, 'size_limit')
        set_request(runtime, root, {'limit': 1})
        assert len(saved(runtime, submit(runtime, node, 'smaller-page'))['value']['value']['entries']) == 1
        assert saved(runtime, failed)['error']['code'] == 'execution_unsuccessful'


def test_native_sqlite_error_stays_visible(store, monkeypatch):
    with closing(sqlite3.connect(store.database)) as db, db:
        db.execute('ALTER TABLE source_captures RENAME TO retained_captures')
    before = rows(store)
    with measured(store, monkeypatch):
        with pytest.raises(sqlite3.OperationalError, match='no such table'):
            store.query_captures()
    assert rows(store) == before


def test_definition_rejects_wrong_entrypoint_without_mutating_code():
    code = {'source': {'workspace': 'workspace', 'object': 'source'}, 'sha256': 'a' * 64,
            'artifact_sha256': 'b' * 64, 'entrypoint': 'execute_catalog'}
    snapshot = deepcopy(code)
    with pytest.raises(ApiError) as failure:
        capture_catalog_definition(code)
    assert failure.value.error['code'] == 'invalid_declaration'
    assert code == snapshot
