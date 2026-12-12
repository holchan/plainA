"""Explicit bounded passage pages through real captures and an installed Runtime."""

from contextlib import closing
from copy import deepcopy
import sqlite3
from types import SimpleNamespace

import pytest

from plaina.api import ApiError
import plaina.node_library as library
import plaina.passage_search as search
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore
from test_node_library import (
    add, command, connect, edit, evaluate, execution_count, json_value,
    output_request, put, submission, text_value,
)
from test_passage_search import (
    IntSubclass, captured, files, measured, publish_bytes, publish_module, rows, set_request,
)


@pytest.fixture
def workspace(tmp_path):
    with open_workspace(tmp_path / 'workspace') as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, 'composition.create', {'name': 'Passage pages'})['refs']['composition']
        yield runtime, root


def exact_match(source, start, end, excerpt):
    return {'source': source, 'start': start, 'end': end,
            'excerpt_start': start, 'excerpt_end': end, 'excerpt': excerpt}


def page(matches, sources, offset, next_offset):
    return {'value': json_value({'matches': matches, 'offset': offset, 'next_offset': next_offset}),
            'sources': sources}


def source_for(runtime, ref):
    # Independent original evidence from the real public capture reader.
    return runtime.read({'kind': 'capture', 'capture': ref})['sources'][0]


def page_graph(runtime, root, request):
    code = publish_module(runtime, root, search)
    library_code = publish_module(runtime, root, library)
    before = rows(runtime)
    body = search.passage_page_definition(code)
    assert rows(runtime) == before
    assert body['state'] == {'schema': {'type': 'object', 'additionalProperties': False}, 'initial': {}}
    assert body['defaults'] == {}
    assert body['execution'] == {'behavior': 'read', 'effects': ['local_read']}
    assert body['ports'][0] == {'id': 'run', 'direction': 'in', 'mode': 'action',
                               'cardinality': 'one', 'type': {'type': 'null'}}
    assert body['ports'][1]['cardinality'] == 'one'
    payload_type = body['ports'][1]['type']['properties']['value']
    assert payload_type == {'type': 'object', 'required': ['captures', 'query'],
                            'additionalProperties': False, 'properties': {
                                'captures': {}, 'query': {}, 'offset': {}, 'limit': {}, 'context_chars': {}}}
    assert body['ports'][2]['type']['properties']['value'] == {}
    assert body['implementation']['code'] == {**code, 'entrypoint': 'execute_page'}
    code['source']['object'] = 'caller mutation'
    assert body['implementation']['code']['source']['object'] != 'caller mutation'
    definition = put(runtime, body)
    select = put(runtime, library.node_definition(library_code, 'select'))
    encode = put(runtime, library.node_definition(library_code, 'encode_json'))
    producer_source = b'''def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": state["value"]["value"]["request"]},
                      "sources": state["sources"]}}
'''
    producer = put(runtime, {
        'ports': [{**body['ports'][1], 'id': 'value', 'direction': 'out'}], 'defaults': {},
        'state': {'schema': {'type': 'object', 'required': ['request'], 'additionalProperties': False,
                             'properties': {'request': {'type': 'object'}}}, 'initial': {'request': request}},
        'execution': {'behavior': 'pure', 'effects': []},
        'implementation': {'kind': 'python', 'code': {
            **publish_bytes(runtime, root, 'page-request.py', producer_source), 'entrypoint': 'execute'}}})
    nodes = edit(runtime, root, [add('request', producer), add('page', definition),
        add('select', select, {'path': json_value(['matches', 0, 'excerpt'])}), add('encode', encode),
        connect('request', 'page', 'request'), connect('page', 'select'), connect('select', 'encode')])
    assert execution_count(runtime) == 0
    return nodes, definition


