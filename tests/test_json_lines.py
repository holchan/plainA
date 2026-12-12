"""Literal framing oracles and installed, retained Runtime composition evidence."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import math
from pathlib import Path
import sqlite3
import sys

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.json_lines as lines
import plaina.node_library as library
from plaina.processes import run_process
from plaina.runtime import open_workspace
import plaina.serialization as serialization
from plaina.sources import FileStore
from test_runtime import add, binding, command, definition, edit, page, port, put, saved, submit


def typed(actual, expected):
    """Equality alone conflates booleans, integers, floats and signed zero."""
    assert type(actual) is type(expected)
    assert actual == expected
    if type(expected) is float:
        assert math.copysign(1, actual) == math.copysign(1, expected)
    elif type(expected) is list:
        for a, e in zip(actual, expected, strict=True):
            typed(a, e)
    elif type(expected) is dict:
        assert list(actual) == list(expected)
        for key in expected:
            typed(actual[key], expected[key])


def reject(function, value, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        function(value)
    assert caught.value.error == {"code": code, "message": (
        "JSON Lines resource limit exceeded" if code == "size_limit" else "Invalid JSON Lines value"),
        "refs": [], "evidence": []}


@pytest.mark.parametrize("wire,expected", [
    ('{"id":"\u03b1","ok":false}\r\nnull\n[0,"a\\nb"]\n',
     [{"id": "\u03b1", "ok": False}, None, [0, "a\nb"]]),
    ('null', [None]), ('null\n', [None]), ('\r null\r\n', [None]),
    ('', []), ('[]\n', [[]]), ('""\n', [""]),
    ('false\nfalse\n0\n1.0\n-0.0\n0.0\n', [False, False, 0, 1.0, -0.0, 0.0]),
    ('{"__proto__":{"$ref":[null,{},[]]},"a/b.~":false}\n',
     [{"__proto__": {"$ref": [None, {}, []]}, "a/b.~": False}]),
    ('"\\u0000\\n"\n"\U0001f680e\u0301\u2028\u2029"\n',
     ["\0\n", "\U0001f680e\u0301\u2028\u2029"]),
    ('9007199254740993\n123456789012345678901234567890\n1e2\n-0\n',
     [9007199254740993, 123456789012345678901234567890, 100.0, 0]),
])
def test_literal_decode(wire, expected):
    typed(lines.decode_lines(wire), expected)


@pytest.mark.parametrize("records,wire", [
    ([{"n": 1}, False, "x\ny"], '{"n":1}\nfalse\n"x\\ny"\n'),
    ([], ''), ([None, None, [], {}], 'null\nnull\n[]\n{}\n'),
    ([{"z": 1, "a": -0.0}, True, 0.0, 9007199254740993],
     '{"z":1,"a":-0.0}\ntrue\n0.0\n9007199254740993\n'),
    (["\0", "\U0001f680e\u0301\u2028\u2029"],
     '"\\u0000"\n"\U0001f680e\u0301\u2028\u2029"\n'),
])
def test_literal_encode_and_detached_decode(records, wire):
    assert lines.encode_lines(records) == wire
    first = lines.decode_lines(wire)
    second = lines.decode_lines(wire)
    typed(first, records)
    typed(second, records)
    first.append("caller edit")
    typed(second, records)


def test_nested_results_and_leaf_outputs_do_not_share_caller_mutations():
    records = [{'nested': [False, None]}]
    wire = lines.encode_lines(records)
    records[0]['nested'].append('caller edit')
    assert wire == '{"nested":[false,null]}\n'
    observation = {'input': {'value': {'kind': 'text', 'value': wire}, 'sources': []}}
    first = lines.execute_decode(None, observation)
    second = lines.execute_decode(None, observation)
    first['value']['value'][0]['nested'].append('observation edit')
    typed(second, {'value': {'kind': 'json', 'value': [{'nested': [False, None]}]}})
    encoded = lines.execute_encode(None, {'input': {'value': second['value'], 'sources': []}})
    second['value']['value'].clear()
    assert encoded == {'value': {'kind': 'text', 'value': '{"nested":[false,null]}\n'}}


@pytest.mark.parametrize("wire", [
    '\n', ' \t\r', 'null\n\n', 'null\n \t\r\n', '\ufeffnull',
    'null\n\ufeffnull', 'null\rfalse', 'null false', '[1,\n2]',
    '"raw\nnewline"', '"raw\0NUL"', 'null\n{"a":1,"\\u0061":2}',
    'null\nNaN', 'null\nInfinity', 'null\n1e400', 'null\n{"bad":}',
    'null\n"\\ud800"', 'null\n"\udfff"', 'null\n{}[]',
    'null\u2028false', 'null\u2029false',
])
def test_invalid_later_records_are_atomic_and_correctable(wire):
    previous = lines.decode_lines('{"old":[false]}\n')
    reject(lines.decode_lines, wire)
    typed(lines.decode_lines('null\n{"a":2}\n'), [None, {"a": 2}])
    typed(previous, [{"old": [False]}])


class StringSubclass(str):
    pass


class ListSubclass(list):
    pass


@pytest.mark.parametrize("value", [None, False, 0, b'null', [], {}, StringSubclass('null')])
def test_decode_requires_builtin_string(value):
    reject(lines.decode_lines, value)


@pytest.mark.parametrize("value", [None, False, 'null', (), {}, ListSubclass([None]),
    [StringSubclass('x')], [{StringSubclass('key'): 0}], [float('nan')],
    [float('inf')], [float('-inf')], [b'x'], [{1: 'x'}], ['\ud800'],
    [{'nested': [object()]}]])
def test_encode_requires_complete_builtin_json_list(value):
    prior = lines.encode_lines([{"old": [None]}])
    reject(lines.encode_lines, value)
    assert lines.encode_lines([{"corrected": False}]) == '{"corrected":false}\n'
    assert prior == '{"old":[null]}\n'


def test_cycles_and_nested_subclasses_are_rejected():
    cyclic = []
    cyclic.append(cyclic)
    reject(lines.encode_lines, cyclic)
    for value in [ListSubclass(), type('DictSubclass', (dict,), {})(),
                  type('IntSubclass', (int,), {})(1), type('FloatSubclass', (float,), {})(1)]:
        reject(lines.encode_lines, [value])


def test_source_bytes_and_aggregate_bytes_are_separate_inclusive_limits():
    # Source whitespace is budgeted even though it does not survive decoding.
    typed(lines.decode_lines('null' + ' ' * 65532), [None])
    reject(lines.decode_lines, 'null' + ' ' * 65533, 'size_limit')
    # The aggregate ["..."] adds four bytes; the record plus LF adds three.
    value = '\u00e9' * 32766  # 65532 payload bytes, aggregate exactly 65536.
    assert lines.encode_lines([value]) == '"' + value + '"\n'
    assert len(lines.encode_lines([value]).encode('utf-8')) == 65535
    typed(lines.decode_lines('"' + value + '"\n'), [value])
    reject(lines.encode_lines, [value + 'a'], 'size_limit')
    # A 65536-byte wire already needs a 65537-byte aggregate; 65537 is over both.
    reject(lines.encode_lines, [value + 'aa'], 'size_limit')
    reject(lines.decode_lines, '"' + value + 'a"', 'size_limit')
    # Cumulative aggregate excess even though each record is independently small.
    reject(lines.encode_lines, ['x' * 32765, 'y' * 32765], 'size_limit')
    reject(lines.decode_lines, '"' + 'x' * 32765 + '"\n"' + 'y' * 32765 + '"', 'size_limit')
    # Escaping grows output well beyond the small supplied Unicode payload.
    reject(lines.encode_lines, ['\0' * 10923], 'size_limit')


def test_exact_record_and_aggregate_value_boundaries():
    typed(lines.decode_lines('0\n' * 1024), [0] * 1024)
    assert lines.encode_lines([0] * 1024) == '0\n' * 1024
    reject(lines.decode_lines, '0\n' * 1025, 'size_limit')
    reject(lines.encode_lines, [0] * 1025, 'size_limit')
    # Outer list + two record arrays + their scalar children = 16384.
    records = [[0] * 8190, [1] * 8191]
    wire = '[' + '0,' * 8189 + '0]\n[' + '1,' * 8190 + '1]\n'
    typed(lines.decode_lines(wire), records)
    assert lines.encode_lines(records) == wire
    reject(lines.decode_lines, wire[:-2] + ',1]\n', 'size_limit')
    reject(lines.encode_lines, [records[0], records[1] + [1]], 'size_limit')


def test_exact_aggregate_depth_and_number_conversion_boundaries():
    nested = 0
    for _ in range(15):
        nested = [nested]
    wire = '[' * 15 + '0' + ']' * 15 + '\n'
    typed(lines.decode_lines(wire), [nested])
    assert lines.encode_lines([nested]) == wire
    reject(lines.decode_lines, '[' + wire[:-1] + ']\n', 'size_limit')
    reject(lines.encode_lines, [[nested]], 'size_limit')
    # Respect the interpreter's real conversion guard without changing it.
    digits = sys.get_int_max_str_digits()
    assert digits > 0
    reject(lines.decode_lines, '9' * (digits + 1), 'size_limit')
    reject(lines.encode_lines, [10 ** digits], 'size_limit')


def test_decode_stops_at_first_excess_before_parsing_later_records(monkeypatch):
    delegated = lines.decode_json
    seen = []

    def observe(value, **kwargs):
        seen.append(value)
        return delegated(value, **kwargs)

    monkeypatch.setattr(lines, 'decode_json', observe)
    reject(lines.decode_lines, '0\n' * 1024 + 'sensitive-invalid', 'size_limit')
    assert seen == ['0'] * 1024
    seen.clear()
    wire = '[' + '0,' * 8190 + '0]\n'
    reject(lines.decode_lines, wire + wire + 'sensitive-invalid', 'size_limit')
    assert seen == [wire[:-1], wire[:-1]]


def test_aggregate_byte_excess_stops_before_a_later_malformed_record(monkeypatch):
    delegated = lines.decode_json
    seen = []

    def observe(value, **kwargs):
        seen.append(value)
        return delegated(value, **kwargs)

    monkeypatch.setattr(lines, 'decode_json', observe)
    # 1e3 normalizes to 1000.0. The first aggregate fits; the second record
    # exceeds it, while the total input still fits and contains a third record.
    first = '"' + 'x' * 65526 + '"'
    reject(lines.decode_lines, first + '\n1e3\nbad', 'size_limit')
    assert seen == [first, '1e3']


def test_declarations_are_detached_and_use_existing_envelopes():
    code = {"source": {"workspace": "unit", "object": "source"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    decode = lines.json_lines_definition(code, 'decode')
    encode = lines.json_lines_definition(code, 'encode')
    existing_decode = library.node_definition(code, 'decode_json')
    existing_encode = library.node_definition(code, 'encode_json')
    assert decode['ports'] == existing_decode['ports']
    assert encode['ports'][0]['type'] == existing_encode['ports'][0]['type']
    assert decode['ports'][-1]['type'] == encode['ports'][0]['type']
    assert encode['ports'][-1] == existing_encode['ports'][-1]
    for operation, body in [('decode', decode), ('encode', encode)]:
        assert body['defaults'] == {}
        assert body['state'] == {'schema': {'type': 'object', 'additionalProperties': False}, 'initial': {}}
        assert body['execution'] == {'behavior': 'pure', 'effects': []}
        assert body['implementation'] == {'kind': 'python', 'code': {**original, 'entrypoint': 'execute_' + operation}}
    decode['ports'][0]['type']['properties']['kind']['const'] = 'mutated'
    decode['implementation']['code']['source']['object'] = 'mutated'
    assert code == original
    assert lines.json_lines_definition(code, 'decode')['ports'] == existing_decode['ports']
    for operation in ('decode_json', 'encode_json', '', None, [], StringSubclass('decode')):
        with pytest.raises(ApiError) as caught:
            lines.json_lines_definition(code, operation)
        assert caught.value.error['code'] == 'invalid_declaration'


def rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute('SELECT count(*) FROM executions').fetchone()[0]


def publish(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()['artifact_sha256']
    assert artifact is not None, 'An isolated installed wheel is required'
    installed = Path(module.__file__).resolve()
    candidate = Path(__file__).resolve().parents[1] / 'src' / 'plaina' / installed.name
    assert installed != candidate
    data = installed.read_bytes()
    assert data == candidate.read_bytes(), 'Installed source differs from candidate'
    file = command(runtime, 'file.reference', {'owner': root, 'path': str(installed)})['refs']['file']
    capture = command(runtime, 'source.capture', {'file': file})['refs']['capture']
    assert runtime.read({'kind': 'capture', 'capture': capture})['value'] == {'kind': 'text', 'value': data.decode('utf-8')}
    return {'source': capture, 'sha256': hashlib.sha256(data).hexdigest(),
            'artifact_sha256': artifact, 'entrypoint': 'unused'}


def change_text(runtime, node, text):
    return command(runtime, 'state.compare_set', {'instance': node,
        'expected_revision': runtime.inspect(node)['body']['state_revision'], 'value': {'text': text}})


def request(runtime, node, identity, inputs=None):
    return {'id': identity, 'op': 'execution.submit', 'args': {
        'target': {'node': node, 'port': 'run'}, 'inputs': inputs or {}, 'parent': None,
        'expected_definition': runtime.inspect(node)['body']['definition']['revision']}}


def graph(runtime, sink_path, wire):
    root = page(runtime)
    captured = publish(runtime, root, lines)
    lib_code = publish(runtime, root, library)
    text_code = publish(runtime, root, importlib.import_module('plaina.text'))
    declarations = {}
    for operation in ('decode', 'encode'):
        body = lines.json_lines_definition(captured, operation)
        declarations[operation] = put(runtime, body)
        # Publish the factories as supplied: no schema specialization or adapter.
        assert runtime.inspect(declarations[operation]['ref'])['body'] == body
    declarations.update({op: put(runtime, library.node_definition(lib_code, op)) for op in ('select', 'encode_json')})
    declarations['text'] = put(runtime, text_definition(text_code))
    sink = definition(runtime, runtime.sources, '''
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port('run', 'in', action=True), port('input', 'in'), port('value')],
        behavior='explicit', effects=['local_commit'])
    # A real explicit producer remains addressable but is never implicitly run.
    refs = edit(runtime, root, [
        add('text', declarations['text'], initial={'text': wire}),
        add('decode', declarations['decode']), add('encode', declarations['encode']),
        add('from_explicit', declarations['decode']),
        add('select', declarations['select'], {'path': {'kind': 'json', 'value': [0, 'id']}}),
        add('encode_json', declarations['encode_json']), add('sink', sink, {'sink': str(sink_path)}),
        add('producer', sink, {'sink': str(sink_path), 'input': {'kind': 'text', 'value': wire}}),
        binding(('text', 'value'), ('decode', 'input')),
        binding(('decode', 'value'), ('select', 'input')),
        binding(('select', 'value'), ('encode_json', 'input')),
        binding(('producer', 'value'), ('from_explicit', 'input')),
        binding(('decode', 'value'), ('encode', 'input')),
        binding(('encode', 'value'), ('sink', 'input'))])['refs']
    assert occurrences(runtime) == 0 and not sink_path.exists()
    return root, refs, declarations


def test_installed_composition_retains_consumed_sources_reopens_and_replays(tmp_path, monkeypatch):
    workspace, sink = tmp_path / 'workspace', tmp_path / 'sink.bin'
    wire = '{"id":"\u03b1","ok":false}\r\nnull\n[0,"a\\nb"]\n'
    expected = [{'id': '\u03b1', 'ok': False}, None, [0, 'a\nb']]
    normalized = '{"id":"\u03b1","ok":false}\nnull\n[0,"a\\nb"]\n'
    delegated = serialization.decode_json
    evaluations = []

    def observe(value, **kwargs):
        evaluations.append(1)
        return delegated(value, **kwargs)

    monkeypatch.setattr(serialization, 'decode_json', observe)
    with open_workspace(workspace) as runtime:
        root, refs, declarations = graph(runtime, sink, wire)
        # Editing through the public state boundary also creates no occurrence.
        change_text(runtime, refs['text'], wire)
        state_revision = runtime.inspect(refs['text'])['body']['state_revision']
        before = rows(runtime)
        for _ in range(3):
            assert runtime.evaluate({'node': refs['select'], 'port': 'value'})['value'] == {'kind': 'json', 'value': '\u03b1'}
            assert runtime.evaluate({'node': refs['encode_json'], 'port': 'value'})['value'] == {'kind': 'text', 'value': '"\u03b1"'}
            typed(runtime.evaluate({'node': refs['decode'], 'port': 'value'})['value']['value'], expected)
            assert runtime.evaluate({'node': refs['encode'], 'port': 'value'})['value'] == {'kind': 'text', 'value': normalized}
            assert runtime.evaluate({'node': refs['from_explicit'], 'port': 'value'})['error']['code'] == 'activation_required'
        assert rows(runtime) == before
        assert occurrences(runtime) == 0 and not sink.exists()
        assert evaluations
        requests = [request(runtime, refs[op], 'capture-' + op) for op in ('decode', 'encode')]
        receipts = [runtime.invoke(req) for req in requests]
        originals = [saved(runtime, receipt) for receipt in receipts]
        evidence = [runtime.inspect(receipt['refs']['execution'])['body'] for receipt in receipts]
        assert originals[0]['value'] == {'kind': 'json', 'value': expected}
        assert originals[1]['value']['value'].encode('utf-8') == normalized.encode('utf-8')
        base_sources = [{'kind': 'state', 'ref': refs['text'], 'revision': state_revision},
                        {'kind': 'definition', **declarations['text']}]
        consumed_text = evidence[0]['inputs']['input']
        assert consumed_text['value'] == {'kind': 'text', 'value': wire}
        digest = hashlib.sha256(wire.encode('utf-8')).hexdigest()
        capture = consumed_text['sources'][-1]
        assert consumed_text['sources'] == base_sources + [{
            'kind': 'capture', 'ref': capture['ref'], 'revision': digest,
            'sha256': digest, 'encoding': 'utf-8'}]
        assert runtime.read({'kind': 'capture', 'capture': capture['ref']}) == {
            'value': {'kind': 'text', 'value': wire}, 'sources': [capture]}
        assert originals[0]['sources'] == consumed_text['sources'] + [{'kind': 'definition', **declarations['decode']}]
        assert evidence[1]['inputs'] == {'input': {'value': {'kind': 'json', 'value': expected},
            # Only a directly consumed text input gains a text capture. The
            # encoder consumes JSON from a fresh pure evaluation of Decode.
            'sources': base_sources + [{'kind': 'definition', **declarations['decode']}]}}
        assert originals[1]['sources'] == evidence[1]['inputs']['input']['sources'] + [{'kind': 'definition', **declarations['encode']}]
        for op, execution in zip(('decode', 'encode'), evidence, strict=True):
            assert execution['status'] == 'succeeded' and execution['parent'] is None
            assert execution['target'] == {'node': refs[op], 'port': 'run'}
            assert set(execution['outputs']) == {'value'}
            declared = runtime.inspect(declarations[op]['ref'])['body']['implementation']['code']
            source = runtime.read({'kind': 'capture', 'capture': declared['source']})
            assert source['value']['value'].encode('utf-8') == Path(lines.__file__).read_bytes()
            assert declared['sha256'] == hashlib.sha256(Path(lines.__file__).read_bytes()).hexdigest()
            assert declared['artifact_sha256'] == runtime.describe()['artifact_sha256']
        assert occurrences(runtime) == 2 and not sink.exists()
        change_text(runtime, refs['text'], '{"id":"later"}\nfalse\n')
        assert runtime.evaluate({'node': refs['select'], 'port': 'value'})['value'] == {'kind': 'json', 'value': 'later'}
        later = [submit(runtime, refs[op], 'later-' + op) for op in ('decode', 'encode')]
        assert saved(runtime, later[0])['value'] == {'kind': 'json', 'value': [{'id': 'later'}, False]}
        assert saved(runtime, later[1])['value'] == {'kind': 'text', 'value': '{"id":"later"}\nfalse\n'}
        assert occurrences(runtime) == 4 and not sink.exists()
    with open_workspace(workspace) as runtime:
        before, count = rows(runtime), len(evaluations)
        for receipt, req, original, execution in zip(receipts, requests, originals, evidence, strict=True):
            assert saved(runtime, receipt) == original
            assert runtime.invoke(req) == receipt
            assert runtime.inspect(receipt['refs']['execution'])['body'] == execution
        assert saved(runtime, later[1])['value'] == {'kind': 'text', 'value': '{"id":"later"}\nfalse\n'}
        conflict = deepcopy(requests[0])
        conflict['args']['inputs'] = {'input': {'kind': 'text', 'value': 'false'}}
        assert runtime.invoke(conflict)['error']['code'] == 'command_conflict'
        assert rows(runtime) == before and len(evaluations) == count
        assert occurrences(runtime) == 4 and not sink.exists()


@pytest.mark.parametrize('operation,wrong,registered', [
    ('decode', {'kind': 'json', 'value': []}, True),
    ('encode', {'kind': 'text', 'value': 'null'}, True),
    ('encode', {'kind': 'json'}, False),
    ('decode', {'kind': 'text', 'value': None}, False)])
def test_actual_pre_admission_refuses_missing_and_wrong_tagged_inputs(tmp_path, operation, wrong, registered):
    with open_workspace(tmp_path / 'workspace') as runtime:
        root = page(runtime)
        declaration = put(runtime, lines.json_lines_definition(publish(runtime, root, lines), operation))
        node = edit(runtime, root, [add('leaf', declaration)])['refs']['leaf']
        # Invalid Value envelopes fail command validation before registration;
        # valid Values with the wrong tag reach port validation and retain a refusal.
        for inputs, code, retained in [({}, 'missing_port', True),
                                       ({'input': wrong}, 'invalid_command', registered)]:
            before = rows(runtime)
            receipt = runtime.invoke(request(runtime, node, 'refuse-' + code, inputs))
            assert receipt['disposition'] == 'rejected' and receipt['error']['code'] == code
            assert receipt['refs'] == {} and occurrences(runtime) == 0
            after = rows(runtime)
            for table in before.keys() - {'commands', 'receipts'}:
                assert after[table] == before[table]
            assert len(after['commands']) == len(before['commands']) + int(retained)
            assert len(after['receipts']) == len(before['receipts']) + int(retained)
            replay_before = rows(runtime)
            assert runtime.invoke(request(runtime, node, 'refuse-' + code, inputs)) == receipt
            assert rows(runtime) == replay_before


def test_generic_encode_admits_non_arrays_but_retains_transformation_failures(tmp_path):
    workspace = tmp_path / 'workspace'
    failures = []
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        declaration = put(runtime, lines.json_lines_definition(publish(runtime, root, lines), 'encode'))
        node = edit(runtime, root, [add('encode', declaration)])['refs']['encode']
        for index, value in enumerate((None, False, 0, 'text', {'record': 1})):
            before = rows(runtime)
            req = request(runtime, node, 'non-array-' + str(index),
                          {'input': {'kind': 'json', 'value': value}})
            receipt = runtime.invoke(req)
            assert receipt['disposition'] == 'accepted' and receipt['error'] is None
            failure = runtime.inspect(receipt['refs']['execution'])['body']
            assert failure['inputs']['input']['value'] == {'kind': 'json', 'value': value}
            assert failure['status'] == 'failed' and failure['outputs'] is None
            assert failure['error'] == {'code': 'invalid_command',
                'message': 'Invalid JSON Lines value', 'refs': [], 'evidence': []}
            assert saved(runtime, receipt)['error']['code'] == 'execution_unsuccessful'
            assert occurrences(runtime) == index + 1
            failures.append((req, receipt, failure))
            after = rows(runtime)
            assert after != before
            assert runtime.invoke(req) == receipt
            assert rows(runtime) == after
        accepted = runtime.invoke(request(runtime, node, 'array',
                                  {'input': {'kind': 'json', 'value': [None, False]}}))
        assert accepted['disposition'] == 'accepted'
        assert saved(runtime, accepted)['value'] == {'kind': 'text', 'value': 'null\nfalse\n'}
        assert occurrences(runtime) == 6
    with open_workspace(workspace) as runtime:
        before = rows(runtime)
        for req, receipt, failure in failures:
            assert runtime.inspect(receipt['refs']['execution'])['body'] == failure
            assert runtime.invoke(req) == receipt
            assert saved(runtime, receipt)['error']['code'] == 'execution_unsuccessful'
        assert saved(runtime, accepted)['value'] == {'kind': 'text', 'value': 'null\nfalse\n'}
        assert rows(runtime) == before and occurrences(runtime) == 6


@pytest.mark.parametrize('operation,bad,good,expected,error', [
    ('decode', 'null\n{"private-marker":}', 'null\nfalse\n', [None, False], 'invalid_command'),
    ('encode', '["' + '\\u0000' * 10923 + '"]\n', '["corrected"]\n', '"corrected"\n', 'size_limit'),
    ('encode', 'null', '[null,false]', 'null\nfalse\n', 'invalid_command'),
    ('encode', '{"private-marker":1}', '["corrected"]', '"corrected"\n', 'invalid_command'),
], ids=['malformed-later-record', 'escaped-output-excess', 'non-array-null', 'non-array-object'])
def test_transformation_failure_is_accepted_with_null_outputs_then_correctable(
        tmp_path, operation, bad, good, expected, error):
    workspace, sink = tmp_path / 'workspace', tmp_path / 'sink.bin'
    with open_workspace(workspace) as runtime:
        if operation == 'decode':
            root, refs, _ = graph(runtime, sink, bad)
            node, producer = refs['decode'], refs['text']
        else:
            root = page(runtime)
            text = put(runtime, text_definition(publish(runtime, root, importlib.import_module('plaina.text'))))
            json_body = library.node_definition(publish(runtime, root, library), 'decode_json')
            json_decode = put(runtime, json_body)
            encode = put(runtime, lines.json_lines_definition(publish(runtime, root, lines), 'encode'))
            refs = edit(runtime, root, [add('text', text, initial={'text': bad}), add('json', json_decode),
                add('encode', encode), binding(('text', 'value'), ('json', 'input')),
                binding(('json', 'value'), ('encode', 'input'))])['refs']
            node, producer = refs['encode'], refs['text']
        failed_request = request(runtime, node, 'failed')
        failed = runtime.invoke(failed_request)
        assert failed['disposition'] == 'accepted' and failed['error'] is None
        failure = runtime.inspect(failed['refs']['execution'])['body']
        assert failure['status'] == 'failed' and failure['outputs'] is None
        assert failure['error']['code'] == error
        assert 'private-marker' not in str(failure['error'])
        assert saved(runtime, failed)['error']['code'] == 'execution_unsuccessful'
        change_text(runtime, producer, good)
        recovered = submit(runtime, node, 'corrected')
        typed(saved(runtime, recovered)['value']['value'], expected)
        assert runtime.inspect(failed['refs']['execution'])['body'] == failure
        before = rows(runtime)
        assert runtime.invoke(failed_request) == failed
        assert rows(runtime) == before
        assert occurrences(runtime) == 2 and not sink.exists()
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(failed['refs']['execution'])['body'] == failure
        typed(saved(runtime, recovered)['value']['value'], expected)


@pytest.mark.parametrize('exit_code,timeout', [(0, 5), (23, 5), (None, 0.5)],
                         ids=['successful-process', 'nonzero-process', 'timed-out-process'])
def test_real_bounded_machine_output_is_supplied_explicitly_and_never_relaunched(
        tmp_path, exit_code, timeout):
    child = tmp_path / 'emit.py'
    child.write_text('''from pathlib import Path
import os
with Path("calls.bin").open("ab") as stream:
    stream.write(b"one-call\\n")
os.write(1, b'{"id":"machine","ok":false}\\nnull\\n')
''' + ("import time; time.sleep(30)\n" if exit_code is None
       else 'raise SystemExit(' + str(exit_code) + ')\n'), encoding='utf-8')
    result = run_process([sys.executable, '-I', str(child)], cwd=tmp_path,
                         timeout=timeout, stdout_limit=4096, stderr_limit=4096)
    if exit_code is None:
        assert result['outcome'] == 'timed_out' and result['timed_out'] is True
    else:
        assert result['outcome'] == 'exited' and result['returncode'] == exit_code
    assert result['output_complete'] is True and result['stdout_truncated'] is False
    assert result['stdout'] == '{"id":"machine","ok":false}\nnull\n'
    assert result['stderr'] == '' and result['timed_out'] is (exit_code is None)
    assert result['error'] is None
    calls = tmp_path / 'calls.bin'
    assert calls.read_bytes() == b'one-call\n'
    original_process = deepcopy(result)
    workspace, sink = tmp_path / 'workspace', tmp_path / 'sink.bin'
    with open_workspace(workspace) as runtime:
        root, refs, _ = graph(runtime, sink, '')
        # Retain process facts independently as an ordinary JSON output.
        process_facts = put(runtime, library.node_definition(publish(runtime, root, library), 'select'))
        facts_node = edit(runtime, root, [add('facts', process_facts, {
            'input': {'kind': 'json', 'value': result}, 'path': {'kind': 'json', 'value': []}})])['refs']['facts']
        facts_receipt = submit(runtime, facts_node, 'retain-process-facts')
        change_text(runtime, refs['text'], result['stdout'])
        for _ in range(2):
            assert runtime.evaluate({'node': refs['decode'], 'port': 'value'})['value'] == {
                'kind': 'json', 'value': [{'id': 'machine', 'ok': False}, None]}
        retained = submit(runtime, refs['decode'], 'retain-machine-records')
        original = saved(runtime, retained)
        change_text(runtime, refs['text'], result['stdout'] + '{"bad":}\n')
        failed = submit(runtime, refs['decode'], 'reject-machine-later')
        assert runtime.inspect(failed['refs']['execution'])['body']['status'] == 'failed'
        change_text(runtime, refs['text'], result['stdout'])
        corrected = submit(runtime, refs['decode'], 'correct-machine-later')
        assert saved(runtime, corrected)['value'] == original['value']
        assert saved(runtime, facts_receipt)['value'] == {'kind': 'json', 'value': original_process}
        assert calls.read_bytes() == b'one-call\n' and not sink.exists()
    with open_workspace(workspace) as runtime:
        before = rows(runtime)
        assert saved(runtime, retained) == original
        assert saved(runtime, facts_receipt)['value'] == {'kind': 'json', 'value': original_process}
        assert rows(runtime) == before and occurrences(runtime) == 4
        assert calls.read_bytes() == b'one-call\n' and not sink.exists()
        assert result == original_process  # Parsing cannot upgrade process outcome facts.
