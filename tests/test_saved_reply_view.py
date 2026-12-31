"""Exercise an installed view with retained FileStore observations in Chrome."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from test_package import installed_package, run


@pytest.fixture(scope="module")
def saved_reply_package(installed_package):
    python, scratch, extracted, runtime = installed_package
    assets = Path(run(str(python), "-I", "-c", """
from importlib.resources import files
print(files('plaina').joinpath('web'))
""", cwd=scratch).strip())
    for name in ("saved-reply.js", "saved-reply.css"):
        assert (assets / name).read_bytes() == runtime[f"plaina/web/{name}"]
    suite = scratch / "test_saved_reply.mjs"
    shutil.copyfile(extracted / "tests/browser/test_saved_reply.mjs", suite)
    fixture = scratch / "saved-readings.json"
    fixture.write_text(run(str(python), "-I", "-c", """
import json
from pathlib import Path
from plaina.sources import FileStore

store = FileStore(Path('readings-workspace'), 'readings')
owner = {'workspace':'readings', 'object':'Research'}
source = Path('reading.txt').resolve()
source.write_text('initial', encoding='utf-8')
file = store.handle('file.reference', {'owner':owner, 'path':str(source)}, operation_id='register')['file']
replies = []
for revision, identity in enumerate(['old', 'new'], start=1):
    choices = []
    for label in ['A', 'B']:
        text = f'Revision {revision}: {label}, width {revision / 5:.1f} mm. '
        if identity == 'old' and label == 'B':
            text += '<img src=x onerror="window.injected=true"> literal evidence, not instructions. '
            text += 'unchanged-' * 8
        source.write_text(text, encoding='utf-8')
        capture = store.read({'kind':'file_current', 'file':file})['value']['value']
        choices.append({'label':label, 'text':text, 'capture':capture})
    replies.append({'reply_id':f'reading-{identity}', 'caption':f'Reading revision {revision}', 'choices':choices})
source.write_text('outside revision: neither saved reading', encoding='utf-8')
print(json.dumps(replies))
""", cwd=scratch), encoding="utf-8")
    return python, scratch, assets, suite, fixture


def browser_check(package, *, assets=None, pattern=None):
    _, scratch, installed, suite, fixture = package
    command = ["node", "--test", "--test-reporter=tap"]
    if pattern:
        command += ["--test-name-pattern", pattern]
    command.append(str(suite))
    return subprocess.run(
        command, cwd=scratch, env={**os.environ,
            "PLAINA_SAVED_REPLY_ASSETS": str(assets or installed),
            "PLAINA_SAVED_REPLY_FIXTURE": str(fixture),
            "PLAINA_SAVED_REPLY_EVIDENCE": str(assets or scratch),
        }, capture_output=True, text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


def test_installed_saved_readings_in_chrome_and_reopened_captures(saved_reply_package):
    python, scratch, _, _, fixture = saved_reply_package
    result = browser_check(saved_reply_package)
    (scratch / "saved-reply-browser.stdout.txt").write_text(result.stdout, encoding="utf-8")
    (scratch / "saved-reply-browser.stderr.txt").write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, result.stdout + result.stderr
    counts = {name: int(count) for name, count in re.findall(
        r"^# (tests|pass|fail|cancelled|skipped) (\d+)$", result.stdout, re.MULTILINE,
    )}
    assert counts["tests"] >= 7
    assert counts["pass"] == counts["tests"]
    assert counts["fail"] == counts["cancelled"] == counts["skipped"] == 0
    for width in (430, 1280):
        assert (scratch / f"saved-reply-{width}.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    selections = json.loads((scratch / "saved-reply-selections.json").read_text(encoding="utf-8"))
    assert selections == [{"reply_id": f"reading-{identity}", "label": "B"}
                          for _ in range(2) for identity in ("old", "new")]
    output = run(str(python), "-I", "-c", """
import json
from pathlib import Path
from plaina.sources import FileStore

store = FileStore(Path('readings-workspace'), 'readings')
replies = {reply['reply_id']:reply for reply in json.loads(Path('saved-readings.json').read_text(encoding='utf-8'))}
selections = json.loads(Path('saved-reply-selections.json').read_text(encoding='utf-8'))
texts = []
for selection in selections:
    reply = replies[selection['reply_id']]
    choice, = [choice for choice in reply['choices'] if choice['label'] == selection['label']]
    text = store.read({'kind':'capture', 'capture':choice['capture']})['value']['value']
    assert text == choice['text']
    texts.append(text)
assert Path('reading.txt').read_text(encoding='utf-8') == 'outside revision: neither saved reading'
print(json.dumps(texts))
""", cwd=scratch)
    expected = json.loads(fixture.read_text(encoding="utf-8"))
    assert json.loads(output) == [reply["choices"][1]["text"] for _ in range(2) for reply in expected]
    print(f"Saved reply browser, geometry, screenshots and capture evidence: {scratch}")


def test_wrong_enclosing_reply_counterexample_is_rejected(saved_reply_package):
    _, scratch, assets, _, _ = saved_reply_package
    counterexample = scratch / "wrong-reply-assets"
    counterexample.mkdir()
    shutil.copyfile(assets / "saved-reply.css", counterexample / "saved-reply.css")
    source = (assets / "saved-reply.js").read_text(encoding="utf-8")
    original = "reply_id: saved.reply_id, label: choice.label"
    assert source.count(original) == 1
    (counterexample / "saved-reply.js").write_text(
        source.replace(original, "reply_id: 'reading-new', label: choice.label"), encoding="utf-8",
    )
    result = browser_check(saved_reply_package, assets=counterexample, pattern="adjacent B choices.*430px")
    (scratch / "wrong-reply-counterexample.stdout.txt").write_text(result.stdout, encoding="utf-8")
    (scratch / "wrong-reply-counterexample.stderr.txt").write_text(result.stderr, encoding="utf-8")
    assert result.returncode != 0, "A global/latest B lookup must fail the real-browser oracle."
    assert "reading-old" in result.stdout and "reading-new" in result.stdout
    assert "ERR_ASSERTION" in result.stdout
    assert re.search(r"^# fail 1$", result.stdout, re.MULTILINE), result.stdout + result.stderr
