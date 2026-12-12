"""Exact-parent metadata discovery and deliberate retained Runtime observations."""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
import json

import pytest

from plaina.api import ApiError
from plaina.node_library import node_definition
import plaina.node_library as data_module
from plaina.runtime import open_workspace
from plaina.sources import SourceError, capture_catalog_definition, execute_capture_catalog
import plaina.sources as source_module
from test_capture_catalog import installed_node, measured, set_request, source_rows
from test_file_catalog import bytes_at, execution_count, rows
from test_runtime import add, binding, command, definition, edit, page, port, put, saved


@pytest.fixture
def family(tmp_path):
    with open_workspace(tmp_path / 'workspace') as runtime:
        root = page(runtime)
        path = tmp_path / 'original.txt'
        path.write_bytes(b'original file bytes\r\n')
        file = command(runtime, 'file.reference', {'owner': root, 'path': str(path)})['refs']['file']
        other = command(runtime, 'file.reference', {
            'owner': root, 'path': str(tmp_path / 'missing.txt')})['refs']['file']
        store = runtime.sources
        p = store.retain(b'parent', file=file)
        c1 = store.retain(b'first child', file=file, parent=p,
                          selection={'start': 0, 'end': 5}, derived_from=[p, p])
        c2 = store.retain(b'second child', file=file, parent=p)
        g = store.retain(b'grandchild', file=file, parent=c1)
        d = store.retain(b'derivation only', derived_from=[p])
        # Expected metadata is authored from the inputs, never inspect/query output.
        def entry(ref, data, file=None, selection=None, parent=None, lineage=()):
            digest = sha256(data).hexdigest()
            return {'ref': deepcopy(ref), 'revision': digest, 'body': {
                'kind': 'capture', 'file': deepcopy(file), 'sha256': digest,
                'encoding': 'utf-8', 'selection': deepcopy(selection),
                'parent': deepcopy(parent), 'derived_from': deepcopy(list(lineage))}}
        expected = [
            entry(p, b'parent', file=file),
            entry(c1, b'first child', file=file, parent=p,
                  selection={'start': 0, 'end': 5}, lineage=[p, p]),
            entry(c2, b'second child', file=file, parent=p),
            entry(g, b'grandchild', file=file, parent=c1),
            entry(d, b'derivation only', lineage=[p]),
        ]
        yield runtime, root, path, file, other, p, c1, expected


def test_exact_parent_conjunction_complete_pages_and_detachment(family, monkeypatch, tmp_path):
    runtime, root, path, file, other, p, c1, entries = family
    store = runtime.sources
    children = sorted([entries[1], entries[2]], key=lambda e: e['ref']['object'])
    expected = {'entries': children, 'total': 2, 'offset': 0, 'limit': 50}
    all_entries = sorted(entries, key=lambda e: e['ref']['object'])
    unfiltered = {'entries': all_entries, 'total': 5, 'offset': 0, 'limit': 50}
    empty = {'entries': [], 'total': 0, 'offset': 0, 'limit': 50}
    parameters = {'parent': deepcopy(p), 'file': deepcopy(file)}
    before_parameters = deepcopy(parameters)
    before = rows(store), bytes_at(tmp_path)
    with measured(store, monkeypatch, [path]) as counts:
        assert store.query_captures(parent=p) == expected
        assert store.query_captures(**parameters) == expected
        assert store.query_captures(parent=c1) == {
            'entries': [entries[3]], 'total': 1, 'offset': 0, 'limit': 50}
        assert store.query_captures(file=other, parent=p) == empty
        assert store.query_captures(parent={'workspace': store.workspace,
                                              'object': "unknown' OR 1=1 --"}) == empty
        assert store.query_captures() == unfiltered
        assert store.query_captures(parent=None) == unfiltered
        assert store.query_captures(file=file, parent=None) == {
            'entries': sorted(entries[:4], key=lambda e: e['ref']['object']),
            'total': 4, 'offset': 0, 'limit': 50}
        pages = [store.query_captures(parent=p, offset=i, limit=1) for i in range(3)]
        assert pages == [
            {'entries': [children[0]], 'total': 2, 'offset': 0, 'limit': 1},
            {'entries': [children[1]], 'total': 2, 'offset': 1, 'limit': 1},
            {'entries': [], 'total': 2, 'offset': 2, 'limit': 1},
        ]
        assert store.query_captures(parent=p, offset=10**100) == {
            'entries': [], 'total': 2, 'offset': 10**100, 'limit': 50}
        observed = store.query_captures(parent=p)
        observed['entries'][0]['body']['parent']['object'] = 'edited'
        observed['entries'][0]['ref']['object'] = 'edited'
        first = next(e for e in observed['entries'] if e['body']['selection'])
        first['body']['selection']['end'] = 0
        first['body']['derived_from'][0]['object'] = 'edited'
        assert store.query_captures(parent=p) == expected
    assert counts['query'] == counts['begin'] == 14
    assert parameters == before_parameters
    assert (rows(store), bytes_at(tmp_path)) == before


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


