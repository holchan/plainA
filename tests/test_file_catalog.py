"""File discovery against real SQLite, filesystem and retained Runtime leaves."""

from contextlib import closing, contextmanager
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from plaina.api import ApiError
from plaina.runtime import open_workspace
from plaina.node_library import node_definition
import plaina.node_library as data_module
from plaina.sources import FileStore, SourceError, execute_catalog, file_catalog_definition
import plaina.sources as source_module
from test_runtime import (JSON, add, binding, command, definition, edit, page, port,
                          put, saved, submit)


def rows(store):
    """Read every canonical row independently, including other workspace owners."""
    with closing(sqlite3.connect(store.database)) as db:
        tables = db.execute("SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return [(name, schema, db.execute('SELECT * FROM "' + name + '" ORDER BY rowid').fetchall())
                for name, schema in tables]


def bytes_at(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*')
            if p.is_file() and p.name != 'host.lock'
            and p.suffix not in ('.sqlite3', '.sqlite3-wal', '.sqlite3-shm')}


def file_row(store, ref):
    with closing(sqlite3.connect(store.database)) as db:
        return db.execute('SELECT revision, owner, path, owned, digest FROM source_files WHERE id=?',
                          (ref['object'],)).fetchone()


def admit(store, owner, path, *, owned, identity, runtime=None):
    content = 'retained admission bytes ' + identity + '\n'
    args = {'owner': owner}
    if owned:
        args.update(relative_path=path, content=content, encoding='utf-8', immutable=True)
    else:
        args['path'] = str(path)
    operation = 'file.create' if owned else 'file.reference'
    refs = (command(runtime, operation, args, identity)['refs'] if runtime is not None
            else store.handle(operation, args, operation_id=identity))
    ref = refs['file']
    revision, sql_owner, sql_path, sql_owned, digest = file_row(store, ref)
    expected_path = path if owned else str(Path(path).absolute())
    assert (json.loads(sql_owner), sql_path, sql_owned, digest) == (
        owner, expected_path, int(owned), sha256(content.encode()).hexdigest() if owned else None)
    body = {'kind': 'file', 'owner': deepcopy(owner), 'path': expected_path,
            'owned': owned, 'immutable': owned, 'encoding': 'utf-8'}
    if owned:
        body['sha256'] = sha256(content.encode()).hexdigest()
    return {'ref': ref, 'revision': revision, 'body': body}


@contextmanager
def measured(store, monkeypatch, paths=()):
    """Delegate every real operation; count forbidden payload/filesystem reads."""
    counts = dict(query=0, body=0, capture=0, path=0, stat=0, open=0, recover=0, writes=0)
    selected = {str(p) for p in paths}
    with monkeypatch.context() as patch:
        for method, key in (('query', 'query'), ('_read_path', 'path'), ('recover', 'recover')):
            original = getattr(store, method)
            def observed(*args, _original=original, _key=key, **kwargs):
                counts[_key] += 1
                return _original(*args, **kwargs)
            patch.setattr(store, method, observed)
        for method in ('stat', 'open'):
            original = getattr(Path, method)
            def observed_path(path, *args, _original=original, _key=method, **kwargs):
                if str(path) in selected:
                    counts[_key] += 1
                return _original(path, *args, **kwargs)
            patch.setattr(Path, method, observed_path)
        connect = store._connect
        def counted_connect():
            db = connect()
            def authorize(action, table, column, database, trigger):
                if action == sqlite3.SQLITE_READ:
                    if table == 'source_bodies':
                        counts['body'] += 1
                    if table == 'source_captures':
                        counts['capture'] += 1
                if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                    counts['writes'] += 1
                return sqlite3.SQLITE_OK
            db.set_authorizer(authorize)
            return db
        patch.setattr(store, '_connect', counted_connect)
        yield counts
    assert {k: v for k, v in counts.items() if k != 'query'} == dict(
        body=0, capture=0, path=0, stat=0, open=0, recover=0, writes=0)


