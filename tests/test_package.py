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
    # Recognizable private fixtures must stay out of both built artifacts.
    (source / ".env").write_text("PRIVATE_PACKAGE_SENTINEL=not-a-secret\n", encoding="utf-8")
    (source / ".codex").mkdir()
    (source / ".codex" / "private.txt").write_text("private fixture", encoding="utf-8")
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
            Path(member.name).relative_to(Path(member.name).parts[0]).as_posix()
            for member in archive.getmembers() if member.isfile()
        }
        assert {"examples/text.py", "docs/development.md", "tests/test_package.py"} <= files
        assert files <= {
            "MANIFEST.in", "PKG-INFO", "README.md", "pyproject.toml", "setup.cfg",
            "examples/text.py", "docs/development.md",
            "src/plaina/__init__.py", "src/plaina/text.py",
            "src/plaina.egg-info/PKG-INFO", "src/plaina.egg-info/SOURCES.txt",
            "src/plaina.egg-info/dependency_links.txt", "src/plaina.egg-info/requires.txt",
            "src/plaina.egg-info/top_level.txt", "tests/test_text.py", "tests/test_package.py",
        }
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
        assert set(archive.namelist()) == {
            "plaina/__init__.py", "plaina/text.py", "plaina-0.1.0.dist-info/METADATA",
            "plaina-0.1.0.dist-info/WHEEL", "plaina-0.1.0.dist-info/top_level.txt",
            "plaina-0.1.0.dist-info/RECORD",
        }
    environment = scratch / "env"
    run(sys.executable, "-I", "-m", "venv", str(environment), cwd=scratch)
    python = environment / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    run(
        str(python), "-I", "-m", "pip", "install", "--no-index", "--no-deps",
        str(artifacts[0]), cwd=scratch,
    )
    return python, scratch, projects[0]


def test_wheel_import_and_operations_without_source_path_or_dev_dependencies(installed_package):
    python, scratch, _ = installed_package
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
    python, scratch, extracted = installed_package
    output = run(str(python), "-I", "-X", "utf8", str(extracted / "examples/text.py"), cwd=scratch)
    assert output == (
        "Review request:\n"
        "Preserve input order and exact whitespace.\n"
        "Check empty inputs and Unicode: café / 東京.\n"
    )