def test_invalid_parent_and_pagination_reject_before_sql_or_leaf_query(family, monkeypatch):
    runtime, root, path, file, other, p, c1, entries = family
    store = runtime.sources
    invalid = [
        ({'parent': {}}, 'invalid_command'),
        ({'parent': []}, 'invalid_command'),
        ({'parent': {**p, 'extra': None}}, 'invalid_command'),
        ({'parent': {**p, 'object': ''}}, 'invalid_command'),
        ({'parent': {**p, 'workspace': ''}}, 'invalid_command'),
        ({'parent': {**p, 'object': 1}}, 'invalid_command'),
        ({'parent': {**p, 'object': StringSubclass('child')}}, 'invalid_command'),
        ({'parent': {**p, 'object': '\ud800'}}, 'invalid_utf8'),
        ({'parent': {**p, 'workspace': 'foreign'}}, 'missing_reference'),
        ({'parent': p, 'file': {**file, 'workspace': 'foreign'}}, 'missing_reference'),
        ({'parent': p, 'offset': -1}, 'invalid_selection'),
        ({'parent': p, 'offset': True}, 'invalid_selection'),
        ({'parent': p, 'limit': 1.5}, 'invalid_selection'),
        ({'parent': p, 'limit': 101}, 'invalid_selection'),
        ({'parent': p, 'limit': IntSubclass(1)}, 'invalid_selection'),
    ]
    before = rows(store)
    for parameters, code in invalid:
        snapshot = deepcopy(parameters)
        with measured(store, monkeypatch, [path]) as counts:
            with pytest.raises(SourceError) as failure:
                store.query_captures(**parameters)
        assert failure.value.error['code'] == code
        assert counts['query'] == 1 and counts['begin'] == 0
        with measured(store, monkeypatch, [path]) as counts:
            with pytest.raises(ApiError) as failure:
                execute_capture_catalog(SimpleNamespace(runtime=runtime), {
                    'request': {'value': {'kind': 'json', 'value': parameters}}})
        # The node's JSON boundary also rejects numeric subclasses before selection validation.
        expected_code = 'invalid_command' if type(parameters.get('limit')) is IntSubclass else code
        assert failure.value.error['code'] == expected_code
        assert counts['query'] == counts['begin'] == 0
        assert parameters == snapshot
        assert rows(store) == before


def test_existing_connected_request_schema_keeps_no_parent_behavior(family, monkeypatch):
    runtime, root, path, file, other, p, c1, entries = family
    catalog = installed_node(runtime)
    node = edit(runtime, root, [add('catalog', catalog)])['refs']['catalog']
    # This unchanged helper publishes the original file/offset/limit producer.
    set_request(runtime, root, {'file': file})
    with measured(runtime.sources, monkeypatch, [path]) as counts:
        assert runtime.evaluate({'node': node, 'port': 'value'})['value'] == {
            'kind': 'json', 'value': {
                'entries': sorted(entries[:4], key=lambda e: e['ref']['object']),
                'total': 4, 'offset': 0, 'limit': 50}}
    assert counts['query'] == 1
    assert execution_count(runtime) == 0
    # The legacy declaration still rejects unknown request fields at admission.
    refused = runtime.invoke({'id': 'legacy-unknown-field', 'op': 'execution.submit', 'args': {
        'target': {'node': node, 'port': 'run'}, 'expected_definition': catalog['revision'],
        'inputs': {'request': {'kind': 'json', 'value': {'extra': 1}}}, 'parent': None}})
    assert refused['disposition'] == 'rejected'
    assert refused['error']['code'] == 'invalid_command'
    assert execution_count(runtime) == 0