@pytest.fixture
def catalog(tmp_path):
    store = FileStore(tmp_path / 'workspace', 'catalog-workspace')
    owners = [{'workspace': store.workspace, 'object': key} for key in ('research', 'notes')]
    external = tmp_path / 'Straße[x]%_🧭.txt'
    external.write_bytes(b'current external bytes, never consumed\n')
    missing = tmp_path / 'absent-STRASSE.txt'
    entries = [
        admit(store, owners[0], 'Research/Straße🧭.txt', owned=True, identity='owned-a'),
        admit(store, owners[1], 'Notes/other.txt', owned=True, identity='owned-b'),
        admit(store, owners[0], external, owned=False, identity='external-a'),
        admit(store, owners[1], external, owned=False, identity='external-b'),
        admit(store, owners[1], missing, owned=False, identity='missing')]
    return store, owners, entries, external, missing


def test_metadata_filters_literal_casefold_and_detachment(catalog, tmp_path, monkeypatch):
    store, owners, entries, external, missing = catalog
    before = rows(store), bytes_at(tmp_path)
    ordered = sorted(entries, key=lambda e: e['ref']['object'])
    scenarios = [({}, ordered),
        ({'text': 'STRASSE', 'owner': owners[0], 'owned': True}, [entries[0]]),
        ({'text': 'strasse', 'owner': owners[1], 'owned': False},
         sorted([entries[3], entries[4]], key=lambda e: e['ref']['object'])),
        ({'text': '[x]%_'}, sorted(entries[2:4], key=lambda e: e['ref']['object'])),
        ({'text': '.*'}, []), ({'text': '*'}, []), ({'text': '🧭', 'owned': True}, [entries[0]]),
        ({'text': 'not present'}, []),
        ({'owner': {'workspace': store.workspace, 'object': 'unknown-owner'}}, []),
        ({'text': 'x' * 256}, []), ({'offset': 10**100}, [])]
    paths = [external, missing, store.storage / 'files' / entries[0]['body']['path']]
    with measured(store, monkeypatch, paths) as counts:
        for selection, expected in scenarios:
            actual = store.query(**selection)
            assert actual == {'entries': expected, 'total': 5 if 'offset' in selection else len(expected),
                              'offset': selection.get('offset', 0), 'limit': 50}
    assert counts['query'] == len(scenarios)
    for entry in entries:
        assert store.inspect(entry['ref']) == (entry['revision'], entry['body'])
    assert (rows(store), bytes_at(tmp_path)) == before
    assert not missing.exists()
    detached = store.query(owner=owners[0])
    detached['entries'][0]['body']['owner']['object'] = 'changed by caller'
    detached['entries'][0]['ref']['object'] = 'changed by caller'
    assert store.query() == {'entries': ordered, 'total': 5, 'offset': 0, 'limit': 50}


def test_complete_bounded_pages_and_live_rename_after_reopen(catalog, tmp_path, monkeypatch):
    store, owners, entries, external, missing = catalog
    for index in range(102):
        entries.append(admit(store, owners[index % 2], tmp_path / f'page-{index}.txt',
                             owned=False, identity=f'page-{index}'))
    expected = sorted(entries, key=lambda e: e['ref']['object'])
    before = rows(store), bytes_at(tmp_path)
    with measured(store, monkeypatch) as counts:
        for limit in (1, 17, 50, 100):
            observed = []
            for offset in range(0, len(expected) + limit, limit):
                result = store.query(offset=offset, limit=limit)
                assert result == {'entries': expected[offset:offset + limit], 'total': 107,
                                  'offset': offset, 'limit': limit}
                observed.extend(result['entries'])
            assert observed == expected
    assert counts['query'] > 100
    assert (rows(store), bytes_at(tmp_path)) == before
    earlier = store.query(text='STRASSE', owned=True)
    original = deepcopy(earlier)
    ref = entries[0]['ref']
    store.handle('object.rename', {'target': ref, 'expected_revision': entries[0]['revision'],
                                  'name': 'renamed🧭.txt'}, operation_id='rename')
    reopened = FileStore(store.root, store.workspace)
    revision = file_row(reopened, ref)[0]
    renamed = deepcopy(entries[0])
    renamed['revision'] = revision
    renamed['body']['path'] = 'Research/renamed🧭.txt'
    assert revision != entries[0]['revision']
    assert reopened.query(text='renamed') == {'entries': [renamed], 'total': 1, 'offset': 0, 'limit': 50}
    assert reopened.query(text='STRASSE', owned=True)['entries'] == []
    assert earlier == original


