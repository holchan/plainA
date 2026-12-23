"""Exercise source distribution, wheel installation and imports in a fresh venv."""

from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
PRIVATE_SENTINEL = b"PRIVATE_PACKAGE_SENTINEL=not-a-secret\n"


def file_bytes(root, patterns):
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for pattern in patterns for path in root.glob(pattern)
        if path.is_file() and not any(
            part.startswith(".") or part == "__pycache__"
            for part in path.relative_to(root).parts
        )
    }


def check_inventory(actual, intended, generated):
    """Compare to source inputs, never to a builder's own file list."""
    assert intended.keys() <= actual.keys(), f"Missing: {intended.keys() - actual.keys()}"
    unexpected = actual.keys() - intended.keys() - generated
    assert not unexpected, f"Unexpected: {unexpected}"
    for name, content in intended.items():
        assert actual[name] == content, f"Changed bytes: {name}"
    assert all(PRIVATE_SENTINEL not in content for content in actual.values())


def check_wheel(wheel, intended):
    with zipfile.ZipFile(wheel) as archive:
        actual = {name: archive.read(name) for name in archive.namelist()}
    metadata = {f"plaina-0.1.0.dist-info/{name}"
                for name in ("METADATA", "WHEEL", "top_level.txt", "RECORD")}
    assert metadata <= actual.keys()
    check_inventory(actual, intended, metadata)


def run(*command, cwd):
    result = subprocess.run(
        command, cwd=cwd, capture_output=True, text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="module")
def installed_package(tmp_path_factory):
    scratch = tmp_path_factory.mktemp("pkg")
    source = scratch / "source"
    shutil.copytree(
        ROOT, source,
        ignore=shutil.ignore_patterns(
            ".git", ".codex", ".venv", "*.egg-info", "__pycache__",
            ".pytest_cache", "build", "dist",
        ),
    )
    # Small static fixtures exercise each currently supported runtime asset type
    # even in a checkout containing only Text. Real host assets use these paths.
    for name, content in {
        "web/_package_probe.html": (
            b'<link rel="stylesheet" href="_package_probe.css">'
            b'<script type="module" src="_package_probe.js"></script>'
        ),
        "web/_package_probe.css": b"body { color: navy; }\n",
        "web/_package_probe.js": b"export const label = 'caf\xc3\xa9';\n",
    }.items():
        path = source / "src/plaina" / name
        assert not path.exists() or path.read_bytes() == content
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    runtime_source = file_bytes(source, (
        "src/plaina/**/*.py", "src/plaina/web/*.html",
        "src/plaina/web/*.css", "src/plaina/web/*.js",
    ))
    runtime = {name.removeprefix("src/"): content for name, content in runtime_source.items()}
    intended = runtime_source | file_bytes(source, (
        "LICENSE", "README.md", "MANIFEST.in", "pyproject.toml", "examples/*.py", "docs/*.md",
        "tests/**/*.py", "tests/**/*.mjs",
    ))
    assert {"src/plaina/text.py", "examples/text.py", "docs/development.md",
            "tests/test_package.py", "tests/test_text.py"} <= intended.keys()
    assert "LICENSE" in intended
    wheel_inputs = runtime | {"plaina-0.1.0.dist-info/licenses/LICENSE": intended["LICENSE"]}

    # Plant excluded inputs after selecting the public inputs. Include private
    # files beside runtime assets to exercise direct wheels as well as sdists.
    for name in (
        ".env", ".codex/private.txt", ".state/workspace.sqlite3", "private.txt",
        "docs/private/notes.md", "docs/engineering/package-private.md",
        "examples/private/notes.py", "tests/private.txt", "src/plaina/private.txt",
        "src/plaina/.env", "src/plaina/web/private.txt", "src/plaina/web/private.json",
        "src/plaina/web/_package_probe.js.map", "src/plaina/web/.env",
        "src/plaina/web/__pycache__/private.pyc", "src/unintended/__init__.py",
    ):
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(PRIVATE_SENTINEL)
    run(
        sys.executable, "-I", "-c",
        "from setuptools.build_meta import build_sdist; build_sdist('dist')",
        cwd=source,
    )
    sdists = list((source / "dist").glob("*.tar.gz"))
    assert len(sdists) == 1
    unpacked = scratch / "unpacked"
    with tarfile.open(sdists[0]) as archive:
        files = {
            Path(member.name).relative_to(Path(member.name).parts[0]).as_posix():
                archive.extractfile(member).read()
            for member in archive.getmembers() if member.isfile()
        }
        generated = {
            "PKG-INFO", "setup.cfg",
            "src/plaina.egg-info/PKG-INFO", "src/plaina.egg-info/SOURCES.txt",
            "src/plaina.egg-info/dependency_links.txt", "src/plaina.egg-info/requires.txt",
            "src/plaina.egg-info/top_level.txt",
        }
        check_inventory(files, intended, generated)
        archive.extractall(unpacked, filter="data")
    projects = list(unpacked.iterdir())
    assert len(projects) == 1
    wheels = scratch / "wheels"
    run(
        sys.executable, "-I", "-m", "pip", "wheel", "--no-index", "--no-deps",
        "--no-build-isolation", "--wheel-dir", str(wheels), str(projects[0]), cwd=scratch,
    )
    artifacts = list(wheels.glob("*.whl"))
    assert len(artifacts) == 1
    check_wheel(artifacts[0], wheel_inputs)
    direct = scratch / "direct-wheels"
    run(
        sys.executable, "-I", "-m", "pip", "wheel", "--no-index", "--no-deps",
        "--no-build-isolation", "--wheel-dir", str(direct), str(source), cwd=scratch,
    )
    direct_wheel, = direct.glob("*.whl")
    check_wheel(direct_wheel, wheel_inputs)
    environment = scratch / "env"
    run(sys.executable, "-I", "-m", "venv", str(environment), cwd=scratch)
    python = environment / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    run(
        str(python), "-I", "-m", "pip", "install", "--no-index", "--no-deps",
        str(artifacts[0]), cwd=scratch,
    )
    return python, scratch, projects[0], runtime