def test_literal_pages_validate_all_captures_and_preserve_sources(workspace, tmp_path, monkeypatch):
    runtime, root = workspace
    first, _ = captured(runtime, root, tmp_path / 'first.txt', 'a a a')
    second, _ = captured(runtime, root, tmp_path / 'second.txt', 'a a')
    empty, _ = captured(runtime, root, tmp_path / 'unmatched.txt', 'other')
    refs = [first, second, empty]
    sources = [source_for(runtime, ref) for ref in refs]
    expected = [
        page([exact_match(sources[0], 0, 1, 'a'), exact_match(sources[0], 2, 3, 'a')], sources, 0, 2),
        page([exact_match(sources[0], 4, 5, 'a'), exact_match(sources[1], 0, 1, 'a')], sources, 2, 4),
        page([exact_match(sources[1], 2, 3, 'a')], sources, 4, None),
    ]
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts:
        actual = [search.search_capture_page(runtime, refs, 'a', offset=offset, limit=2, context_chars=0)
                  for offset in (0, 2, 4)]
    assert actual == expected
    assert counts['retained'] == 9  # even after the page and its lookahead are found
    assert (rows(runtime), files(tmp_path)) == before
    actual[0]['value']['value']['matches'][0]['source']['ref']['object'] = 'changed output'
    assert actual[0]['sources'] == sources
    assert search.search_capture_page(runtime, refs, 'a', limit=2, context_chars=0) == expected[0]


def test_unicode_selection_relative_positions_and_nonoverlap(workspace, tmp_path):
    runtime, root = workspace
    ref, _ = captured(runtime, root, tmp_path / 'unicode.txt',
        'outside|\U0001f9ed e\u0301 \U0001f9ed \U0001f9ed|outside', {'start': 8, 'end': 16})
    source = source_for(runtime, ref)
    assert source['selection'] == {'start': 8, 'end': 16}
    result = search.search_capture_page(runtime, [ref], '\U0001f9ed', offset=1, limit=1, context_chars=1)
    assert result == page([{'source': source, 'start': 5, 'end': 6, 'excerpt_start': 4,
                            'excerpt_end': 7, 'excerpt': ' \U0001f9ed '}], [source], 1, 2)
    assert search.search_capture_page(runtime, [ref], '\U0001f9ed', offset=2, context_chars=0) == page(
        [exact_match(source, 7, 8, '\U0001f9ed')], [source], 2, None)
    assert search.search_capture_page(runtime, [ref], 'e\u0301', context_chars=0) == page(
        [exact_match(source, 2, 4, 'e\u0301')], [source], 0, None)
    overlap, _ = captured(runtime, root, tmp_path / 'nonoverlap.txt', 'aaaaa')
    original = source_for(runtime, overlap)
    assert search.search_capture_page(runtime, [overlap], 'aa', limit=1, context_chars=0) == page(
        [exact_match(original, 0, 2, 'aa')], [original], 0, 1)
    assert search.search_capture_page(runtime, [overlap], 'aa', offset=1, limit=1, context_chars=0) == page(
        [exact_match(original, 2, 4, 'aa')], [original], 1, None)


def test_equal_bytes_are_distinct_and_empty_final_pages_have_no_continuation(workspace, tmp_path):
    runtime, root = workspace
    first, file = captured(runtime, root, tmp_path / 'equal.txt', 'a')
    second = command(runtime, 'source.capture', {'file': file})['refs']['capture']
    empty = command(runtime, 'source.capture', {'file': file, 'selection': {'start': 1, 'end': 1}})['refs']['capture']
    assert first != second
    refs = [second, empty, first]
    sources = [source_for(runtime, ref) for ref in refs]
    assert sources[0]['sha256'] == sources[2]['sha256']
    assert search.search_capture_page(runtime, refs, 'a', limit=1, context_chars=0) == page(
        [exact_match(sources[0], 0, 1, 'a')], sources, 0, 1)
    assert search.search_capture_page(runtime, refs, 'a', offset=1, limit=1, context_chars=0) == page(
        [exact_match(sources[2], 0, 1, 'a')], sources, 1, None)
    assert search.search_capture_page(runtime, refs, 'a', limit=2, context_chars=0) == page(
        [exact_match(sources[0], 0, 1, 'a'), exact_match(sources[2], 0, 1, 'a')], sources, 0, None)
    for offset in (2, (1 << 256) - 1):
        assert search.search_capture_page(runtime, refs, 'a', offset=offset) == page([], sources, offset, None)
    assert search.search_capture_page(runtime, refs, 'absent') == page([], sources, 0, None)
    assert search.search_capture_page(runtime, [], 'a') == page([], [], 0, None)


