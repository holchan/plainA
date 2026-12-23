"""Independent checks for explicit generic/typed value adaptation."""

from contextlib import closing
import copy
import hashlib
import importlib
import json
import math
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from plaina import definitions as leaf_loader
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.math_nodes import math_definition
from plaina.node_library import node_definition
from plaina.value_adapters import adapt_value, adapter_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore
from test_runtime import add, binding, command, edit, page, port, put, saved


def value(kind, payload):
    return {"kind": kind, "value": payload}


@pytest.mark.parametrize("operation,source,expected", [
    ("json_to_text", value("json", "Ada"), value("text", "Ada")),
    ("text_to_json", value("text", "null"), value("json", "null")),
    ("json_to_number", value("json", 2**200 + 1), value("json", 2**200 + 1)),
    ("number_to_json", value("json", -0.0), value("json", -0.0)),
    ("json_to_boolean", value("json", False), value("json", False)),
    ("boolean_to_json", value("json", True), value("json", True)),
    ("json_to_string_map", value("json", {"name": "Ada", "unused": ""}),
     value("json", {"name": "Ada", "unused": ""})),
    ("string_map_to_json", value("json", {"__proto__": "literal", "a/b": "x"}),
     value("json", {"__proto__": "literal", "a/b": "x"})),
])
def test_adapt_value_preserves_payload_and_returns_only_public_value_fields(operation, source, expected):
    original = source.copy()
    result = adapt_value(source, operation)
    assert result == expected
    assert set(result) == {"kind", "value"}
    assert result is not source
    assert source == original
    if type(expected["value"]) is float:
        assert math.copysign(1.0, result["value"]) == math.copysign(1.0, expected["value"])


