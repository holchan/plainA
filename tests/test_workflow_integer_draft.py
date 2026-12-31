"""Exercise exact integer editing against the installed workspace's own storage."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess

from test_host import api, request, serving
from test_runtime import JSON, add, definition, edit, page, port


def author_job(runtime):
    leaf = definition(runtime, runtime.sources, 'def execute(context, inputs): return {}',
                      [port('text', 'in'), port('job', 'in', JSON)])
    graph = page(runtime)
    placement = add('release', leaf, {
        '__canvas': {'x': 60, 'y': 70, 'label': 'Release notes'},
        'text': {'kind': 'text', 'value': 'Describe the next release.'},
    })
    node = edit(runtime, graph, [placement])['refs']['release']
    return graph, node


def test_job_integer_roundtrip_in_properties(tmp_path, monkeypatch):
    driver = Path(__file__).resolve().parent / 'browser' / 'test_inspector.mjs'
    workspace = tmp_path / 'workspace'
    with serving(workspace) as server:
        status, _, body = request(server, path='/api/workspace')
        if status == 200:
            graph, node = author_job(server.runtime)
            monkeypatch.setenv('PLAINA_INTEGER_NODE', json.dumps(node))
        else:
            assert status == 404 and json.loads(body)['error']['code'] == 'not_found', body
            node = None
            monkeypatch.delenv('PLAINA_INTEGER_NODE', raising=False)
        monkeypatch.setenv('PLAINA_INTEGER_WORKSPACE_URL', server.url + '/')
        subprocess.run(
            ['node', '--test', '--test-name-pattern=^job integer roundtrip in Properties$', driver],
            cwd=tmp_path, check=True, timeout=90,
        )
        if node:
            view = api(server, path='/api/workspace')['view']['state']
            assert view['active_tab'] == graph['object'] and view['selected_node'] == node['object']
            assert server.runtime.inspect(graph)['body']['children'] == {'release': node}

    def saved_node(name):
        raw = (tmp_path / f'{name}.json').read_text(encoding='utf-8')
        assert '9007199254740992' not in raw and '9007199254740993' not in raw
        saved = json.loads(raw)
        assert saved['executions'] == []
        notes, = saved['pages']
        assert notes['id'] == 'notes' and notes['selectedId'] == 'notes-text'
        assert saved['tabs']['activeId'] == notes['id']
        placement, = notes['graph']['nodes']
        assert placement['id'] == notes['selectedId']
        return placement

    def hosted_node(name):
        raw = (tmp_path / f'{name}.json').read_text(encoding='utf-8')
        assert '9007199254740992' not in raw and '9007199254740993' not in raw
        saved = json.loads(raw)
        assert saved['ref'] == node
        settings = saved['body']['settings']
        return {'label': settings['__canvas']['label'], 'inputs': {
            key: item['value'] for key, item in settings.items() if key != '__canvas'
        }}

    read_node = hosted_node if node else saved_node
    original = read_node('unchanged')
    assert original['label'] == 'Release notes'
    assert original['inputs'] == {'text': 'Describe the next release.'}
    accepted = read_node('accepted')
    assert accepted['label'] == 'Pending job'
    assert accepted['inputs'] == {'job': 9007199254740991}
    assert type(accepted['inputs']['job']) is int
    with closing(sqlite3.connect(workspace / '.plaina' / 'workspace.sqlite3')) as database:
        assert database.execute('SELECT count(*) FROM executions').fetchone() == (0,)
        if node:
            body, = database.execute('SELECT body FROM objects WHERE id = ?', (node['object'],)).fetchone()
            settings = json.loads(body)['settings']
            assert settings['__canvas']['label'] == 'Pending job'
            assert settings['job'] == {'kind': 'json', 'value': 9007199254740991}
            assert type(settings['job']['value']) is int
            assert 'text' not in settings