@pytest.mark.parametrize('field,value,code', [
    ('offset', -1, 'invalid_selection'), ('offset', True, 'invalid_selection'),
    ('offset', 1.0, 'invalid_selection'), ('offset', IntSubclass(0), 'invalid_selection'),
    ('offset', 1 << 256, 'size_limit'),
    ('limit', 0, 'invalid_selection'), ('limit', False, 'invalid_selection'),
    ('limit', 1.0, 'invalid_selection'), ('limit', IntSubclass(1), 'invalid_selection'),
    ('limit', 65, 'size_limit'),
])
def test_invalid_page_selectors_are_refused_before_reading(workspace, tmp_path, monkeypatch, field, value, code):
    runtime, root = workspace
    ref, _ = captured(runtime, root, tmp_path / 'valid.txt', 'a')
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
        search.search_capture_page(runtime, [ref], 'a', **{field: value})
    assert counts['retained'] == 0
    assert failure.value.error == {'code': code, 'message': 'Passage search rejected: ' + code,
                                   'refs': [], 'evidence': []}
    assert (rows(runtime), files(tmp_path)) == before


def test_page_request_and_input_provenance_validation_precede_reads(workspace, tmp_path, monkeypatch):
    runtime, root = workspace
    ref, _ = captured(runtime, root, tmp_path / 'valid.txt', 'a')
    context = SimpleNamespace(runtime=runtime, definition={'ref': root, 'revision': 'test'})
    request = {'captures': [ref], 'query': 'a'}
    invalid = [
        ({'captures': [ref]}, 'invalid_selection'), ({'query': 'a'}, 'invalid_selection'),
        ({**request, 'max_matches': 64}, 'invalid_selection'),
        ({**request, 'captures': [ref, ref]}, 'invalid_selection'),
        ({**request, 'captures': [ref, {}]}, 'invalid_selection'),
        ({**request, 'captures': [{'workspace': 'w', 'object': str(i)} for i in range(17)]}, 'size_limit'),
        ({**request, 'query': ''}, 'invalid_selection'),
        ({**request, 'query': '\ud800'}, 'invalid_utf8'),
        ({**request, 'query': '\U0001f9ed' * 257}, 'size_limit'),
        ({**request, 'context_chars': True}, 'invalid_selection'),
        ({**request, 'context_chars': 257}, 'size_limit'),
    ]
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts:
        for payload, code in invalid:
            with pytest.raises(ApiError) as failure:
                search.execute_page(context, {'request': {'value': json_value(payload), 'sources': []}})
            assert failure.value.error['code'] == code
        for inputs in ({}, {'request': json_value(request)},
                       {'request': {'value': text_value('a'), 'sources': []}},
                       {'request': {'value': json_value(request), 'sources': [{}]}}):
            with pytest.raises(ApiError):
                search.execute_page(context, inputs)
    assert counts['retained'] == 0
    assert (rows(runtime), files(tmp_path)) == before


def test_aggregate_read_budget_applies_after_lookahead(workspace, tmp_path, monkeypatch):
    runtime, root = workspace
    texts = ['a a a', '\U0001f9ed' * 131071, '\U0001f9ed' * 131071 + 'xxx', 'z']
    refs = [captured(runtime, root, tmp_path / f'budget-{i}.txt', text)[0] for i, text in enumerate(texts)]
    sources = [source_for(runtime, ref) for ref in refs]
    expected = page([exact_match(sources[0], 0, 1, 'a')], sources[:3], 0, 1)
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts:
        assert search.search_capture_page(runtime, refs[:3], 'a', limit=1, context_chars=0) == expected
    assert counts['retained'] == 3  # exactly 1048576 selected UTF-8 bytes
    with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
        search.search_capture_page(runtime, refs, 'a', limit=1, context_chars=0)
    assert failure.value.error['code'] == 'size_limit'
    assert counts['retained'] == 4
    assert (rows(runtime), files(tmp_path)) == before
    assert search.search_capture_page(runtime, refs[:3], 'a', limit=1, context_chars=0) == expected