class IntSubclass(int):
    pass


class StringSubclass(str):
    pass


@pytest.mark.parametrize('selection,code', [
    ({'text': None}, 'invalid_command'), ({'text': b'x'}, 'invalid_command'),
    ({'text': StringSubclass('x')}, 'invalid_command'), ({'text': '\ud800'}, 'invalid_utf8'),
    ({'text': 'x' * 257}, 'size_limit'), ({'owner': {}}, 'invalid_command'),
    ({'owner': {'workspace': 'catalog-workspace', 'object': ''}}, 'invalid_command'),
    ({'owner': {'workspace': 'catalog-workspace', 'object': 'x', 'extra': 1}}, 'invalid_command'),
    ({'owner': {'workspace': 'foreign', 'object': 'x'}}, 'missing_reference'),
    ({'owned': 1}, 'invalid_selection'), ({'owned': 'false'}, 'invalid_selection'),
    ({'offset': -1}, 'invalid_selection'), ({'offset': True}, 'invalid_selection'),
    ({'offset': 1.0}, 'invalid_selection'), ({'offset': IntSubclass(1)}, 'invalid_selection'),
    ({'limit': 0}, 'invalid_selection'), ({'limit': 101}, 'invalid_selection'),
    ({'limit': False}, 'invalid_selection'), ({'limit': 2.0}, 'invalid_selection'),
    ({'limit': IntSubclass(2)}, 'invalid_selection')])
def test_bad_selections_are_sanitized_and_leave_records_intact(catalog, selection, code):
    store = catalog[0]
    before = rows(store)
    with pytest.raises(SourceError) as failure:
        store.query(**selection)
    assert failure.value.error['code'] == code
    assert failure.value.error['evidence'] == []
    assert 'x' * 257 not in failure.value.error['message']
    assert rows(store) == before


def installed_node(runtime):
    data = Path(source_module.__file__).read_bytes()
    artifact = runtime.describe()['artifact_sha256']
    assert artifact is not None, 'This check requires the installed candidate wheel'
    code = {'source': runtime.sources.retain(data), 'sha256': sha256(data).hexdigest(),
            'artifact_sha256': artifact, 'entrypoint': 'execute_catalog'}
    body = file_catalog_definition(code)
    assert body['execution'] == {'behavior': 'read', 'effects': ['local_read']}
    assert body['state'] == {'schema': {'type': 'object', 'additionalProperties': False}, 'initial': {}}
    assert body['defaults'] == {}
    assert body['implementation']['code'] == code
    return put(runtime, body)


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute('SELECT count(*) FROM executions').fetchone()[0]


def set_request(runtime, root, request):
    ref = runtime.inspect(root)['body']['children'].get('request')
    if ref is None:
        request_def = definition(runtime, runtime.sources, '''
def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"kind": "json", "value": state["value"]["value"]["request"]}}
''', [port('value', schema={'type': 'object', 'required': ['kind', 'value'], 'additionalProperties': False,
        'properties': {'kind': {'const': 'json'}, 'value': {'type': 'object', 'additionalProperties': False,
            'properties': {name: {} for name in ('text', 'owner', 'owned', 'offset', 'limit')}}}})], state={
            'schema': {'type': 'object', 'required': ['request'], 'additionalProperties': False,
                       'properties': {'request': {'type': 'object'}}}, 'initial': {'request': {}}})
        ref = edit(runtime, root, [add('request', request_def),
            binding(('request', 'value'), ('catalog', 'request'))])['refs']['request']
    command(runtime, 'state.compare_set', {'instance': ref,
        'expected_revision': runtime.inspect(ref)['body']['state_revision'], 'value': {'request': request}})