def test_wheel_import_and_operations_without_source_path_or_dev_dependencies(installed_package):
    python, scratch, extracted, runtime = installed_package
    project = tomllib.loads((extracted / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    modules = sorted(
        name.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
        for name in runtime if name.endswith(".py")
    )
    output = run(str(python), "-I", "-c", """
import importlib
import importlib.metadata as metadata
import importlib.util
import json
import pathlib
import sys
import plaina
from plaina.text import join, template, text

location = pathlib.Path(plaina.__file__).resolve()
assert location.is_relative_to(pathlib.Path(sys.prefix).resolve()), location
assert importlib.util.find_spec('pytest') is None
package = metadata.metadata('plaina')
requirements = metadata.requires('plaina') or []
assert [item for item in requirements if 'extra == "dev"' not in item] == json.loads(sys.argv[1])
modules = json.loads(sys.argv[2])
for name in modules:
    module = importlib.import_module(name)
    assert pathlib.Path(module.__file__).resolve().is_relative_to(pathlib.Path(sys.prefix).resolve()), name
print(json.dumps({
    'name': package['Name'], 'version': metadata.version('plaina'),
    'python': package['Requires-Python'],
    'modules': modules,
    'result': template('Review:\\n${body}', {'body': join((text('α'), text(' 東京\\r\\n')), '|')}),
}))
""", json.dumps(project["dependencies"]), json.dumps(modules), cwd=scratch)
    assert json.loads(output) == {
        "name": "plaina", "version": "0.1.0", "python": ">=3.13",
        "modules": modules,
        "result": "Review:\nα| 東京\r\n",
    }
    assert run(str(python), "-I", "-m", "pip", "check", cwd=scratch).strip() == "No broken requirements found."


def test_installed_license_matches_declared_source(installed_package):
    python, scratch, _, _ = installed_package
    output = run(str(python), "-I", "-W", "error", "-c", """
from hashlib import sha256
from importlib.metadata import distribution

package = distribution('plaina')
assert package.metadata.get_all('License-File') == ['LICENSE']
license_file, = [path for path in package.files if path.name == 'LICENSE']
print(sha256(license_file.read_binary()).hexdigest())
""", cwd=scratch)
    assert output.strip() == sha256((ROOT / "LICENSE").read_bytes()).hexdigest()


def test_installed_graph_preview_play_and_replay_across_processes(installed_package):
    python, scratch, extracted, _ = installed_package
    example = scratch / "standalone-graph.py"
    shutil.copyfile(extracted / "examples/graph.py", example)
    workspace = scratch / "standalone-workspace"
    sink = workspace / "output.txt"
    # The example writes a text stream, whose newline is platform-native.
    line = ("alphabeta" + os.linesep).encode("utf-8")

    def invoke(*args):
        output = run(str(python), "-I", "-X", "utf8", str(example), str(workspace), *args, cwd=scratch)
        assert "Preview: alphabeta\n" in output
        return output

    invoke()
    assert not sink.exists(), "Opening and previewing must not execute the sink."
    first = invoke("--play", "p1")
    assert "Output: alphabeta\n" in first
    assert sink.read_bytes() == line
    assert invoke("--play", "p1") == first, "A reopened host must return the original occurrence."
    assert sink.read_bytes() == line, "Replaying a command must not repeat its effect."
    second = invoke("--play", "p2")
    assert "Output: alphabeta\n" in second
    assert second != first, "A deliberate repeat must create a new occurrence."
    assert sink.read_bytes() == line * 2


def test_installed_archive_retains_and_reopens_exact_file_bytes(installed_package):
    python, scratch, extracted, _ = installed_package
    output = run(str(python), "-I", "-X", "utf8", str(extracted / "examples/archives.py"), cwd=scratch)
    assert output == (
        "Retained text: 'alpha😀\\r\\nβeta\\n'\n"
        "Members: ['研究/notes.txt']\n"
        "Published: 1 immutable File\n"
        "Reopened bytes: exact\n"
    )


def test_example_runs_against_installed_wheel_from_outside_checkout(installed_package):
    python, scratch, extracted, _ = installed_package
    output = run(str(python), "-I", "-X", "utf8", str(extracted / "examples/text.py"), cwd=scratch)
    assert output == (
        "Review request:\n"
        "Preserve input order and exact whitespace.\n"
        "Check empty inputs and Unicode: café / 東京.\n"
    )


def test_installed_runtime_modules_and_resources_match_source_bytes(installed_package):
    python, scratch, _, runtime = installed_package
    expected = {name.removeprefix("plaina/"): sha256(content).hexdigest()
                for name, content in runtime.items()}
    output = run(str(python), "-I", "-c", """
from hashlib import sha256
from importlib.resources import files
import json
import pathlib
import sys
import plaina
assert pathlib.Path(plaina.__file__).resolve().is_relative_to(pathlib.Path(sys.prefix).resolve())
root = files('plaina')
expected = json.loads(sys.argv[1])
print(json.dumps({name: sha256(root.joinpath(name).read_bytes()).hexdigest() for name in expected}))
""", json.dumps(expected), cwd=scratch)
    assert json.loads(output) == expected
