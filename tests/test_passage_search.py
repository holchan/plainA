"""Literal passage behavior through installed code, real Runtime and SQLite."""

from contextlib import closing, contextmanager
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from plaina.api import ApiError
import plaina.node_library as library
import plaina.passage_search as search
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from test_node_library import (
    add, command, connect, edit, evaluate, execution_count, json_value,
    output_request, put, submission, text_value,
)


def rows(runtime):
    """Independent full SQL preimage, including schema and every owner's rows."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return [(name, schema, db.execute('SELECT * FROM "' + name + '" ORDER BY rowid').fetchall())
                for name, schema in tables]


def files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*')
            if p.is_file() and p.name != 'host.lock'
            and p.suffix not in ('.sqlite3', '.sqlite3-wal', '.sqlite3-shm')}


@contextmanager
def measured(runtime, monkeypatch):
    """Transparent delegation only: all reads and validations remain real."""
    counts = dict(public_capture=0, retained=0, current=0, publications=0)
    with monkeypatch.context() as patch:
        original = runtime.read
        def read(request):
            if request.get('kind') == 'capture':
                counts['public_capture'] += 1
            return original(request)
        patch.setattr(runtime, 'read', read)
        original_source = runtime.sources.read
        def source_read(request):
            if request.get('kind') == 'capture':
                counts['retained'] += 1
            return original_source(request)
        patch.setattr(runtime.sources, 'read', source_read)
        for method, key in (('_read_path', 'current'), ('retain', 'publications')):
            original_method = getattr(runtime.sources, method)
            def observed(*args, _original=original_method, _key=key, **kwargs):
                counts[_key] += 1
                return _original(*args, **kwargs)
            patch.setattr(runtime.sources, method, observed)
        yield counts
    assert counts['public_capture'] == counts['retained']
    assert counts['current'] == counts['publications'] == 0


def captured(runtime, root, path, text, selection=None):
    path.write_bytes(text.encode('utf-8'))
    file = command(runtime, 'file.reference', {'owner': root, 'path': str(path)})['refs']['file']
    args = {'file': file}
    if selection is not None:
        args['selection'] = selection
    return command(runtime, 'source.capture', args)['refs']['capture'], file


def publish_bytes(runtime, root, name, data):
    refs = command(runtime, 'file.create', {'owner': root, 'relative_path': name,
        'content': data.decode('utf-8'), 'encoding': 'utf-8', 'immutable': True})['refs']
    artifact = runtime.describe()['artifact_sha256']
    assert artifact is not None, 'Requires the installed candidate wheel'
    return {'source': refs['capture'], 'sha256': sha256(data).hexdigest(),
            'artifact_sha256': artifact, 'entrypoint': 'unused'}


def publish_module(runtime, root, module):
    candidate = Path(__file__).resolve().parents[1] / 'src' / 'plaina' / Path(module.__file__).name
    data = Path(module.__file__).read_bytes()
    assert data == candidate.read_bytes(), 'Installed module must match this candidate'
    assert Path(module.__file__).resolve() != candidate.resolve()
    return publish_bytes(runtime, root, Path(module.__file__).name, data)


@pytest.fixture
def workspace(tmp_path):
    with open_workspace(tmp_path / 'workspace') as runtime:
        root = command(runtime, 'composition.create', {'name': 'Retained passages'})['refs']['composition']
        (tmp_path / 'effect.txt').write_bytes(b'original effect sentinel\x00\r\n')
        yield runtime, root


@pytest.fixture
def passages(workspace, tmp_path):
    runtime, root = workspace
    first, file_a = captured(runtime, root, tmp_path / 'a.txt', 'beta beta')
    second, file_b = captured(runtime, root, tmp_path / 'b.txt',
        'beta outside|\U0001f9ed beta\r\nbeta e\u0301|beta outside', {'start': 13, 'end': 28})
    # Fixed digests from independently inspected original bytes, never excerpts.
    digest_a = '2676f6c0cf3a093b6fabb21ea58c699adf8100de80c193ac1120613bfa049654'
    digest_b = '399eb6f123e66694095ad5056c5df85f5414a2120d811c2c2d859425324ad985'
    sources = [
        {'kind': 'capture', 'ref': first, 'revision': digest_a, 'sha256': digest_a, 'encoding': 'utf-8'},
        {'kind': 'capture', 'ref': second, 'revision': digest_b, 'sha256': digest_b,
         'encoding': 'utf-8', 'selection': {'start': 13, 'end': 28}}]
    for ref, source in zip((first, second), sources):
        inspected = runtime.inspect(ref)
        assert inspected['revision'] == source['sha256']
        assert inspected['body']['sha256'] == source['sha256']
        assert inspected['body']['selection'] == source.get('selection')
    matches = [
        {'source': sources[0], 'start': 0, 'end': 4, 'excerpt_start': 0, 'excerpt_end': 5, 'excerpt': 'beta '},
        {'source': sources[0], 'start': 5, 'end': 9, 'excerpt_start': 4, 'excerpt_end': 9, 'excerpt': ' beta'},
        {'source': sources[1], 'start': 2, 'end': 6, 'excerpt_start': 1, 'excerpt_end': 7, 'excerpt': ' beta\r'},
        {'source': sources[1], 'start': 8, 'end': 12, 'excerpt_start': 7, 'excerpt_end': 13, 'excerpt': '\nbeta '}]
    expected = {'value': json_value({'matches': matches}), 'sources': sources}
    return [first, second], [file_a, file_b], expected


def test_exact_sources_offsets_detachment_and_no_write(workspace, passages, tmp_path, monkeypatch):
    runtime, _ = workspace
    refs, _, expected = passages
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts:
        actual = search.search_captures(runtime, refs, 'beta', context_chars=1)
        assert actual == expected
        assert search.search_captures(runtime, refs, 'outside')['value'] == json_value({'matches': []})
        assert search.search_captures(runtime, [], 'beta') == {'value': json_value({'matches': []}), 'sources': []}
    assert counts['retained'] == 4
    assert (rows(runtime), files(tmp_path)) == before
    actual['value']['value']['matches'][0]['source']['ref']['object'] = 'caller mutation'
    assert refs == [s['ref'] for s in expected['sources']]
    assert search.search_captures(runtime, refs, 'beta', context_chars=1) == expected


@pytest.mark.parametrize('text,query,offsets,excerpts', [
    ('aaaaa', 'aa', [(0, 2), (2, 4)], ['aa', 'aa']),
    ('x\r\ny', '\r\n', [(1, 3)], ['\r\n']),
    ('xalpha\r\nbetay', 'alpha\r\nbeta', [(1, 12)], ['alpha\r\nbeta']),
    ('a\x00b\x00', '\x00', [(1, 2), (3, 4)], ['\x00', '\x00']),
    ('\U0001f9ed e\u0301 \U0001f9ed', '\U0001f9ed', [(0, 1), (5, 6)], ['\U0001f9ed', '\U0001f9ed']),
    ('e\u0301 \u00e9', 'e\u0301', [(0, 2)], ['e\u0301']),
    ('Beta BETA', 'beta', [], []),
    ('[a].*? [a].*?', '[a].*?', [(0, 6), (7, 13)], ['[a].*?', '[a].*?']),
    ('', 'anything', [], []),
])
def test_literal_code_points(workspace, tmp_path, text, query, offsets, excerpts):
    runtime, root = workspace
    ref, _ = captured(runtime, root, tmp_path / 'literal.txt', text)
    result = search.search_captures(runtime, [ref], query, context_chars=0)
    matches = result['value']['value']['matches']
    assert [(m['start'], m['end']) for m in matches] == offsets
    assert [m['excerpt'] for m in matches] == excerpts
    assert [(m['excerpt_start'], m['excerpt_end']) for m in matches] == offsets
    assert len(result['sources']) == 1


def test_equal_bytes_distinct_identities_empty_selection_and_order(workspace, tmp_path):
    runtime, root = workspace
    a, file = captured(runtime, root, tmp_path / 'equal.txt', 'beta')
    b = command(runtime, 'source.capture', {'file': file})['refs']['capture']
    empty = command(runtime, 'source.capture', {'file': file, 'selection': {'start': 2, 'end': 2}})['refs']['capture']
    assert a != b
    result = search.search_captures(runtime, [b, empty, a], 'beta')
    assert [s['ref'] for s in result['sources']] == [b, empty, a]
    assert [m['source']['ref'] for m in result['value']['value']['matches']] == [b, a]
    assert result['sources'][0]['sha256'] == result['sources'][2]['sha256']
    assert result['sources'][1]['selection'] == {'start': 2, 'end': 2}


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


@pytest.mark.parametrize('field,value,code', [
    ('captures', (), 'invalid_selection'), ('captures', ListSubclass(), 'invalid_selection'),
    ('captures', [None], 'invalid_selection'), ('captures', [{}], 'invalid_selection'),
    ('captures', [{'workspace': 'w', 'object': ''}], 'invalid_selection'),
    ('captures', [{'workspace': 'w', 'object': 'o', 'extra': 1}], 'invalid_selection'),
    ('captures', [DictSubclass(workspace='w', object='o')], 'invalid_selection'),
    ('query', '', 'invalid_selection'), ('query', None, 'invalid_selection'),
    ('query', StringSubclass('beta'), 'invalid_selection'),
    ('query', '\ud800', 'invalid_utf8'), ('query', 'x' * 1025, 'size_limit'),
    ('query', '\U0001f9ed' * 257, 'size_limit'),
    ('context_chars', True, 'invalid_selection'), ('context_chars', IntSubclass(1), 'invalid_selection'),
    ('context_chars', 1.0, 'invalid_selection'), ('context_chars', -1, 'invalid_selection'),
    ('context_chars', 257, 'size_limit'), ('max_matches', False, 'invalid_selection'),
    ('max_matches', IntSubclass(1), 'invalid_selection'), ('max_matches', 1.0, 'invalid_selection'),
    ('max_matches', 0, 'invalid_selection'), ('max_matches', 65, 'size_limit'),
    ('extra', 'private request payload', 'invalid_selection'),
])
def test_preflight_rejects_before_any_read(workspace, passages, tmp_path, monkeypatch, field, value, code):
    runtime, _ = workspace
    request = {'captures': passages[0], 'query': 'beta'}
    request[field] = value
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts:
        with pytest.raises(ApiError) as failure:
            search.execute_search(SimpleNamespace(runtime=runtime),
                {'request': {'value': json_value(request), 'sources': []}})
    assert counts['retained'] == 0
    assert failure.value.error == {'code': code, 'message': 'Passage search rejected: ' + code,
                                   'refs': [], 'evidence': []}
    assert (rows(runtime), files(tmp_path)) == before


def test_all_refs_preflight_duplicates_and_detached_selection(workspace, passages, monkeypatch):
    runtime, _ = workspace
    ref = passages[0][0]
    for refs, code in (([ref, {'workspace': 'w'}], 'invalid_selection'),
                       ([ref, deepcopy(ref)], 'invalid_selection'),
                       ([{'workspace': 'w', 'object': str(i)} for i in range(17)], 'size_limit')):
        with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
            search.search_captures(runtime, refs, 'beta')
        assert counts['retained'] == 0
        assert failure.value.error['code'] == code
    refs = deepcopy(passages[0])
    original_read = runtime.read
    def mutate_after_read(request):
        observation = original_read(request)
        refs[1]['object'] = 'mutated after preflight'
        return observation
    with monkeypatch.context() as patch:
        patch.setattr(runtime, 'read', mutate_after_read)
        assert search.search_captures(runtime, refs, 'beta', context_chars=1) == passages[2]
    for kwargs in ({'query': ''}, {'context_chars': True}, {'max_matches': 0}):
        parameters = {'query': 'x', **kwargs}
        with pytest.raises(ApiError):
            search.search_captures(runtime, [], **parameters)


def test_direct_query_context_count_and_capture_limits(workspace, tmp_path, monkeypatch):
    runtime, root = workspace
    query = '\U0001f9ed' * 256  # exactly 1024 UTF-8 bytes
    ref, _ = captured(runtime, root, tmp_path / 'query.txt', 'z' * 300 + query + 'z' * 300)
    match = search.search_captures(runtime, [ref], query, context_chars=256, max_matches=1)['value']['value']['matches'][0]
    assert (match['start'], match['end'], match['excerpt_start'], match['excerpt_end']) == (300, 556, 44, 812)
    assert match['excerpt'] == 'z' * 256 + query + 'z' * 256
    many, _ = captured(runtime, root, tmp_path / 'count.txt', 'x ' * 64)
    assert len(search.search_captures(runtime, [many], 'x', context_chars=0)['value']['value']['matches']) == 64
    excess, _ = captured(runtime, root, tmp_path / 'excess.txt', 'x ' * 65)
    with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
        search.search_captures(runtime, [excess, ref], 'x', context_chars=0)
    assert failure.value.error['code'] == 'size_limit'
    assert counts['retained'] == 1  # stop at the first excess, before later reads
    with pytest.raises(ApiError) as failure:
        search.search_captures(runtime, [many], 'x', max_matches=63)
    assert failure.value.error['code'] == 'size_limit'
    refs = [captured(runtime, root, tmp_path / f'{i}.txt', '')[0] for i in range(16)]
    result = search.search_captures(runtime, refs, query)
    assert result['value'] == json_value({'matches': []})
    assert [s['ref'] for s in result['sources']] == refs


def execute_request(runtime, request):
    definition = {'ref': runtime.workspace.ref('search-definition'), 'revision': 'test-revision'}
    return search.execute_search(SimpleNamespace(runtime=runtime, definition=definition),
        {'request': {'value': json_value(request), 'sources': []}})


def test_exact_request_byte_depth_and_value_budgets(workspace, monkeypatch):
    runtime, _ = workspace
    # A legal exact Ref makes the whole request 65536 compact bytes. Its missing
    # identity reaches the real reader; one byte more is refused before any read.
    base = {'captures': [{'workspace': runtime.workspace.id, 'object': 'x'}], 'query': 'x'}
    padding = 65536 - len(encode_json(base))
    base['captures'][0]['object'] += 'x' * padding
    assert len(encode_json(base)) == 65536
    with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
        execute_request(runtime, base)
    assert counts['retained'] == 1
    assert failure.value.error['code'] == 'capture_missing'
    base['captures'][0]['object'] += 'x'
    with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
        execute_request(runtime, base)
    assert counts['retained'] == 0
    assert failure.value.error['code'] == 'size_limit'
    for depth, expected in ((16, 'invalid_selection'), (17, 'size_limit')):
        nested = None
        for _ in range(depth - 1):
            nested = [nested]
        with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
            execute_request(runtime, {'captures': [], 'query': 'x', 'extra': nested})
        assert counts['retained'] == 0
        assert failure.value.error['code'] == expected
    # Root + six keys/values + the empty captures container = seven occurrences;
    # extra's list itself is the seventh. Each null adds exactly one occurrence.
    for count, expected in ((8192, 'invalid_selection'), (8193, 'size_limit')):
        request = {'captures': [], 'query': 'x', 'extra': [None] * (count - 7)}
        assert len(encode_json(request, limits=Limits(max_values=count))) < 65536
        with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
            execute_request(runtime, request)
        assert counts['retained'] == 0
        assert failure.value.error['code'] == expected


def test_aggregate_selected_utf8_byte_limit(workspace, tmp_path, monkeypatch):
    runtime, root = workspace
    # Each real Runtime Observation fits its own limit, together exactly 1 MiB.
    half = '\U0001f9ed' * 131072
    a, _ = captured(runtime, root, tmp_path / 'large-a.txt', half)
    b, _ = captured(runtime, root, tmp_path / 'large-b.txt', half)
    one, _ = captured(runtime, root, tmp_path / 'one.txt', 'x')
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts:
        assert search.search_captures(runtime, [a, b], 'absent')['value'] == json_value({'matches': []})
    assert counts['retained'] == 2
    with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
        search.search_captures(runtime, [a, b, one], 'absent')
    assert counts['retained'] == 3
    assert failure.value.error['code'] == 'size_limit'
    assert (rows(runtime), files(tmp_path)) == before


def test_complete_output_byte_limit_includes_sources(workspace, tmp_path, monkeypatch):
    runtime, root = workspace
    # Sixteen matches repeat long literal queries. Independently calculate the
    # expected envelope size, then use identity padding in the real database
    # to place the complete response at the exact boundary and one byte over.
    ref, _ = captured(runtime, root, tmp_path / 'output.txt', ('q' * 1024 + ' ') * 16)
    inspected = runtime.inspect(ref)
    digest = inspected['body']['sha256']
    source = {'kind': 'capture', 'ref': ref, 'revision': digest, 'sha256': digest, 'encoding': 'utf-8'}
    expected = {'value': json_value({'matches': [
        {'source': source, 'start': i * 1025, 'end': i * 1025 + 1024,
         'excerpt_start': i * 1025, 'excerpt_end': i * 1025 + 1024, 'excerpt': 'q' * 1024}
        for i in range(16)]}), 'sources': [source]}
    # Public Ref strings need not have generated UUID lengths. A second no-match
    # capture lets its identity supply the remaining bytes exactly once.
    extra, _ = captured(runtime, root, tmp_path / 'no-match.txt', '')
    extra_source = runtime.read({'kind': 'capture', 'capture': extra})['sources'][0]
    expected['sources'].append(extra_source)
    padding, remainder = divmod(65536 - len(encode_json(expected)), 17)
    long_ref = {**ref, 'object': ref['object'] + 'p' * padding}
    extra_long = {**extra, 'object': extra['object'] + 'e' * remainder}
    for match in expected['value']['value']['matches']:
        match['source'] = {**source, 'ref': long_ref}
    expected['sources'][0] = {**source, 'ref': long_ref}
    expected['sources'][1] = {**extra_source, 'ref': extra_long}
    assert len(encode_json(expected)) == 65536
    # Independently authored retained rows with normal validated bodies. This is
    # a public Ref string boundary, not a storage or digest-validation substitute.
    with closing(sqlite3.connect(runtime.workspace.database)) as db, db:
        for old, new in ((ref, long_ref), (extra, extra_long)):
            db.execute('INSERT INTO source_captures SELECT ?,file_id,digest,selection,parent,derivation '
                       'FROM source_captures WHERE id=?', (new['object'], old['object']))
    assert search.search_captures(runtime, [long_ref, extra_long], 'q' * 1024, context_chars=0) == expected
    over_ref = {**extra_long, 'object': extra_long['object'] + 'e'}
    with closing(sqlite3.connect(runtime.workspace.database)) as db, db:
        db.execute('INSERT INTO source_captures SELECT ?,file_id,digest,selection,parent,derivation '
                   'FROM source_captures WHERE id=?', (over_ref['object'], extra['object']))
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
        search.search_captures(runtime, [long_ref, over_ref, ref], 'q' * 1024, context_chars=0)
    assert counts['retained'] == 2
    assert failure.value.error['code'] == 'size_limit'
    assert (rows(runtime), files(tmp_path)) == before


@pytest.mark.parametrize('kind,code', [
    ('missing', 'capture_missing'), ('foreign', 'missing_reference'), ('file', 'capture_missing'),
    ('instance', 'capture_missing'),
])
def test_later_read_refusals_have_no_partial_result_and_recover(
        workspace, passages, tmp_path, monkeypatch, kind, code):
    runtime, root = workspace
    refs, file_refs, expected = passages
    bad = {'missing': {'workspace': runtime.workspace.id, 'object': 'absent'},
           'foreign': {'workspace': 'foreign', 'object': refs[1]['object']},
           'file': file_refs[1], 'instance': root}[kind]
    before = rows(runtime), files(tmp_path)
    genuine = runtime.read({'kind': 'capture', 'capture': bad})['error']
    with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
        search.search_captures(runtime, [refs[0], bad], 'beta', context_chars=1)
    assert counts['retained'] == 2
    assert failure.value.error == genuine
    assert genuine['code'] == code
    assert (rows(runtime), files(tmp_path)) == before
    assert search.search_captures(runtime, refs, 'beta', context_chars=1) == expected


def test_real_digest_corruption_and_invalid_boundary_selection_fail_visibly(
        workspace, passages, tmp_path, monkeypatch):
    runtime, _ = workspace
    refs, _, expected = passages
    database = runtime.workspace.database
    digest = expected['sources'][1]['sha256']
    with closing(sqlite3.connect(database)) as db, db:
        original = db.execute('SELECT body FROM source_bodies WHERE digest=?', (digest,)).fetchone()[0]
        trigger = db.execute("SELECT sql FROM sqlite_master WHERE name='source_bodies_no_update'").fetchone()[0]
        db.execute('DROP TRIGGER source_bodies_no_update')
        db.execute('UPDATE source_bodies SET body=? WHERE digest=?', (b'corrupt retained bytes', digest))
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
        search.search_captures(runtime, refs, 'beta')
    assert counts['retained'] == 2
    assert failure.value.error['code'] == 'integrity_error'
    assert (rows(runtime), files(tmp_path)) == before
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('UPDATE source_bodies SET body=? WHERE digest=?', (original, digest))
        db.execute(trigger)
        capture_trigger = db.execute("SELECT sql FROM sqlite_master WHERE name='source_captures_no_update'").fetchone()[0]
        db.execute('DROP TRIGGER source_captures_no_update')
        # Negative bounds yield a malformed Source from an otherwise real read.
        db.execute('UPDATE source_captures SET selection=? WHERE id=?',
                   ('{"start":-1,"end":0}', refs[1]['object']))
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
        search.search_captures(runtime, refs, 'beta')
    assert counts['retained'] == 2
    assert failure.value.error['code'] == 'integrity_error'  # public Runtime schema refusal
    assert (rows(runtime), files(tmp_path)) == before
    with closing(sqlite3.connect(database)) as db, db:
        db.execute('UPDATE source_captures SET selection=? WHERE id=?',
                   ('{"start":13,"end":28}', refs[1]['object']))
        db.execute(capture_trigger)
    assert search.search_captures(runtime, refs, 'beta', context_chars=1) == expected


@pytest.mark.parametrize('damage,code', [
    ('wrong-value', 'invalid_selection'), ('missing-source', 'invalid_selection'),
    ('wrong-ref', 'invalid_selection'), ('wrong-kind', 'invalid_selection'),
    ('missing-digest', 'invalid_selection'), ('wrong-revision', 'invalid_selection'),
    ('bad-selection', 'invalid_selection'), ('extra-field', 'integrity_error'),
])
def test_invalid_boundary_observations_fail_after_real_delegated_read(
        workspace, tmp_path, monkeypatch, damage, code):
    runtime, root = workspace
    ref, _ = captured(runtime, root, tmp_path / 'boundary.txt', 'beta')
    original = runtime.sources.read
    def damaged(request):
        observation = original(request)
        if damage == 'wrong-value':
            observation['value'] = json_value('beta')
        elif damage == 'missing-source':
            observation['sources'] = []
        elif damage == 'extra-field':
            observation['extra'] = True
        else:
            source = observation['sources'][0]
            if damage == 'wrong-ref':
                source['ref'] = {**ref, 'object': 'different'}
            elif damage == 'wrong-kind':
                source['kind'] = 'file'
            elif damage == 'missing-digest':
                del source['sha256']
            elif damage == 'wrong-revision':
                source['revision'] = '0' * 64
            elif damage == 'bad-selection':
                source['selection'] = {'start': 5, 'end': 8}
        return observation
    before = rows(runtime), files(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(runtime.sources, 'read', damaged)
        with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
            search.search_captures(runtime, [ref], 'beta')
        assert counts['retained'] == 1
    assert failure.value.error['code'] == code
    assert (rows(runtime), files(tmp_path)) == before
    assert search.search_captures(runtime, [ref], 'beta')['value']['value']['matches'][0]['excerpt'] == 'beta'


def make_graph(runtime, root, request, sink_path):
    captured_search = publish_module(runtime, root, search)
    captured_library = publish_module(runtime, root, library)
    before = rows(runtime)
    body = search.passage_search_definition(captured_search)
    assert rows(runtime) == before
    assert body['state'] == {'schema': {'type': 'object', 'additionalProperties': False}, 'initial': {}}
    assert body['execution'] == {'behavior': 'read', 'effects': ['local_read']}
    assert body['defaults'] == {}
    assert body['ports'][0] == {'id': 'run', 'direction': 'in', 'mode': 'action',
                               'cardinality': 'one', 'type': {'type': 'null'}}
    assert body['ports'][1]['cardinality'] == 'one'
    assert body['ports'][1]['type']['properties']['value']['required'] == ['captures', 'query']
    assert body['ports'][2]['type']['properties']['value'] == {}
    assert body['implementation']['code'] == {**captured_search, 'entrypoint': 'execute_search'}
    captured_search['source']['object'] = 'mutated caller Code'
    assert body['implementation']['code']['source']['object'] != 'mutated caller Code'
    search_def = put(runtime, body)
    select_def = put(runtime, library.node_definition(captured_library, 'select'))
    encode_def = put(runtime, library.node_definition(captured_library, 'encode_json'))
    producer_source = b'''def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": state["value"]["value"]["request"]},
                      "sources": state["sources"]}}
'''
    producer_body = {
        'ports': [{**body['ports'][1], 'id': 'value', 'direction': 'out'}], 'defaults': {},
        'state': {'schema': {'type': 'object', 'required': ['request'], 'additionalProperties': False,
                             'properties': {'request': {'type': 'object'}}}, 'initial': {'request': request}},
        'execution': {'behavior': 'pure', 'effects': []},
        'implementation': {'kind': 'python', 'code': {
            **publish_bytes(runtime, root, 'request.py', producer_source), 'entrypoint': 'execute'}}}
    producer_def = put(runtime, producer_body)
    sink_source = b'''from pathlib import Path
def execute(context, inputs):
    target = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(target).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
'''
    sink_body = library.node_definition(captured_library, 'encode_json')
    sink_body['ports'][0]['type'] = deepcopy(sink_body['ports'][-1]['type'])
    sink_body['execution'] = {'behavior': 'explicit', 'effects': ['local_commit']}
    sink_body['implementation']['code'] = {
        **publish_bytes(runtime, root, 'sink.py', sink_source), 'entrypoint': 'execute'}
    sink_def = put(runtime, sink_body)
    nodes = edit(runtime, root, [add('request', producer_def), add('search', search_def),
        add('select', select_def, {'path': json_value(['matches', 3, 'excerpt'])}),
        add('encode', encode_def), add('sink', sink_def, {'sink': str(sink_path)}),
        connect('request', 'search', 'request'), connect('search', 'select'),
        connect('select', 'encode'), connect('encode', 'sink')])
    return nodes, search_def


def set_request(runtime, producer, request):
    command(runtime, 'state.compare_set', {'instance': producer,
        'expected_revision': runtime.inspect(producer)['body']['state_revision'], 'value': {'request': request}})


def test_node_output_budget_includes_request_and_definition_provenance(workspace, tmp_path, monkeypatch):
    runtime, root = workspace
    query = 'q' * 1024
    ref, _ = captured(runtime, root, tmp_path / 'budget.txt', (query + ' ') * 16)
    extra, _ = captured(runtime, root, tmp_path / 'budget-empty.txt', '')
    sources = [runtime.read({'kind': 'capture', 'capture': item})['sources'][0]
               for item in (ref, extra)]
    request = {'captures': [ref, extra], 'query': query, 'context_chars': 0}
    nodes, definition = make_graph(runtime, root, request, tmp_path / 'effect.txt')
    # Initial-state and edited-state revisions have different public lengths.
    set_request(runtime, nodes['request'], request)
    # The oracle describes authored text positions and public provenance, without
    # invoking search or duplicating its matching algorithm.
    expected = {'value': json_value({'matches': [
        {'source': sources[0], 'start': i * 1025, 'end': i * 1025 + 1024,
         'excerpt_start': i * 1025, 'excerpt_end': i * 1025 + 1024, 'excerpt': query}
        for i in range(16)]}), 'sources': sources + evaluate(runtime, nodes['request'])['sources']
        + [{'kind': 'definition', **definition}]}
    padding, remainder = divmod(65536 - len(encode_json(expected)), 17)
    long_ref = {**ref, 'object': ref['object'] + 'p' * padding}
    extra_long = {**extra, 'object': extra['object'] + 'e' * remainder}
    over_ref = {**extra_long, 'object': extra_long['object'] + 'e'}
    with closing(sqlite3.connect(runtime.workspace.database)) as db, db:
        for old, new in ((ref, long_ref), (extra, extra_long), (extra, over_ref)):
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
        assert evaluate(runtime, nodes['search']) == expected
    assert counts['retained'] == 2
    assert execution_count(runtime) == 0
    assert (rows(runtime), files(tmp_path)) == before
    # Request evidence may already contain searched capture or own definition
    # Sources. Repetition must not consume extra bytes or discard provenance.
    with measured(runtime, monkeypatch) as counts:
        duplicate_evidence = search.execute_search(SimpleNamespace(runtime=runtime, definition=definition),
            {'request': {'value': json_value(request), 'sources': expected['sources'] * 2}})
    assert duplicate_evidence == {'value': expected}
    assert counts['retained'] == 2
    assert (rows(runtime), files(tmp_path)) == before
    succeeded = command(runtime, 'execution.submit', submission(runtime, nodes['search']), 'budget-exact')
    assert runtime.inspect(succeeded['refs']['execution'])['body']['status'] == 'succeeded'
    assert runtime.read(output_request(succeeded)) == expected
    assert len(encode_json(runtime.read(output_request(succeeded)))) == 65536

    request['captures'] = [long_ref, over_ref]
    set_request(runtime, nodes['request'], request)
    over_expected = deepcopy(expected)
    over_expected['sources'][1]['ref'] = over_ref
    over_expected['sources'][2:] = evaluate(runtime, nodes['request'])['sources'] + [
        {'kind': 'definition', **definition}]
    assert len(encode_json(over_expected)) == 65537
    # The direct helper still fits: it does not inherit node provenance.
    direct = search.search_captures(runtime, **request)
    assert direct['value'] == expected['value']
    assert len(encode_json(direct)) < 65536
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts:
        refused = evaluate(runtime, nodes['search'])
    assert counts['retained'] == 2
    assert refused == {'error': {'code': 'size_limit', 'message': 'Passage search rejected: size_limit',
                                'refs': [], 'evidence': []}}
    assert (rows(runtime), files(tmp_path)) == before
    original_command = {'id': 'budget-over', 'op': 'execution.submit',
                        'args': submission(runtime, nodes['search'])}
    failed = runtime.invoke(original_command)
    assert failed['disposition'] == 'accepted'
    terminal = runtime.inspect(failed['refs']['execution'])['body']
    assert (terminal['status'], terminal['outputs'], terminal['error']) == ('failed', None, refused['error'])
    assert runtime.read(output_request(failed))['error']['code'] == 'execution_unsuccessful'
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts:
        assert runtime.invoke(original_command) == failed
    assert counts['retained'] == 0
    assert (rows(runtime), files(tmp_path)) == before
    request['captures'] = [long_ref, extra_long]
    set_request(runtime, nodes['request'], request)
    corrected = command(runtime, 'execution.submit', submission(runtime, nodes['search']), 'budget-corrected')
    corrected_expected = deepcopy(expected)
    corrected_expected['sources'][2:] = evaluate(runtime, nodes['request'])['sources'] + [
        {'kind': 'definition', **definition}]
    assert len(encode_json(corrected_expected)) == 65536
    assert runtime.read(output_request(corrected)) == corrected_expected
    assert runtime.inspect(failed['refs']['execution'])['body'] == terminal
    assert execution_count(runtime) == 3
    assert files(tmp_path) == before[1]
    runtime.close()
    with open_workspace(tmp_path / 'workspace') as reopened:
        assert reopened.read(output_request(succeeded)) == expected
        assert reopened.read(output_request(corrected)) == corrected_expected
        assert reopened.inspect(failed['refs']['execution'])['body'] == terminal
        assert reopened.read(output_request(failed))['error']['code'] == 'execution_unsuccessful'
        assert (tmp_path / 'effect.txt').read_bytes() == b'original effect sentinel\x00\r\n'


def test_encoded_excerpt_explicit_capture_survives_reopen(workspace, passages, tmp_path):
    runtime, root = workspace
    nodes, _ = make_graph(runtime, root, {'captures': passages[0], 'query': 'beta', 'context_chars': 1},
                          tmp_path / 'effect.txt')
    encoded = evaluate(runtime, nodes['encode'])
    assert encoded['value'] == text_value('"\\nbeta "')
    assert execution_count(runtime) == 0
    derived = command(runtime, 'file.create', {'owner': root, 'relative_path': 'excerpts/chosen.json',
        'content': encoded['value']['value'], 'encoding': 'utf-8', 'immutable': True})['refs']
    capture = command(runtime, 'source.capture', {'file': derived['file']})['refs']['capture']
    observation = runtime.read({'kind': 'capture', 'capture': capture})
    assert observation['value'] == text_value('"\\nbeta "')
    assert observation['sources'][0]['ref'] == capture
    assert capture not in passages[0]
    (tmp_path / 'a.txt').unlink()
    (tmp_path / 'b.txt').write_bytes(b'changed original')
    runtime.close()
    with open_workspace(tmp_path / 'workspace') as reopened:
        assert reopened.read({'kind': 'capture', 'capture': capture}) == observation
        assert execution_count(reopened) == 0


def test_edit_preview_deliberate_retention_replay_and_reopen(workspace, passages, tmp_path, monkeypatch):
    runtime, root = workspace
    refs, _, expected = passages
    request = {'captures': refs, 'query': 'beta', 'context_chars': 1}
    sink_path = tmp_path / 'effect.txt'
    nodes, definition = make_graph(runtime, root, request, sink_path)
    assert execution_count(runtime) == 0
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts:
        for _ in range(2):
            preview = evaluate(runtime, nodes['search'])
            assert preview['value'] == expected['value']
            assert preview['sources'][:2] == expected['sources']
            assert evaluate(runtime, nodes['select'])['value'] == json_value('\nbeta ')
            assert evaluate(runtime, nodes['encode'])['value'] == text_value('"\\nbeta "')
    assert counts['retained'] == 12
    assert execution_count(runtime) == 0
    assert (rows(runtime), files(tmp_path)) == before
    producer_before = evaluate(runtime, nodes['request'])
    state_revision = runtime.inspect(nodes['request'])['body']['state_revision']
    args = submission(runtime, nodes['search'])
    original_command = {'id': 'retain-search', 'op': 'execution.submit', 'args': args}
    source_preimage = [row for row in rows(runtime) if row[0].startswith('source_')]
    with measured(runtime, monkeypatch) as counts:
        receipt = runtime.invoke(original_command)
    assert receipt['disposition'] == 'accepted'
    assert counts['retained'] == 2
    retained = runtime.read(output_request(receipt))
    assert retained == preview
    occurrence = runtime.inspect(receipt['refs']['execution'])['body']
    assert occurrence['status'] == 'succeeded'
    assert occurrence['definition'] == definition
    assert occurrence['inputs'] == {'request': producer_before}
    assert occurrence['outputs'] == {'value': retained}
    assert occurrence['dispatch'] == 'not_dispatched'
    assert retained['sources'] == expected['sources'] + producer_before['sources'] + [
        {'kind': 'definition', **definition}]
    assert {'kind': 'state', 'ref': nodes['request'], 'revision': state_revision} in retained['sources']
    closure = runtime.inspect(occurrence['closure'])['body']
    assert closure['nodes'][nodes['search']['object']]['instance']['definition'] == definition
    assert closure['nodes'][nodes['search']['object']]['definition']['implementation']['code'] == (
        runtime.inspect(definition['ref'])['body']['implementation']['code'])
    assert execution_count(runtime) == 1
    assert [row for row in rows(runtime) if row[0].startswith('source_')] == source_preimage
    assert files(tmp_path) == before[1]
    # The effectful connected sink is real and can append if explicitly played.
    assert sink_path.read_bytes() == b'original effect sentinel\x00\r\n'
    set_request(runtime, nodes['request'], {**request, 'query': 'outside'})
    assert evaluate(runtime, nodes['search'])['value'] == json_value({'matches': []})
    assert execution_count(runtime) == 1
    second = command(runtime, 'execution.submit', submission(runtime, nodes['search']), 'new-query')
    assert runtime.read(output_request(second))['value'] == json_value({'matches': []})
    set_request(runtime, nodes['request'], {**request, 'captures': [refs[0]]})
    assert len(evaluate(runtime, nodes['search'])['value']['value']['matches']) == 2
    third = command(runtime, 'execution.submit', submission(runtime, nodes['search']), 'new-selection')
    assert len(runtime.read(output_request(third))['value']['value']['matches']) == 2
    assert runtime.read(output_request(receipt)) == retained
    (tmp_path / 'a.txt').write_bytes(b'changed current external source')
    (tmp_path / 'b.txt').unlink()
    runtime.close()
    # Current graph access preserves its public closed-owner refusal.
    assert evaluate(runtime, nodes['search'])['error']['code'] == 'interrupted'
    with open_workspace(tmp_path / 'workspace') as reopened:
        before = rows(reopened), files(tmp_path)
        with measured(reopened, monkeypatch) as counts:
            assert reopened.read(output_request(receipt)) == retained
            assert reopened.invoke(original_command) == receipt
        assert counts['retained'] == 0
        assert (rows(reopened), files(tmp_path)) == before
        assert reopened.inspect(receipt['refs']['execution'])['body'] == occurrence
        assert execution_count(reopened) == 3
        assert sink_path.read_bytes() == b'original effect sentinel\x00\r\n'
        assert evaluate(reopened, nodes['search'])['value'] == json_value({
            'matches': expected['value']['value']['matches'][:2]})
        conflicting = deepcopy(original_command)
        conflicting['args']['inputs'] = {'request': json_value({'captures': [], 'query': 'x'})}
        assert reopened.invoke(conflicting)['error']['code'] == 'command_conflict'
        assert execution_count(reopened) == 3


@pytest.mark.parametrize('scenario', ['empty_inputs', 'empty_selection', 'no_matches'])
def test_empty_current_observations_preserve_complete_preimages(
        workspace, passages, tmp_path, monkeypatch, scenario):
    runtime, root = workspace
    refs, file_refs, _ = passages
    if scenario == 'empty_inputs':
        refs = []
    elif scenario == 'empty_selection':
        refs = [command(runtime, 'source.capture', {'file': file_refs[0],
            'selection': {'start': 4, 'end': 4}})['refs']['capture']]
    request = {'captures': refs, 'query': 'absent'}
    nodes, _ = make_graph(runtime, root, request, tmp_path / 'effect.txt')
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts:
        direct = search.search_captures(runtime, refs, 'absent')
        current = evaluate(runtime, nodes['search'])
    assert direct['value'] == current['value'] == json_value({'matches': []})
    assert [source['ref'] for source in direct['sources']] == refs
    assert current['sources'][:len(refs)] == direct['sources']
    assert counts['retained'] == len(refs) * 2
    assert execution_count(runtime) == 0
    assert (rows(runtime), files(tmp_path)) == before


def test_pre_admission_refusals_accepted_failures_and_fresh_correction(workspace, passages, tmp_path):
    runtime, root = workspace
    refs, _, expected = passages
    nodes, definition = make_graph(runtime, root, {'captures': refs, 'query': 'beta'}, tmp_path / 'effect.txt')
    bare = edit(runtime, root, [add('bare', definition)])['bare']
    for identity, inputs, code in (
            ('missing-request', {}, 'missing_port'),
            ('wrong-tag', {'request': text_value('private payload')}, 'invalid_command'),
            ('wrong-object', {'request': json_value([])}, 'invalid_command')):
        receipt = runtime.invoke({'id': identity, 'op': 'execution.submit',
                                  'args': submission(runtime, bare, inputs)})
        assert receipt['disposition'] == 'rejected'
        assert receipt['error']['code'] == code
        assert receipt['refs'] == {}
        assert 'private payload' not in str(receipt)
        assert execution_count(runtime) == 0
    failures = []
    for index, (request, code) in enumerate((
            ({'captures': refs, 'query': ''}, 'invalid_selection'),
            ({'captures': refs, 'query': 'beta', 'max_matches': 1}, 'size_limit'),
            ({'captures': [refs[0], {'workspace': runtime.workspace.id, 'object': 'missing'}], 'query': 'beta'},
             'capture_missing'))):
        set_request(runtime, nodes['request'], request)
        receipt = command(runtime, 'execution.submit', submission(runtime, nodes['search']), f'failed-{index}')
        failed = runtime.inspect(receipt['refs']['execution'])['body']
        assert failed['status'] == 'failed'
        assert failed['outputs'] is None
        assert failed['error']['code'] == code
        assert runtime.read(output_request(receipt))['error']['code'] == 'execution_unsuccessful'
        failures.append((receipt, failed))
    set_request(runtime, nodes['request'], {'captures': refs, 'query': 'beta', 'context_chars': 1})
    success = command(runtime, 'execution.submit', submission(runtime, nodes['search']), 'corrected-request')
    assert runtime.read(output_request(success))['value'] == expected['value']
    assert execution_count(runtime) == 4
    assert (tmp_path / 'effect.txt').read_bytes() == b'original effect sentinel\x00\r\n'
    runtime.close()
    with open_workspace(tmp_path / 'workspace') as reopened:
        for receipt, failed in failures:
            assert reopened.inspect(receipt['refs']['execution'])['body'] == failed
            assert reopened.read(output_request(receipt))['error']['code'] == 'execution_unsuccessful'
        assert reopened.read(output_request(success))['value'] == expected['value']


def test_storage_refusal_preserves_preimages_direct_current_and_explicit(workspace, passages, tmp_path, monkeypatch):
    runtime, root = workspace
    refs, _, expected = passages
    nodes, _ = make_graph(runtime, root, {'captures': refs, 'query': 'beta', 'context_chars': 1}, tmp_path / 'effect.txt')
    class Journaled(RuntimeError):
        pass
    def pause(point):
        if point == 'journaled':
            raise Journaled()
    runtime.sources.checkpoint = pause
    with pytest.raises(Journaled):
        runtime.sources.handle('file.create', {'owner': root, 'relative_path': 'pending.txt',
            'content': 'pending original', 'encoding': 'utf-8', 'immutable': True}, operation_id='pending')
    runtime.sources.checkpoint = None
    before = rows(runtime), files(tmp_path)
    with measured(runtime, monkeypatch) as counts:
        with pytest.raises(ApiError) as failure:
            search.search_captures(runtime, refs, 'beta')
        assert failure.value.error['code'] == 'conflict'
        assert evaluate(runtime, nodes['search'])['error']['code'] == 'conflict'
    assert counts['retained'] == 2
    assert (rows(runtime), files(tmp_path)) == before
    failed = command(runtime, 'execution.submit', submission(runtime, nodes['search']), 'storage-refused')
    terminal = runtime.inspect(failed['refs']['execution'])['body']
    assert (terminal['status'], terminal['outputs'], terminal['error']['code']) == ('failed', None, 'conflict')
    assert [r for r in rows(runtime) if r[0].startswith('source_')] == [r for r in before[0] if r[0].startswith('source_')]
    assert files(tmp_path) == before[1]
    runtime.sources.recover()  # explicit existing storage recovery, never search-owned
    assert search.search_captures(runtime, refs, 'beta', context_chars=1) == expected
    success = command(runtime, 'execution.submit', submission(runtime, nodes['search']), 'after-storage-recovery')
    assert runtime.read(output_request(success))['value'] == expected['value']
    assert runtime.inspect(failed['refs']['execution'])['body'] == terminal


@pytest.mark.parametrize('inputs', [
    {}, {'request': {}}, {'request': {'value': text_value('x'), 'sources': []}},
    {'request': {'value': json_value({}), 'sources': []}},
    {'request': {'value': json_value({'captures': [], 'query': 'x'}), 'sources': []}, 'extra': None},
])
def test_leaf_envelope_refusals_precede_reads(workspace, monkeypatch, inputs):
    runtime, _ = workspace
    with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
        search.execute_search(SimpleNamespace(runtime=runtime), inputs)
    assert counts['retained'] == 0
    assert failure.value.error['code'] == 'invalid_selection'


@pytest.mark.parametrize('revision,code', [('\ud800', 'invalid_utf8'), ('x' * 1048576, 'size_limit')],
                         ids=['invalid-unicode', 'oversized-evidence'])
def test_request_evidence_is_validated_before_capture_reads(workspace, monkeypatch, revision, code):
    runtime, root = workspace
    inputs = {'request': {'value': json_value({'captures': [], 'query': 'x'}),
                          'sources': [{'kind': 'state', 'ref': root, 'revision': revision}]}}
    with measured(runtime, monkeypatch) as counts, pytest.raises(ApiError) as failure:
        search.execute_search(SimpleNamespace(runtime=runtime), inputs)
    assert counts['retained'] == 0
    assert failure.value.error == {'code': code, 'message': 'Passage search rejected: ' + code,
                                   'refs': [], 'evidence': []}