def test_retained_node_composition_current_saved_reopen_and_command_replay(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'
    effect = tmp_path / 'effect.txt'
    effect.write_bytes(b'no effect from observing metadata\n')
    with open_workspace(workspace) as runtime:
        root, other = page(runtime), page(runtime)
        catalog_def = installed_node(runtime)
        # Use the shipped generic JSON Select consumer, with its actual source retained.
        data = Path(data_module.__file__).read_bytes()
        consumer = put(runtime, node_definition({'source': runtime.sources.retain(data),
            'sha256': sha256(data).hexdigest(), 'artifact_sha256': runtime.describe()['artifact_sha256'],
            'entrypoint': 'execute_select'}, 'select'))
        refs = edit(runtime, root, [add('catalog', catalog_def),
            add('consumer', consumer, {'path': {'kind': 'json', 'value': ['total']}}),
            binding(('catalog', 'value'), ('consumer', 'input'))])['refs']
        assert execution_count(runtime) == 0
        entry = admit(runtime.sources, root, 'Research/Straße.txt', owned=True, identity='registered', runtime=runtime)
        missing = tmp_path / 'absent.txt'
        admit(runtime.sources, other, missing, owned=False, identity='external', runtime=runtime)
        set_request(runtime, root, {'owner': root})
        expected = {'entries': [entry], 'total': 1, 'offset': 0, 'limit': 50}
        before = rows(runtime.sources), bytes_at(tmp_path)
        with measured(runtime.sources, monkeypatch, [missing, workspace / '.plaina/files/Research/Straße.txt']) as counts:
            current = runtime.evaluate({'node': refs['catalog'], 'port': 'value'})
            projected = runtime.evaluate({'node': refs['consumer'], 'port': 'value'})
        assert current['value'] == {'kind': 'json', 'value': expected}
        assert projected['value'] == {'kind': 'json', 'value': 1}
        assert counts['query'] == 2
        assert execution_count(runtime) == 0
        assert (rows(runtime.sources), bytes_at(tmp_path)) == before
        request = {'id': 'observe-once', 'op': 'execution.submit', 'args': {
            'target': {'node': refs['catalog'], 'port': 'run'}, 'expected_definition': catalog_def['revision'],
            'inputs': {}, 'parent': None}}
        source_before = {name: data for name, _, data in rows(runtime.sources) if name.startswith('source_')}
        with measured(runtime.sources, monkeypatch) as counts:
            receipt = runtime.invoke(request)
        assert counts['query'] == 1
        assert receipt['disposition'] == 'accepted', receipt
        observation = saved(runtime, receipt)
        assert observation['value'] == {'kind': 'json', 'value': expected}
        assert runtime.inspect(receipt['refs']['execution'])['body']['status'] == 'succeeded'
        assert execution_count(runtime) == 1
        assert {name: data for name, _, data in rows(runtime.sources) if name.startswith('source_')} == source_before
        # Explicit observation persistence changes Runtime records, never File content/metadata.
        assert rows(runtime.sources) != before[0]
        assert bytes_at(tmp_path) == before[1]
        # FileStore owns File rename; Runtime.object.rename currently owns instances.
        runtime.sources.handle('object.rename', {'target': entry['ref'], 'expected_revision': entry['revision'],
                                                'name': 'later.txt'}, operation_id='rename-file')
        added = command(runtime, 'file.reference', {'owner': root, 'path': str(tmp_path / 'new.txt')})['refs']['file']
        fresh = runtime.evaluate({'node': refs['catalog'], 'port': 'value'})['value']['value']
        assert fresh['total'] == 2
        assert {e['ref']['object'] for e in fresh['entries']} == {entry['ref']['object'], added['object']}
        assert next(e for e in fresh['entries'] if e['ref'] == entry['ref'])['body']['path'] == 'Research/later.txt'
        assert saved(runtime, receipt) == observation
    with open_workspace(workspace) as runtime:
        before = rows(runtime.sources), bytes_at(tmp_path)
        with measured(runtime.sources, monkeypatch) as counts:
            assert runtime.invoke(request) == receipt
            assert saved(runtime, receipt) == observation
            assert runtime.evaluate({'node': refs['catalog'], 'port': 'value'})['value']['value'] == fresh
        assert counts['query'] == 1  # replay never resolves the old request
        assert execution_count(runtime) == 1
        assert (rows(runtime.sources), bytes_at(tmp_path)) == before
        assert effect.read_bytes() == b'no effect from observing metadata\n'


def test_malformed_node_request_fails_then_corrected_request_succeeds(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        node_def = installed_node(runtime)
        node = edit(runtime, root, [add('catalog', node_def)])['refs']['catalog']
        assert 'error' in runtime.evaluate({'node': node, 'port': 'value'})  # required input
        for index, request in enumerate(({'limit': True}, {'offset': 1.0}, {'text': 'x' * 257},
                                         {'owner': {'workspace': 'foreign', 'object': 'owner'}})):
            set_request(runtime, root, request)
            receipt = submit(runtime, node, f'invalid-{index}')
            terminal = runtime.inspect(receipt['refs']['execution'])['body']
            assert terminal['status'] == 'failed'
            assert terminal['outputs'] is None
            assert terminal['error']['code'] in ('invalid_selection', 'size_limit', 'missing_reference')
            assert saved(runtime, receipt)['error']['code'] == 'execution_unsuccessful'
        set_request(runtime, root, {})
        successful = submit(runtime, node, 'corrected')
        assert saved(runtime, successful)['value']['value'] == {'entries': [], 'total': 0, 'offset': 0, 'limit': 50}
        count = execution_count(runtime)
        rejected = runtime.invoke({'id': 'oversized-request', 'op': 'execution.submit', 'args': {
            'target': {'node': node, 'port': 'run'}, 'expected_definition': node_def['revision'],
            'inputs': {'request': {'kind': 'json', 'value': {'text': 'x' * 1_048_576}}}, 'parent': None}})
        assert rejected['disposition'] == 'rejected'
        assert rejected['error']['code'] == 'size_limit'
        assert rejected['refs'] == {}
        assert execution_count(runtime) == count


def test_pending_publication_refuses_direct_current_and_explicit_reads_until_host_recovers(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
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
                'content': 'original pending bytes', 'encoding': 'utf-8', 'immutable': True}, operation_id='pending')
        runtime.sources.checkpoint = None
        before = rows(runtime.sources), bytes_at(tmp_path)
        with measured(runtime.sources, monkeypatch) as counts:
            with pytest.raises(SourceError) as error:
                runtime.sources.query()
            assert error.value.error['code'] == 'conflict'
            assert runtime.evaluate({'node': node, 'port': 'value'})['error']['code'] == 'conflict'
        assert counts['query'] == 2
        assert (rows(runtime.sources), bytes_at(tmp_path)) == before
        source_before = {name: data for name, _, data in before[0] if name.startswith('source_')}
        with measured(runtime.sources, monkeypatch) as counts:
            failed = submit(runtime, node, 'fenced')
        assert counts['query'] == 1
        terminal = runtime.inspect(failed['refs']['execution'])['body']
        assert (terminal['status'], terminal['outputs'], terminal['error']['code']) == ('failed', None, 'conflict')
        assert {name: data for name, _, data in rows(runtime.sources) if name.startswith('source_')} == source_before
        assert bytes_at(tmp_path) == before[1]
        runtime.sources.recover()  # explicit existing host-owned recovery, never query-owned
        receipt = submit(runtime, node, 'after-recovery')
        assert saved(runtime, receipt)['value']['value']['entries'][0]['body']['path'] == 'pending.txt'
        assert saved(runtime, failed)['error']['code'] == 'execution_unsuccessful'


@pytest.mark.parametrize('request_value,code', [
    ({'kind': 'json', 'value': []}, 'invalid_selection'),
    ({'kind': 'json', 'value': {'unknown': 1}}, 'invalid_selection'),
    ({'kind': 'text', 'value': 'x'}, 'invalid_selection'),
    ({'kind': 'json', 'value': {'text': '\ud800'}}, 'invalid_utf8'),
    ({'kind': 'json', 'value': {'owner': {'workspace': 'x', 'object': 'x' * 1_048_576}}}, 'size_limit')])
def test_node_strict_request_boundary_precedes_query(catalog, monkeypatch, request_value, code):
    store = catalog[0]
    before = rows(store)
    with measured(store, monkeypatch) as counts:
        with pytest.raises(ApiError) as failure:
            execute_catalog(SimpleNamespace(runtime=SimpleNamespace(sources=store)), {'request': {'value': request_value}})
    assert counts['query'] == 0
    assert failure.value.error['code'] == code
    assert rows(store) == before


def test_runtime_rejects_oversized_catalog_page_without_empty_fallback(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        node_def = installed_node(runtime)
        node = edit(runtime, root, [add('catalog', node_def, {'request': {'kind': 'json', 'value': {'limit': 100}}})])['refs']['catalog']
        # Valid bounded locators can still exceed Runtime's UTF-8 aggregate budget.
        for index in range(100):
            command(runtime, 'file.reference', {'owner': root, 'path': str(tmp_path / (str(index) + '界' * 3900))})
        assert len(runtime.sources.query(limit=100)['entries']) == 100
        before = rows(runtime.sources)
        assert runtime.evaluate({'node': node, 'port': 'value'})['error']['code'] == 'size_limit'
        assert rows(runtime.sources) == before
        receipt = submit(runtime, node, 'oversized-page')
        terminal = runtime.inspect(receipt['refs']['execution'])['body']
        assert (terminal['status'], terminal['outputs'], terminal['error']['code']) == ('failed', None, 'size_limit')
        set_request(runtime, root, {'limit': 1})
        assert len(saved(runtime, submit(runtime, node, 'smaller-page'))['value']['value']['entries']) == 1


def test_invalid_metadata_result_fails_strict_codec_without_fallback(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        node_def = installed_node(runtime)
        node = edit(runtime, root, [add('catalog', node_def, {'request': {'kind': 'json', 'value': {}}})])['refs']['catalog']
        file = command(runtime, 'file.reference', {'owner': root, 'path': str(tmp_path / 'absent.txt')})['refs']['file']
        # Simulate corrupt stored metadata through real SQLite, keeping validation real.
        with closing(sqlite3.connect(runtime.workspace.database)) as db, db:
            original = db.execute('SELECT owner FROM source_files WHERE id=?', (file['object'],)).fetchone()[0]
            db.execute('UPDATE source_files SET owner=? WHERE id=?',
                       ('{"workspace":NaN,"object":"corrupt"}', file['object']))
        before = rows(runtime.sources)
        assert runtime.evaluate({'node': node, 'port': 'value'})['error']['code'] == 'invalid_command'
        assert rows(runtime.sources) == before
        failed = submit(runtime, node, 'invalid-result')
        terminal = runtime.inspect(failed['refs']['execution'])['body']
        assert (terminal['status'], terminal['outputs'], terminal['error']['code']) == ('failed', None, 'invalid_command')
        with closing(sqlite3.connect(runtime.workspace.database)) as db, db:
            db.execute('UPDATE source_files SET owner=? WHERE id=?', (original, file['object']))
        assert saved(runtime, submit(runtime, node, 'repaired-result'))['value']['value']['total'] == 1
