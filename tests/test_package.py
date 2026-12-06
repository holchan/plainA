"""Exercise source distribution, wheel installation and imports in a fresh venv."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import zipfile

import pytest


ROOT = Path(__file__).resolve().parents[1]


def run(*command, cwd):
    result = subprocess.run(
        command, cwd=cwd, capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="module")
def installed_package(tmp_path_factory):
    scratch = tmp_path_factory.mktemp("pkg")
    source = scratch / "source"
    source.mkdir()
    for name in ("pyproject.toml", "README.md"):
        shutil.copyfile(ROOT / name, source / name)
    shutil.copytree(ROOT / "src", source / "src", ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"))
    run(
        sys.executable, "-I", "-c",
        "from setuptools.build_meta import build_sdist; build_sdist('dist')",
        cwd=source,
    )
    sdists = list((source / "dist").glob("*.tar.gz"))
    assert len(sdists) == 1
    unpacked = scratch / "unpacked"
    with tarfile.open(sdists[0]) as archive:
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
    with zipfile.ZipFile(artifacts[0]) as archive:
        assert {name for name in archive.namelist() if name.endswith(".py")} == {
            "plaina/__init__.py", "plaina/text.py",
        }
    environment = scratch / "env"
    run(sys.executable, "-I", "-m", "venv", str(environment), cwd=scratch)
    python = environment / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    run(
        str(python), "-I", "-m", "pip", "install", "--no-index", "--no-deps",
        str(artifacts[0]), cwd=scratch,
    )
    return python, scratch


def test_wheel_import_and_operations_without_source_path_or_dev_dependencies(installed_package):
    python, scratch = installed_package
    output = run(str(python), "-I", "-c", """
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
assert all('extra == "dev"' in requirement for requirement in metadata.requires('plaina') or [])
print(json.dumps({
    'name': package['Name'], 'version': metadata.version('plaina'),
    'python': package['Requires-Python'],
    'result': template('Review:\\n${body}', {'body': join((text('α'), text(' 東京\\r\\n')), '|')}),
}))
""", cwd=scratch)
    assert json.loads(output) == {
        "name": "plaina", "version": "0.1.0", "python": ">=3.13",
        "result": "Review:\nα| 東京\r\n",
    }


def test_example_runs_against_installed_wheel_from_outside_checkout(installed_package):
    python, scratch = installed_package
    output = run(str(python), "-I", "-X", "utf8", str(ROOT / "examples/text.py"), cwd=scratch)
    assert output == (
        "Review request:\n"
        "Preserve input order and exact whitespace.\n"
        "Check empty inputs and Unicode: café / 東京.\n"
    )