def test_installed_parent_catalogue_composes_and_preserves_original_occurrence(family, monkeypatch, tmp_path):
    runtime, root, path, file, other, p, c1, entries = family
    workspace = runtime.sources.root
    source = Path(source_module.__file__).read_bytes()
    code = {'source': runtime.sources.retain(source), 'sha256': sha256(source).hexdigest(),
            'artifact_sha256': runtime.describe()['artifact_sha256'],
            'entrypoint': 'execute_capture_catalog'}
    catalog = put(runtime, capture_catalog_definition(code, include_parent=True))
    data = Path(data_module.__file__).read_bytes()
    code = {'source': runtime.sources.retain(data), 'sha256': sha256(data).hexdigest(),
            'artifact_sha256': runtime.describe()['artifact_sha256'], 'entrypoint': 'execute_select'}
    select = put(runtime, node_definition(code, 'select'))
    encode = put(runtime, node_definition(code, 'encode_json'))
    parameters = {'parent': deepcopy(p), 'file': deepcopy(file), 'offset': 0, 'limit': 50}
    request_value = {'kind': 'json', 'value': deepcopy(parameters)}
    request = definition(runtime, runtime.sources, '''
def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"kind": "json", "value": state["value"]["value"]["request"]}}
''', [port('value', schema={
        'type': 'object', 'required': ['kind', 'value'], 'additionalProperties': False,
        'properties': {'kind': {'const': 'json'}, 'value': {
            'type': 'object', 'additionalProperties': False,
            'properties': {name: {} for name in ('file', 'offset', 'limit', 'parent')}}}})],
        state={'schema': {'type': 'object', 'required': ['request'],
            'additionalProperties': False, 'properties': {'request': {}}},
            'initial': {'request': deepcopy(parameters)}})
    nodes = edit(runtime, root, [
        add('request', request),
        add('catalog', catalog),
        add('select', select, {'path': {'kind': 'json', 'value': ['entries']}}),
        add('encode', encode),
        binding(('request', 'value'), ('catalog', 'request')),
        binding(('catalog', 'value'), ('select', 'input')),
        binding(('select', 'value'), ('encode', 'input')),
    ])['refs']
    expected = {'entries': sorted([entries[1], entries[2]], key=lambda e: e['ref']['object']),
                'total': 2, 'offset': 0, 'limit': 50}
    # Removing the original makes any accidental current-file consumption fail too.
    path.unlink()
    before = rows(runtime.sources), bytes_at(tmp_path)
    with measured(runtime.sources, monkeypatch, [path]) as counts:
        assert runtime.evaluate({'node': nodes['catalog'], 'port': 'value'})['value'] == {
            'kind': 'json', 'value': expected}
        encoded = runtime.evaluate({'node': nodes['encode'], 'port': 'value'})['value']
        assert encoded['kind'] == 'text'
        assert json.loads(encoded['value']) == expected['entries']
    assert counts['query'] == 2
    assert execution_count(runtime) == 0
    assert (rows(runtime.sources), bytes_at(tmp_path)) == before

    accepted = {'id': 'observe-immediate-children', 'op': 'execution.submit', 'args': {
        'target': {'node': nodes['catalog'], 'port': 'run'},
        'expected_definition': catalog['revision'], 'inputs': {}, 'parent': None}}
    source_before = source_rows(runtime.sources)
    with measured(runtime.sources, monkeypatch, [path]) as counts:
        receipt = runtime.invoke(accepted)
    assert receipt['disposition'] == 'accepted', receipt
    assert counts['query'] == 1
    terminal = runtime.inspect(receipt['refs']['execution'])['body']
    assert terminal['status'] == 'succeeded'
    assert terminal['inputs']['request']['value'] == request_value
    observation = saved(runtime, receipt)
    assert observation['value'] == {'kind': 'json', 'value': expected}
    assert execution_count(runtime) == 1
    assert source_rows(runtime.sources) == source_before
    assert bytes_at(tmp_path) == before[1]

    late = runtime.sources.retain(b'later child', file=file, parent=p)
    digest = sha256(b'later child').hexdigest()
    late_entry = {'ref': late, 'revision': digest, 'body': {
        'kind': 'capture', 'file': file, 'sha256': digest, 'encoding': 'utf-8',
        'selection': None, 'parent': p, 'derived_from': []}}
    fresh = {'entries': sorted([*expected['entries'], late_entry], key=lambda e: e['ref']['object']),
             'total': 3, 'offset': 0, 'limit': 50}
    with measured(runtime.sources, monkeypatch, [path]):
        assert runtime.evaluate({'node': nodes['catalog'], 'port': 'value'})['value']['value'] == fresh
        assert saved(runtime, receipt) == observation
    runtime.close()
    with open_workspace(workspace) as reopened:
        before = rows(reopened.sources), bytes_at(tmp_path)
        with monkeypatch.context() as patch:
            def forbid_execution(*args, **kwargs):
                pytest.fail('Command replay must not load or execute any node')
            patch.setattr(reopened, '_leaf', forbid_execution)
            with measured(reopened.sources, monkeypatch, [path]) as counts:
                assert reopened.invoke(accepted) == receipt
                assert saved(reopened, receipt) == observation
                assert reopened.inspect(receipt['refs']['execution'])['body'] == terminal
            assert counts['query'] == 0
        assert execution_count(reopened) == 1
        assert (rows(reopened.sources), bytes_at(tmp_path)) == before
        with measured(reopened.sources, monkeypatch, [path]) as counts:
            encoded = reopened.evaluate({'node': nodes['encode'], 'port': 'value'})['value']
            assert json.loads(encoded['value']) == fresh['entries']
        assert counts['query'] == 1
        assert (rows(reopened.sources), bytes_at(tmp_path)) == before
    assert request_value == {'kind': 'json', 'value': parameters}