@pytest.mark.parametrize('damage', ['missing', 'corrupt'])
def test_later_storage_failure_retains_failure_and_recovers(workspace, tmp_path, monkeypatch, damage):
    runtime, root = workspace
    first, _ = captured(runtime, root, tmp_path / 'first.txt', 'a a a')
    later, _ = captured(runtime, root, tmp_path / 'later.txt', 'unmatched')
    sources = [source_for(runtime, ref) for ref in (first, later)]
    bad = later if damage == 'corrupt' else {**later, 'object': 'absent'}
    request = {'captures': [first, bad], 'query': 'a', 'limit': 1, 'context_chars': 0}
    nodes, _ = page_graph(runtime, root, request)
    if damage == 'corrupt':
        digest = sources[1]['sha256']
        with closing(sqlite3.connect(runtime.workspace.database)) as db, db:
            original = db.execute('SELECT body FROM source_bodies WHERE digest=?', (digest,)).fetchone()[0]
            trigger = db.execute("SELECT sql FROM sqlite_master WHERE name='source_bodies_no_update'").fetchone()[0]
            db.execute('DROP TRIGGER source_bodies_no_update')
            db.execute('UPDATE source_bodies SET body=? WHERE digest=?', (b'corrupt retained bytes', digest))
    genuine = runtime.read({'kind': 'capture', 'capture': bad})['error']
    assert genuine['code'] == ('integrity_error' if damage == 'corrupt' else 'capture_missing')
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts:
        assert evaluate(runtime, nodes['page']) == {'error': genuine}
    assert counts['retained'] == 2  # first page and lookahead already exist
    assert (rows(runtime), files(tmp_path)) == before
    original_command = {'id': 'failed-page', 'op': 'execution.submit', 'args': submission(runtime, nodes['page'])}
    failed = runtime.invoke(original_command)
    assert failed['disposition'] == 'accepted'
    terminal = runtime.inspect(failed['refs']['execution'])['body']
    assert (terminal['status'], terminal['outputs'], terminal['error']) == ('failed', None, genuine)
    assert runtime.read(output_request(failed))['error']['code'] == 'execution_unsuccessful'
    if damage == 'corrupt':
        with closing(sqlite3.connect(runtime.workspace.database)) as db, db:
            db.execute('UPDATE source_bodies SET body=? WHERE digest=?', (original, digest))
            db.execute(trigger)
    set_request(runtime, nodes['request'], {**request, 'captures': [first, later]})
    corrected = command(runtime, 'execution.submit', submission(runtime, nodes['page']), 'corrected-page')
    retained = runtime.read(output_request(corrected))
    assert retained['value'] == page([exact_match(sources[0], 0, 1, 'a')], sources, 0, 1)['value']
    assert retained['sources'][:2] == sources
    assert runtime.inspect(failed['refs']['execution'])['body'] == terminal
    runtime.close()
    with open_workspace(tmp_path / 'workspace') as reopened:
        before = rows(reopened), files(tmp_path)
        with measured(reopened, monkeypatch) as counts:
            assert reopened.invoke(original_command) == failed
            assert reopened.read(output_request(corrected)) == retained
            assert reopened.inspect(failed['refs']['execution'])['body'] == terminal
        assert counts['retained'] == 0
        assert (rows(reopened), files(tmp_path)) == before
        assert execution_count(reopened) == 2