@pytest.mark.parametrize("operation", [
    "json_to_text", "text_to_json", "json_to_number", "number_to_json",
    "json_to_boolean", "boolean_to_json", "json_to_string_map", "string_map_to_json",
])
def test_adapter_definitions_are_pure_detached_and_have_one_input_and_output(operation):
    code = {"source": {"workspace": "w", "object": "source"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "old"}
    body = adapter_definition(code, operation)
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert [port["id"] for port in body["ports"]] == ["input", "run", "value"]
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    assert code["entrypoint"] == "old"


def test_adapter_schemas_match_the_declared_library_and_math_shapes():
    code = {"source": {"workspace": "w", "object": "source"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "old"}
    generic = node_definition(code, "select")["ports"][0]["type"]
    text = text_definition(code)["ports"][0]["type"]
    number = math_definition(code, "add")["ports"][1]["type"]
    boolean = math_definition(code, "equal")["ports"][-1]["type"]
    values = text_definition(code, "template")["ports"][1]["type"]
    for operation, source, target in (
        ("json_to_text", generic, text), ("text_to_json", text, generic),
        ("json_to_number", generic, number), ("number_to_json", number, generic),
        ("json_to_boolean", generic, boolean), ("boolean_to_json", boolean, generic),
        ("json_to_string_map", generic, values), ("string_map_to_json", values, generic),
    ):
        body = adapter_definition(code, operation)
        assert body["ports"][0]["type"] == source
        assert body["ports"][2]["type"] == target


@pytest.mark.parametrize("operation", ["unknown", "", None, True, []])
def test_unknown_operations_refuse_as_invalid_declaration(operation):
    with pytest.raises(ApiError) as caught:
        adapt_value(value("json", "x"), operation)
    assert caught.value.error["code"] == "invalid_declaration"
    with pytest.raises(ApiError) as caught:
        adapter_definition({}, operation)
    assert caught.value.error["code"] == "invalid_declaration"


@pytest.mark.parametrize("operation,source", [
    ("json_to_text", value("text", "x")), ("text_to_json", value("json", "x")),
    ("json_to_number", value("json", True)), ("json_to_number", value("json", "2")),
    ("json_to_boolean", value("json", 1)), ("json_to_boolean", value("json", 0)),
    ("json_to_string_map", value("json", {"later": 1})),
    ("number_to_json", value("json", True)),
])
def test_wrong_family_is_invalid_command_without_conversion(operation, source):
    with pytest.raises(ApiError) as caught:
        adapt_value(source, operation)
    assert caught.value.error["code"] == "invalid_command"
    assert caught.value.error["refs"] == []
    assert str(source["value"]) not in str(caught.value.error)


@pytest.mark.parametrize("source", [
    value("json", float("nan")), value("json", float("inf")),
    value("json", {"ok": "yes", "bad": object()}),
])
def test_entire_input_is_checked_even_when_a_member_is_not_used(source):
    with pytest.raises(ApiError) as caught:
        adapt_value(source, "json_to_string_map")
    assert caught.value.error["code"] == "invalid_command"


def test_string_map_requires_builtin_strings_and_preserves_empty_map():
    assert adapt_value(value("json", {}), "json_to_string_map") == value("json", {})
    with pytest.raises(ApiError) as caught:
        adapt_value(value("json", {"ok": "yes", "bad": False}), "json_to_string_map")
    assert caught.value.error["code"] == "invalid_command"


@pytest.mark.parametrize('operation', ['json_to_number', 'number_to_json'])
@pytest.mark.parametrize('payload,kind,sign', [
    (0, int, 1), (2**200 + 1, int, 1), (1.0, float, 1),
    (0.0, float, 1), (-0.0, float, -1),
])
def test_numeric_identity_includes_builtin_type_and_zero_sign(operation, payload, kind, sign):
    result = adapt_value(value('json', payload), operation)
    assert type(result['value']) is kind
    assert result['value'] == payload
    assert math.copysign(1, result['value']) == sign


@pytest.mark.parametrize('operation', ['json_to_text', 'json_to_number', 'json_to_boolean',
                                       'json_to_string_map'])
@pytest.mark.parametrize('payload', [None, 'null', False, 0, 1.0, [], {}])
def test_narrowing_cross_family_matrix(operation, payload):
    admissible = ((operation == 'json_to_text' and type(payload) is str)
                  or (operation == 'json_to_number' and type(payload) in (int, float))
                  or (operation == 'json_to_boolean' and type(payload) is bool)
                  or (operation == 'json_to_string_map' and type(payload) is dict))
    if admissible:
        assert adapt_value(value('json', payload), operation)['value'] == payload
    else:
        with pytest.raises(ApiError) as caught:
            adapt_value(value('json', payload), operation)
        assert caught.value.error == {'code': 'invalid_command',
            'message': 'Value adapter requires its declared payload family', 'refs': [], 'evidence': []}


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


class ListSubclass(list):
    pass


@pytest.mark.parametrize('source,code', [
    ({'kind': 'json', 'value': '', 'extra': 'private-marker'}, 'invalid_command'),
    ({'kind': 'json'}, 'invalid_command'),
    (DictSubclass(kind='json', value=''), 'invalid_command'),
    (value('json', StringSubclass('private-marker')), 'invalid_command'),
    (value('json', IntSubclass(1)), 'invalid_command'),
    (value('json', FloatSubclass(1.0)), 'invalid_command'),
    (value('json', ListSubclass()), 'invalid_command'),
    (value('json', DictSubclass()), 'invalid_command'),
    (value('unknown', {}), 'invalid_command'),
    (value('ref', {'workspace': 'w', 'object': 'private-marker'}), 'invalid_command'),
    (value('capture', {'workspace': 'w', 'object': 'private-marker'}), 'invalid_command'),
    (value('json', {StringSubclass('key'): ''}), 'invalid_command'),
    (value('json', {'first': 'ok', 'later': StringSubclass('private-marker')}), 'invalid_command'),
    (value('json', {'first': 'ok', 'later': False}), 'invalid_command'),
    (value('json', {'first': 'ok', 'later': object()}), 'invalid_command'),
    (value('json', {'\ud800': ''}), 'invalid_utf8'),
    (value('json', {'first': '', 'later': '\udfff'}), 'invalid_utf8'),
    (value('json', float('-inf')), 'invalid_command'),
    (value('json', ()), 'invalid_command'),
])
def test_strict_complete_input_validation_and_payload_free_errors(source, code):
    with pytest.raises(ApiError) as caught:
        adapt_value(source, 'json_to_string_map')
    assert caught.value.error['code'] == code
    assert caught.value.error['refs'] == caught.value.error['evidence'] == []
    assert 'private-marker' not in json.dumps(caught.value.error)


def test_cycles_are_rejected_without_recursion_or_partial_result():
    cycle = {'first': 'ok'}
    cycle['later'] = cycle
    with pytest.raises(ApiError) as caught:
        adapt_value(value('json', cycle), 'json_to_string_map')
    assert caught.value.error['code'] == 'invalid_command'


@pytest.mark.parametrize('payload', ['x' * 65510, '\u00e9' * 32755], ids=['ascii', 'utf8'])
def test_tagged_byte_limit_is_inclusive_for_input_and_output(payload):
    source = value('json', payload)
    assert len(encode_json(source)) == 65536
    result = adapt_value(source, 'json_to_text')
    assert result == value('text', payload)
    assert len(encode_json(result)) == 65536
    with pytest.raises(ApiError) as caught:
        adapt_value(value('json', payload + 'x'), 'json_to_text')
    assert caught.value.error['code'] == 'size_limit'


@pytest.mark.parametrize('budget', ['depth', 'values'])
def test_tagged_structural_limit_precedes_family_check_inclusive_and_one_over(budget):
    limits = Limits(max_bytes=65536, max_depth=16, max_values=16384)
    if budget == 'depth':
        payload = None
        for _ in range(15):
            payload = [payload]
        excess = [payload]
    else:
        payload = [0] * 16379  # envelope: four nodes, array: one node
        excess = payload + [0]
    source = value('json', payload)
    encode_json(source, limits=limits)  # inclusive structural budget, wrong family
    with pytest.raises(ApiError) as caught:
        adapt_value(source, 'json_to_string_map')
    assert caught.value.error['code'] == 'invalid_command'
    with pytest.raises(ApiError) as caught:
        adapt_value(value('json', excess), 'json_to_string_map')
    assert caught.value.error['code'] == 'size_limit'


def test_detachment_covers_result_payload_and_nested_code_declaration():
    source = value('json', {'': '', 'a.b': '.', 'a/b': '/', '__proto__': 'literal'})
    result = adapt_value(source, 'json_to_string_map')
    source['value'][''] = 'caller edit'
    assert result == value('json', {'': '', 'a.b': '.', 'a/b': '/', '__proto__': 'literal'})
    result['value']['a.b'] = 'result edit'
    assert source['value']['a.b'] == '.'
    code = {'source': {'workspace': 'w', 'object': 'source'}, 'sha256': 'a'*64,
            'artifact_sha256': 'b'*64, 'entrypoint': 'old'}
    original = copy.deepcopy(code)
    first = adapter_definition(code, 'json_to_string_map')
    second = adapter_definition(code, 'json_to_string_map')
    first['implementation']['code']['source']['object'] = 'changed'
    first['ports'][0]['type']['properties']['value']['new'] = 'changed'
    assert code == original
    assert second == adapter_definition(original, 'json_to_string_map')
    code['source']['object'] = 'caller edit'
    assert second['implementation']['code']['source'] == original['source']


OPERATIONS = ('json_to_text', 'text_to_json', 'json_to_number', 'number_to_json',
              'json_to_boolean', 'boolean_to_json', 'json_to_string_map', 'string_map_to_json')
DOCUMENT = '{"name":"Ada","amount":8,"ready":false,"vars":{"name":"Ada"}}'
CHANGED = '{"name":"Grace","amount":9,"ready":true,"vars":{"name":"Grace"}}'


@pytest.fixture
def installed_sources():
    """No synthetic artifact pin or source-tree fallback for installed claims."""
    repository = Path(__file__).resolve().parents[1]
    candidate = repository / 'src' / 'plaina'
    result = {}
    for name in ('value_adapters', 'text', 'node_library', 'math_nodes'):
        path = Path(importlib.import_module('plaina.' + name).__file__).resolve()
        data = path.read_bytes()
        expected = (candidate / (name + '.py')).read_bytes()
        assert data == expected, name
        if name != 'value_adapters':
            # Wheels preserve checkout bytes, including Windows CRLF. Verify
            # unchanged consumer content separately against the canonical blob;
            # the installed/candidate comparison above remains byte-exact.
            blob = subprocess.check_output(
                ['git', 'show', 'HEAD:src/plaina/' + name + '.py'], cwd=repository)
            assert expected.replace(b'\r\n', b'\n') == blob, name
        assert path != (candidate / (name + '.py')).resolve(), 'Run with the isolated installed wheel on PYTHONPATH'
        result[name] = (path, data)
    return result


@pytest.fixture
def cold_adapter(tmp_path, installed_sources, monkeypatch):
    """Isolate the first compile without disturbing other retained modules."""
    digest = hashlib.sha256(installed_sources['value_adapters'][1]).hexdigest()
    with open_workspace(tmp_path / 'identity') as runtime:
        artifact = runtime.describe()['artifact_sha256']
    key = (digest, artifact)
    name = f'_plaina_leaf_{digest}_{artifact}'
    monkeypatch.delitem(leaf_loader._MODULES, key, raising=False)
    monkeypatch.delitem(sys.modules, name, raising=False)
    try:
        yield
    finally:
        leaf_loader._MODULES.pop(key, None)
        sys.modules.pop(name, None)


def publish_source(runtime, root, path, data):
    file = command(runtime, 'file.reference', {'owner': root, 'path': str(path)})['refs']['file']
    capture = command(runtime, 'source.capture', {'file': file})['refs']['capture']
    assert runtime.read({'kind': 'capture', 'capture': capture})['value'] == value('text', data.decode('utf-8'))
    artifact = runtime.describe()['artifact_sha256']
    assert artifact is not None
    return {'source': capture, 'sha256': hashlib.sha256(data).hexdigest(),
            'artifact_sha256': artifact, 'entrypoint': 'unused'}


def database_image(runtime):
    """Read every SQLite table and row independently, including receipts/events."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return [(name, db.execute('SELECT * FROM "' + name.replace('"', '""') + '" ORDER BY rowid').fetchall())
                for (name,) in tables]


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


def request(runtime, node, identifier, inputs=None):
    return {'id': identifier, 'op': 'execution.submit', 'args': {
        'target': {'node': node, 'port': 'run'}, 'inputs': inputs or {}, 'parent': None,
        'expected_definition': runtime.inspect(node)['body']['definition']['revision']}}


def definition_source(definition_ref):
    return {'kind': 'definition', 'ref': definition_ref['ref'], 'revision': definition_ref['revision']}


def graph_fixture(runtime, installed_sources, sink):
    assert isinstance(runtime.sources, FileStore)
    root = page(runtime)
    codes = {name: publish_source(runtime, root, *source) for name, source in installed_sources.items()}
    declarations = {op: adapter_definition(codes['value_adapters'], op) for op in OPERATIONS}
    declarations.update({op: node_definition(codes['node_library'], op)
                         for op in ('decode_json', 'select', 'encode_json', 'object')})
    declarations.update({op: text_definition(codes['text'], op) for op in ('text', 'join', 'template')})
    declarations.update({op: math_definition(codes['math_nodes'], op) for op in ('add', 'equal')})
    definitions = {op: put(runtime, body) for op, body in declarations.items()}
    # A real append consumer, not a replacement producer or adapter.
    sink_source = sink.parent / 'append_sink.py'
    sink_source.write_text('''from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)['body']['settings']['path']
    with Path(path).open('ab') as stream:
        stream.write(inputs['input']['value']['value'].encode('utf-8'))
    return {'value': inputs['input']}
''', encoding='utf-8')
    sink_code = publish_source(runtime, root, sink_source, sink_source.read_bytes())
    sink_body = {'ports': [port('run', 'in', action=True), port('input', 'in'), port('value')],
        'defaults': {}, 'state': {'schema': {'type': 'object', 'additionalProperties': False}, 'initial': {}},
        'execution': {'behavior': 'explicit', 'effects': ['local_commit']},
        'implementation': {'kind': 'python', 'code': {**sink_code, 'entrypoint': 'execute'}}}
    definitions['sink'] = put(runtime, sink_body)
    placements = [add('document', definitions['text'], initial={'text': DOCUMENT}),
        add('suffix', definitions['text'], initial={'text': '!'}),
        add('null_text', definitions['text'], initial={'text': 'null'}),
        add('decode', definitions['decode_json']), add('join', definitions['join']),
        add('add', definitions['add'], {'right': value('json', 2)}),
        add('equal', definitions['equal'], {'left': value('json', 1), 'right': value('json', 1)}),
        add('template', definitions['template'], {'pattern': value('text', 'Hello ${name}')}),
        add('object', definitions['object'], {'key': value('text', 'total')}),
        add('sink', definitions['sink'], {'path': str(sink)})]
    placements += [add('select_' + field, definitions['select'], {'path': value('json', [field])})
                   for field in ('name', 'amount', 'ready', 'vars')]
    placements += [add('encode_' + field, definitions['encode_json'])
                   for field in ('total', 'ready', 'vars', 'null')]
    refs = edit(runtime, root, placements)['refs']
    edit(runtime, root, [binding(('document', 'value'), ('decode', 'input'))] + [
        binding(('decode', 'value'), ('select_' + field, 'input'))
        for field in ('name', 'amount', 'ready', 'vars')])
    assert occurrences(runtime) == 0
    assert sink.read_bytes() == b'sentinel\n'
    # A refused graph.edit writes a receipt, but cannot revise any graph/instance.
    for field, consumer, input_port in [('name', 'join', 'parts'), ('amount', 'add', 'left'),
                                         ('vars', 'template', 'values')]:
        before = runtime.inspect(root)
        preimage = database_image(runtime)
        refused = runtime.invoke({'id': 'direct-' + field, 'op': 'graph.edit', 'args': {
            'composition': root, 'expected_revision': before['body']['graph_revision'],
            'edits': [binding(('select_' + field, 'value'), (consumer, input_port))]}})
        assert refused['disposition'] == 'rejected'
        assert refused['error']['code'] == 'invalid_declaration'
        assert refused['refs'] == {}
        assert runtime.inspect(root) == before
        postimage = dict(database_image(runtime))
        for table, rows in preimage:
            if table not in ('receipts', 'commands'):
                assert postimage[table] == rows, table
        for table in ('receipts', 'commands'):
            assert postimage[table][:-1] == dict(preimage)[table]
            assert postimage[table][-1][0] == 'direct-' + field
    edges = [('select_name', 'json_to_text', 'input'), ('json_to_text', 'join', 'parts'),
        ('select_amount', 'json_to_number', 'input'), ('json_to_number', 'add', 'left'),
        ('add', 'number_to_json', 'input'), ('number_to_json', 'object', 'input'),
        ('object', 'encode_total', 'input'), ('select_ready', 'json_to_boolean', 'input'),
        ('json_to_boolean', 'boolean_to_json', 'input'), ('boolean_to_json', 'encode_ready', 'input'),
        ('select_vars', 'json_to_string_map', 'input'), ('json_to_string_map', 'template', 'values'),
        ('json_to_string_map', 'string_map_to_json', 'input'), ('string_map_to_json', 'encode_vars', 'input'),
        ('null_text', 'text_to_json', 'input'), ('text_to_json', 'encode_null', 'input'),
        ('encode_total', 'sink', 'input')]
    adapter_refs = edit(runtime, root, [add(op, definitions[op]) for op in OPERATIONS]
         + [binding((source, 'value'), (target, key)) for source, target, key in edges]
         + [binding(('suffix', 'value'), ('join', 'parts'), 1)])['refs']
    refs.update(adapter_refs)
    # Check a real typed comparison can be wired directly to widening boolean.
    comparison = edit(runtime, root, [add('comparison_json', definitions['boolean_to_json']),
        binding(('equal', 'value'), ('comparison_json', 'input'))])['refs']['comparison_json']
    assert runtime.evaluate({'node': comparison, 'port': 'value'})['value'] == value('json', True)
    assert occurrences(runtime) == 0
    return root, refs, definitions, codes


def test_installed_adapter_reuses_first_capture_across_workspaces(tmp_path, installed_sources, cold_adapter):
    path, data = installed_sources['value_adapters']
    digest = hashlib.sha256(data).hexdigest()
    calls = []
    captures = []

    def trace(frame, event, arg):
        if event == 'call' and frame.f_code.co_name == 'adapt_value':
            calls.append((frame.f_globals['__name__'], frame.f_code.co_filename))

    for workspace in ('first', 'second'):
        with open_workspace(tmp_path / workspace) as runtime:
            root = page(runtime)
            code = publish_source(runtime, root, path, data)
            captures.append(code['source']['object'])
            definition = put(runtime, adapter_definition(code, 'json_to_text'))
            placement = add('adapter', definition, {'input': value('json', 'Ada')})
            node = edit(runtime, root, [placement])['refs']['adapter']
            previous = sys.getprofile()
            sys.setprofile(trace)
            try:
                assert runtime.evaluate({'node': node, 'port': 'value'})['value'] == value('text', 'Ada')
            finally:
                sys.setprofile(previous)
            expected_module = f"_plaina_leaf_{digest}_{code['artifact_sha256']}"
            assert calls == [(expected_module, f'capture:{captures[0]}:{digest}')]
            calls.clear()
            assert occurrences(runtime) == 0
    assert captures[0] != captures[1]


def test_installed_compositions_capture_reopen_replay_and_separate_sink(tmp_path, installed_sources, cold_adapter):
    workspace = tmp_path / 'workspace'
    sink = tmp_path / 'sink.bin'
    sink.write_bytes(b'sentinel\n')
    history = []
    with open_workspace(workspace) as runtime:
        root, refs, definitions, codes = graph_fixture(runtime, installed_sources, sink)
        # Counters observe actual calls to the retained adapter source, leaving its
        # execution, FileStore, SQLite and validation unchanged.
        evaluations = []
        adapter_filename = codes['value_adapters']['source']['object']
        def trace(frame, event, arg):
            if event == 'call' and frame.f_code.co_name == 'adapt_value':
                evaluations.append(frame.f_code.co_filename)
            return trace
        previous = sys.getprofile()
        sys.setprofile(trace)
        try:
            expected_views = {'join': 'Ada!', 'encode_total': '{"total":10}',
                'encode_ready': 'false', 'template': 'Hello Ada',
                'encode_vars': '{"name":"Ada"}', 'encode_null': '"null"'}
            preimage = database_image(runtime)
            for _ in range(2):
                for key, expected in expected_views.items():
                    assert runtime.evaluate({'node': refs[key], 'port': 'value'})['value'] == value('text', expected)
                assert database_image(runtime) == preimage
                assert sink.read_bytes() == b'sentinel\n'
            assert evaluations  # genuine retained-source evaluations were observed
            assert all(adapter_filename in filename for filename in evaluations)
            assert occurrences(runtime) == 0

            base = [{'kind': 'state', 'ref': refs['document'], 'revision': 's0'},
                    definition_source(definitions['text']), definition_source(definitions['decode_json']),
                    definition_source(definitions['select'])]
            # These are authored independently from adapter output or preview.
            cases = [
                ('json_to_text', value('json', 'Ada'), value('text', 'Ada'), base),
                ('json_to_number', value('json', 8), value('json', 8), base),
                ('number_to_json', value('json', 10), value('json', 10),
                 base + [definition_source(definitions['json_to_number']), definition_source(definitions['add'])]),
                ('json_to_boolean', value('json', False), value('json', False), base),
                ('boolean_to_json', value('json', False), value('json', False),
                 base + [definition_source(definitions['json_to_boolean'])]),
                ('json_to_string_map', value('json', {'name': 'Ada'}), value('json', {'name': 'Ada'}), base),
                ('string_map_to_json', value('json', {'name': 'Ada'}), value('json', {'name': 'Ada'}),
                 base + [definition_source(definitions['json_to_string_map'])]),
                ('text_to_json', value('text', 'null'), value('json', 'null'), None),
            ]
            for index, (operation, consumed, expected, sources) in enumerate(cases, 1):
                req = request(runtime, refs[operation], 'capture-' + operation)
                receipt = runtime.invoke(req)
                assert receipt['disposition'] == 'accepted' and receipt['error'] is None
                execution = runtime.inspect(receipt['refs']['execution'])['body']
                assert execution['status'] == 'succeeded' and execution['error'] is None
                if sources is None:
                    capture_source = execution['inputs']['input']['sources'][-1]
                    digest = hashlib.sha256(b'null').hexdigest()
                    assert capture_source == {'kind': 'capture', 'ref': capture_source['ref'],
                        'revision': digest, 'sha256': digest, 'encoding': 'utf-8'}
                    assert runtime.read({'kind': 'capture', 'capture': capture_source['ref']})['value'] == value('text', 'null')
                    sources = [{'kind': 'state', 'ref': refs['null_text'], 'revision': 's0'},
                               definition_source(definitions['text']), capture_source]
                assert execution['inputs'] == {'input': {'value': consumed, 'sources': sources}}
                assert execution['outputs'] == {'value': {'value': expected,
                    'sources': sources + [definition_source(definitions[operation])]}}
                assert execution['definition'] == definitions[operation]
                closure = runtime.inspect(execution['closure'])['body']['nodes']
                own = closure[refs[operation]['object']]
                assert own['instance']['definition'] == definitions[operation]
                assert own['definition']['implementation']['code'] == {
                    **codes['value_adapters'], 'entrypoint': 'execute_' + operation}
                assert runtime.inspect(refs[operation])['body']['state_revision'] == 's0'
                for source in sources:
                    if source['kind'] != 'definition':
                        continue
                    pinned = [node for node in closure.values()
                              if node['instance']['definition'] == {
                                  'ref': source['ref'], 'revision': source['revision']}]
                    assert pinned
                    published = runtime.inspect(source['ref'])
                    assert published['revision'] == source['revision']
                    for node in pinned:
                        assert node['definition'] == published['body']
                # All consumed definitions and retained source bytes are genuine.
                for name, code in codes.items():
                    assert runtime.read({'kind': 'capture', 'capture': code['source']})['value'] == value(
                        'text', installed_sources[name][1].decode('utf-8'))
                assert occurrences(runtime) == index  # attached consumers never activate
                assert sink.read_bytes() == b'sentinel\n'
                history.append((req, receipt, copy.deepcopy(execution), copy.deepcopy(saved(runtime, receipt))))

            command(runtime, 'state.compare_set', {'instance': refs['document'],
                'expected_revision': 's0', 'value': {'text': CHANGED}})
            changed_revision = runtime.inspect(refs['document'])['body']['state_revision']
            assert changed_revision != 's0'
            after_edit = database_image(runtime)
            assert runtime.evaluate({'node': refs['json_to_number'], 'port': 'value'}) == {
                'value': value('json', 9), 'sources': [
                    {'kind': 'state', 'ref': refs['document'], 'revision': changed_revision}, *base[1:],
                    definition_source(definitions['json_to_number'])]}
            assert database_image(runtime) == after_edit
            fresh = runtime.invoke(request(runtime, refs['json_to_number'], 'changed-capture'))
            assert saved(runtime, fresh)['value'] == value('json', 9)
            fresh_execution = runtime.inspect(fresh['refs']['execution'])['body']
            assert fresh_execution['inputs']['input'] == {'value': value('json', 9),
                'sources': [{'kind': 'state', 'ref': refs['document'], 'revision': changed_revision}, *base[1:]]}
            assert occurrences(runtime) == 9
        finally:
            sys.setprofile(previous)

    with open_workspace(workspace) as runtime:
        # Saved reads and accepted-command replay must never evaluate adapters.
        evaluated = []
        def trace_replay(frame, event, arg):
            if event == 'call' and frame.f_code.co_name == 'adapt_value':
                evaluated.append(frame.f_code.co_filename)
        previous = sys.getprofile()
        sys.setprofile(trace_replay)
        try:
            before = database_image(runtime)
            for req, receipt, execution, output in history:
                assert saved(runtime, receipt) == output
                assert runtime.inspect(receipt['refs']['execution'])['body'] == execution
                assert runtime.invoke(req) == receipt
            assert database_image(runtime) == before
            assert evaluated == []
            assert occurrences(runtime) == 9
            assert sink.read_bytes() == b'sentinel\n'
            conflict = copy.deepcopy(history[0][0])
            conflict['args']['inputs'] = {'input': value('json', 'other')}
            refused = runtime.invoke(conflict)
            assert refused['error']['code'] == 'command_conflict'
            assert evaluated == []
        finally:
            sys.setprofile(previous)
        for node, expected in [('join', 'Grace!'), ('template', 'Hello Grace'),
                                ('encode_total', '{"total":11}'), ('encode_ready', 'true')]:
            assert runtime.evaluate({'node': refs[node], 'port': 'value'})['value'] == value('text', expected)
        # A later deliberate effect submission is separate from every adapter run.
        sink_request = request(runtime, refs['sink'], 'authorized-sink')
        sink_receipt = runtime.invoke(sink_request)
        assert saved(runtime, sink_receipt)['value'] == value('text', '{"total":11}')
        assert sink.read_bytes() == b'sentinel\n{"total":11}'
        assert occurrences(runtime) == 10
        assert runtime.invoke(sink_request) == sink_receipt
        assert sink.read_bytes() == b'sentinel\n{"total":11}'


def test_installed_refusal_admission_leaf_failure_correction_and_reopen(tmp_path, installed_sources):
    workspace = tmp_path / 'workspace'
    sink = tmp_path / 'sink.bin'
    sink.write_bytes(b'sentinel\n')
    failures = []
    numeric_history = []
    with open_workspace(workspace) as runtime:
        root, refs, definitions, codes = graph_fixture(runtime, installed_sources, sink)
        for field, bad, expected in [('sha256', '0'*64, 'integrity_error'),
                                      ('artifact_sha256', '0'*64, 'invalid_version')]:
            body = adapter_definition(codes['value_adapters'], 'json_to_number')
            body['implementation']['code'][field] = bad
            refusal = runtime.invoke({'id': 'bad-' + field, 'op': 'definition.put', 'args': {'body': body}})
            assert refusal['disposition'] == 'rejected' and refusal['refs'] == {}
            assert refusal['error']['code'] == expected
        # Unbound leaf: pre-admission cannot resolve absent or incorrectly tagged input.
        bare = edit(runtime, root, [add('bare', definitions['json_to_number'])])['refs']['bare']
        for identifier, inputs, expected in [
            ('missing', {}, 'missing_port'), ('wrong-tag', {'input': value('text', 'private-marker')}, 'invalid_command'),
            ('extra-tag-field', {'input': {'kind': 'json', 'value': 1, 'extra': 'private-marker'}}, 'invalid_command')]:
            rejected = runtime.invoke(request(runtime, bare, identifier, inputs))
            assert rejected['disposition'] == 'rejected' and rejected['refs'] == {}
            assert rejected['error']['code'] == expected
            assert 'private-marker' not in json.dumps(rejected)
            assert occurrences(runtime) == 0

        # Generic JSON admits these tagged inputs. Only the real retained leaf
        # checks the payload family and the stricter combined envelope budget.
        for identifier, node, source, expected in [
            ('string-number', bare, value('json', 'private-marker'), 'invalid_command'),
            ('null-number', bare, value('json', None), 'invalid_command'),
            ('bool-number', bare, value('json', False), 'invalid_command'),
            ('later-map', refs['json_to_string_map'], value('json', {'name': 'Ada', 'unused': False}), 'invalid_command'),
            ('combined-budget', refs['json_to_text'], value('json', 'x'*65511), 'size_limit')]:
            req = request(runtime, node, identifier, {'input': source})
            receipt = runtime.invoke(req)
            assert receipt['disposition'] == 'accepted' and receipt['error'] is None
            execution = runtime.inspect(receipt['refs']['execution'])['body']
            assert execution['status'] == 'failed' and execution['outputs'] is None
            assert execution['error']['code'] == expected
            assert execution['error']['refs'] == execution['error']['evidence'] == []
            assert 'private-marker' not in json.dumps(execution['error'])
            assert execution['inputs'] == {'input': {'value': source, 'sources': []}}
            assert saved(runtime, receipt)['error']['code'] == 'execution_unsuccessful'
            failures.append((req, receipt, copy.deepcopy(execution)))
        # Inclusive actual leaf byte boundary succeeds; the prior one-over did not.
        exact = runtime.invoke(request(runtime, refs['json_to_text'], 'inclusive',
            {'input': value('json', 'x'*65510)}))
        assert saved(runtime, exact)['value'] == value('text', 'x'*65510)
        assert runtime.inspect(exact['refs']['execution'])['body']['status'] == 'succeeded'

        # A genuine producer correction changes future inputs, never old failures.
        command(runtime, 'state.compare_set', {'instance': refs['document'], 'expected_revision': 's0',
            'value': {'text': DOCUMENT.replace('"amount":8', '"amount":"8"')}})
        invalid_revision = runtime.inspect(refs['document'])['body']['state_revision']
        assert invalid_revision != 's0'
        for _ in range(2):
            preimage = database_image(runtime)
            refused_preview = runtime.evaluate({'node': refs['json_to_number'], 'port': 'value'})
            assert refused_preview['error']['code'] == 'invalid_command'
            assert database_image(runtime) == preimage
            assert sink.read_bytes() == b'sentinel\n'
        req = request(runtime, refs['json_to_number'], 'bad-producer')
        receipt = runtime.invoke(req)
        execution = runtime.inspect(receipt['refs']['execution'])['body']
        assert execution['status'] == 'failed' and execution['outputs'] is None
        assert execution['inputs']['input']['value'] == value('json', '8')
        assert execution['inputs']['input']['sources'][0] == {
            'kind': 'state', 'ref': refs['document'], 'revision': invalid_revision}
        failures.append((req, receipt, copy.deepcopy(execution)))
        command(runtime, 'state.compare_set', {'instance': refs['document'], 'expected_revision': invalid_revision,
            'value': {'text': DOCUMENT}})
        corrected_revision = runtime.inspect(refs['document'])['body']['state_revision']
        assert corrected_revision not in ('s0', invalid_revision)
        assert runtime.evaluate({'node': refs['json_to_number'], 'port': 'value'})['value'] == value('json', 8)
        recovered = runtime.invoke(request(runtime, refs['json_to_number'], 'corrected-producer'))
        assert saved(runtime, recovered)['value'] == value('json', 8)
        assert runtime.inspect(recovered['refs']['execution'])['body']['inputs']['input']['sources'][0] == {
            'kind': 'state', 'ref': refs['document'], 'revision': corrected_revision}
        corrected_request = runtime.invoke(request(runtime, bare, 'corrected-request', {'input': value('json', 8)}))
        assert saved(runtime, corrected_request)['value'] == value('json', 8)
        for index, (payload, kind, sign) in enumerate([
            (0, int, 1), (0.0, float, 1), (-0.0, float, -1),
            (2**200 + 1, int, 1), (1.0, float, 1),
        ]):
            numeric = runtime.invoke(request(runtime, bare, 'numeric-' + str(index),
                {'input': value('json', payload)}))
            actual = saved(runtime, numeric)['value']['value']
            assert type(actual) is kind
            assert actual == payload
            assert math.copysign(1, actual) == sign
            numeric_history.append((numeric, payload, kind, sign))
        # Mutating caller inputs and returned nested records cannot rewrite a capture.
        map_input = value('json', {'name': 'Ada', 'unused': ''})
        map_request = request(runtime, refs['json_to_string_map'], 'detached-map', {'input': map_input})
        map_receipt = runtime.invoke(map_request)
        map_input['value']['name'] = 'caller edit'
        output = saved(runtime, map_receipt)
        assert output['value'] == value('json', {'name': 'Ada', 'unused': ''})
        output['value']['value']['name'] = 'result edit'
        output['sources'].clear()
        assert saved(runtime, map_receipt) == {'value': value('json', {'name': 'Ada', 'unused': ''}),
            'sources': [definition_source(definitions['json_to_string_map'])]}
        detached_execution = runtime.inspect(map_receipt['refs']['execution'])['body']
        detached_execution['inputs']['input']['value']['value']['unused'] = 'inspection edit'
        assert runtime.inspect(map_receipt['refs']['execution'])['body']['inputs'] == {
            'input': {'value': value('json', {'name': 'Ada', 'unused': ''}), 'sources': []}}
        count = occurrences(runtime)
        assert count == 15
        assert sink.read_bytes() == b'sentinel\n'
    with open_workspace(workspace) as runtime:
        before = database_image(runtime)
        for req, receipt, execution in failures:
            assert runtime.inspect(receipt['refs']['execution'])['body'] == execution
            assert runtime.invoke(req) == receipt
            assert saved(runtime, receipt)['error']['code'] == 'execution_unsuccessful'
        assert saved(runtime, recovered)['value'] == value('json', 8)
        for numeric, payload, kind, sign in numeric_history:
            actual = saved(runtime, numeric)['value']['value']
            assert type(actual) is kind
            assert actual == payload
            assert math.copysign(1, actual) == sign
        assert saved(runtime, map_receipt) == {'value': value('json', {'name': 'Ada', 'unused': ''}),
            'sources': [definition_source(definitions['json_to_string_map'])]}
        assert database_image(runtime) == before
        assert occurrences(runtime) == count
        assert sink.read_bytes() == b'sentinel\n'
