"""Drive the shipped Notes workspace with the inspector suite's Chrome CDP driver."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess

from test_host import serving


def test_job_integer_roundtrip_in_properties(tmp_path, monkeypatch):
    driver = Path(__file__).resolve().parent / 'browser' / 'test_inspector.mjs'
    workspace = tmp_path / 'workspace'
    with serving(workspace) as server:
        monkeypatch.setenv('PLAINA_INTEGER_WORKSPACE_URL', server.url + '/')
        subprocess.run(
            ['node', '--test', '--test-name-pattern=^job integer roundtrip in Properties$', driver],
            cwd=tmp_path, check=True, timeout=90,
        )

    def saved_node(name):
        raw = (tmp_path / f'{name}.json').read_text(encoding='utf-8')
        assert '9007199254740992' not in raw and '9007199254740993' not in raw
        saved = json.loads(raw)
        assert saved['executions'] == []
        notes, = saved['pages']
        assert notes['id'] == 'notes' and notes['selectedId'] == 'notes-text'
        return next(node for node in notes['graph']['nodes'] if node['id'] == 'notes-text')

    original = saved_node('unchanged')
    assert original['label'] == 'Release notes'
    assert original['inputs'] == {'text': 'Describe the next release.'}
    accepted = saved_node('accepted')
    assert accepted['label'] == 'Pending job'
    assert accepted['inputs'] == {'job': 9007199254740991}
    assert type(accepted['inputs']['job']) is int
    with closing(sqlite3.connect(workspace / '.plaina' / 'workspace.sqlite3')) as database:
        assert database.execute('SELECT count(*) FROM executions').fetchone() == (0,)