def test_complete_page_budget_includes_lookahead_and_inherited_evidence(workspace, tmp_path, monkeypatch):
    runtime, root = workspace
    query = 'q' * 1024
    ref, _ = captured(runtime, root, tmp_path / 'many.txt', (query + ' ') * 17)
    empty, _ = captured(runtime, root, tmp_path / 'empty.txt', '')
    sources = [source_for(runtime, item) for item in (ref, empty)]
    request = {'captures': [ref, empty], 'query': query, 'limit': 16, 'context_chars': 0}
    nodes, definition = page_graph(runtime, root, request)
    set_request(runtime, nodes['request'], request)
    expected = page([exact_match(sources[0], i * 1025, i * 1025 + 1024, query) for i in range(16)],
        sources + evaluate(runtime, nodes['request'])['sources'] + [{'kind': 'definition', **definition}], 0, 16)
    # Pad valid public identities in real persisted rows, independently of search.
    # Main capture identity occurs in 16 matches plus Sources; the empty one once.
    padding, remainder = divmod(65536 - len(encode_json(expected)), 17)
    long_ref = {**ref, 'object': ref['object'] + 'p' * padding}
    extra_long = {**empty, 'object': empty['object'] + 'e' * remainder}
    over_ref = {**extra_long, 'object': extra_long['object'] + 'e'}
    with closing(sqlite3.connect(runtime.workspace.database)) as db, db:
        for old, new in ((ref, long_ref), (empty, extra_long), (empty, over_ref)):
            db.execute('INSERT INTO source_captures SELECT ?,file_id,digest,selection,parent,derivation '
                       'FROM source_captures WHERE id=?', (new['object'], old['object']))
    for source, new in zip(sources, (long_ref, extra_long)):
        source['ref'] = new
    request['captures'] = [long_ref, extra_long]
    set_request(runtime, nodes['request'], request)
    expected['sources'] = sources + evaluate(runtime, nodes['request'])['sources'] + [
        {'kind': 'definition', **definition}]
    assert len(encode_json(expected)) == 65536
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts:
        assert evaluate(runtime, nodes['page']) == expected
        # Duplicate inherited evidence consumes no extra budget.
        assert search.execute_page(SimpleNamespace(runtime=runtime, definition=definition),
            {'request': {'value': json_value(request), 'sources': expected['sources'] * 2}}) == {'value': expected}
    assert counts['retained'] == 4
    assert (rows(runtime), files(tmp_path)) == before
    succeeded = command(runtime, 'execution.submit', submission(runtime, nodes['page']), 'exact-page')
    assert runtime.read(output_request(succeeded)) == expected
    request['captures'] = [long_ref, over_ref]
    set_request(runtime, nodes['request'], request)
    over_expected = deepcopy(expected)
    over_expected['sources'][1]['ref'] = over_ref
    over_expected['sources'][2:] = evaluate(runtime, nodes['request'])['sources'] + [
        {'kind': 'definition', **definition}]
    assert len(encode_json(over_expected)) == 65537
    direct = search.search_capture_page(runtime, **request)
    assert direct['value'] == expected['value']
    assert len(encode_json(direct)) < 65536
    before = rows(runtime), files(tmp_path)
    assert evaluate(runtime, nodes['page'])['error']['code'] == 'size_limit'
    assert (rows(runtime), files(tmp_path)) == before
    failed = command(runtime, 'execution.submit', submission(runtime, nodes['page']), 'oversized-page')
    terminal = runtime.inspect(failed['refs']['execution'])['body']
    assert (terminal['status'], terminal['outputs'], terminal['error']['code']) == ('failed', None, 'size_limit')
    set_request(runtime, nodes['request'], {**request, 'limit': 15})
    corrected = command(runtime, 'execution.submit', submission(runtime, nodes['page']), 'smaller-page')
    corrected_value = {'matches': expected['value']['value']['matches'][:15], 'offset': 0, 'next_offset': 15}
    assert runtime.read(output_request(corrected))['value'] == json_value(corrected_value)
    assert runtime.inspect(failed['refs']['execution'])['body'] == terminal
    runtime.close()
    with open_workspace(tmp_path / 'workspace') as reopened:
        assert reopened.read(output_request(succeeded)) == expected
        assert reopened.read(output_request(corrected))['value'] == json_value(corrected_value)
        assert reopened.inspect(failed['refs']['execution'])['body'] == terminal


def test_65_matches_compose_preview_run_edit_and_reopen(workspace, tmp_path, monkeypatch):
    runtime, root = workspace
    first, _ = captured(runtime, root, tmp_path / 'frequent.txt', 'a ' * 64 + 'a')
    later, _ = captured(runtime, root, tmp_path / 'unmatched.txt', 'other')
    sources = [source_for(runtime, ref) for ref in (first, later)]
    with pytest.raises(ApiError) as failure:
        search.search_captures(runtime, [first], 'a', context_chars=0, max_matches=64)
    assert failure.value.error['code'] == 'size_limit'
    assert search.search_capture_page(runtime, [first], 'a', limit=64, context_chars=0) == page(
        [exact_match(sources[0], start, start + 1, 'a') for start in range(0, 128, 2)], sources[:1], 0, 64)
    request = {'captures': [first, later], 'query': 'a', 'context_chars': 0}
    nodes, definition = page_graph(runtime, root, request)
    expected = page([exact_match(sources[0], start, start + 1, 'a') for start in range(0, 64, 2)], sources, 0, 32)
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts:
        preview = evaluate(runtime, nodes['page'])
        assert preview['value'] == expected['value']
        assert evaluate(runtime, nodes['select'])['value'] == json_value('a')
        assert evaluate(runtime, nodes['encode'])['value'] == text_value('"a"')
    assert counts['retained'] == 6
    assert execution_count(runtime) == 0
    assert (rows(runtime), files(tmp_path)) == before
    producer = evaluate(runtime, nodes['request'])
    original_command = {'id': 'retain-first-page', 'op': 'execution.submit', 'args': submission(runtime, nodes['page'])}
    source_preimage = [row for row in rows(runtime) if row[0].startswith('source_')]
    receipt = runtime.invoke(original_command)
    assert receipt['error'] is None
    retained = runtime.read(output_request(receipt))
    assert retained == preview
    assert retained['sources'] == sources + producer['sources'] + [{'kind': 'definition', **definition}]
    occurrence = runtime.inspect(receipt['refs']['execution'])['body']
    assert occurrence['status'] == 'succeeded'
    assert occurrence['inputs'] == {'request': producer}
    assert occurrence['outputs'] == {'value': retained}
    assert occurrence['definition'] == definition
    closure = runtime.inspect(occurrence['closure'])['body']
    assert closure['nodes'][nodes['page']['object']]['definition']['implementation']['code'] == (
        runtime.inspect(definition['ref'])['body']['implementation']['code'])
    # Current originals can disappear; every subsequent explicit page uses captures.
    (tmp_path / 'frequent.txt').unlink()
    (tmp_path / 'unmatched.txt').write_bytes(b'changed current bytes')
    for offset, starts, next_offset in ((32, range(64, 128, 2), 64), (64, [128], None)):
        set_request(runtime, nodes['request'], {**request, 'offset': offset})
        expected_value = {'matches': [exact_match(sources[0], start, start + 1, 'a') for start in starts],
                          'offset': offset, 'next_offset': next_offset}
        new_page = command(runtime, 'execution.submit', submission(runtime, nodes['page']))
        assert runtime.read(output_request(new_page))['value'] == json_value(expected_value)
        assert runtime.read(output_request(receipt)) == retained
    assert execution_count(runtime) == 3
    assert [row for row in rows(runtime) if row[0].startswith('source_')] == source_preimage
    set_request(runtime, nodes['request'], {**request, 'query': 'absent'})
    assert evaluate(runtime, nodes['page'])['value'] == json_value({'matches': [], 'offset': 0, 'next_offset': None})
    assert execution_count(runtime) == 3
    runtime.close()
    with open_workspace(tmp_path / 'workspace') as reopened:
        before = rows(reopened), files(tmp_path)
        with measured(reopened, monkeypatch) as counts:
            assert reopened.read(output_request(receipt)) == retained
            assert reopened.invoke(original_command) == receipt
            assert reopened.inspect(receipt['refs']['execution'])['body'] == occurrence
        assert counts['retained'] == 0
        assert (rows(reopened), files(tmp_path)) == before
        assert execution_count(reopened) == 3
