"""Load the real browser components from an sdist-rebuilt installed wheel."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import zipfile

import pytest

from test_package import installed_package, run


ROOT = Path(__file__).resolve().parents[1]
ASSETS = ("components.js", "components.css")


def browser_check(suite, assets, cwd):
    return subprocess.run(
        ["node", "--test", "--test-reporter=tap", str(suite)], cwd=cwd,
        env={**os.environ, "PLAINA_COMPONENT_ASSETS": str(assets)},
        capture_output=True, text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


@pytest.fixture(scope="module")
def packaged_components(installed_package):
    python, scratch, extracted, runtime = installed_package
    installed = Path(run(str(python), "-I", "-c", """
from importlib.resources import files
from pathlib import Path
import sys
import plaina
assert Path(plaina.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
print(files('plaina').joinpath('web'))
""", cwd=scratch).strip())
    expected = {name: runtime[f"plaina/web/{name}"] for name in ASSETS}
    suite = scratch / "test_components.mjs"
    shutil.copyfile(extracted / "tests/browser/test_components.mjs", suite)
    sdist, = (scratch / "source/dist").glob("*.tar.gz")
    shutil.copyfile(sdist, scratch / sdist.name)
    # Only installed resources and a copied test runner remain reachable by the
    # static host. Neither the source build tree nor the extracted sdist remains.
    shutil.rmtree(scratch / "source")
    shutil.rmtree(extracted.parent)
    assert not (scratch / "src").exists()
    assert not (scratch / "web").exists()
    return python, scratch, installed, expected, suite


def test_distribution_and_installed_component_bytes(packaged_components):
    _, scratch, installed, expected, _ = packaged_components
    receipt = {"assets": {}, "artifacts": {}}
    for name, data in expected.items():
        assert (installed / name).read_bytes() == data
        receipt["assets"][name] = sha256(data).hexdigest()
    for artifact in sorted(scratch.rglob("*.whl")) + sorted(scratch.rglob("*.tar.gz")):
        receipt["artifacts"][str(artifact.relative_to(scratch))] = sha256(artifact.read_bytes()).hexdigest()
        if artifact.suffix == ".whl":
            with zipfile.ZipFile(artifact) as archive:
                for name, data in expected.items():
                    assert archive.read(f"plaina/web/{name}") == data
                assert "web/components.js" not in archive.namelist()
        else:
            with tarfile.open(artifact) as archive:
                prefix = archive.getnames()[0].split("/")[0]
                for name, data in expected.items():
                    assert archive.extractfile(f"{prefix}/src/plaina/web/{name}").read() == data
                assert f"{prefix}/web/components.js" not in archive.getnames()
    assert len(receipt["artifacts"]) == 3, "One sdist, direct wheel and rebuilt wheel required."
    (scratch / "component-hashes.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    print(f"Component artifact evidence: {scratch}")


def test_installed_components_in_real_browser_without_source(packaged_components):
    _, scratch, installed, _, suite = packaged_components
    result = browser_check(suite, installed, scratch)
    (scratch / "installed-browser.stdout.txt").write_text(result.stdout, encoding="utf-8")
    (scratch / "installed-browser.stderr.txt").write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, result.stdout + result.stderr
    counts = {name: int(count) for name, count in re.findall(
        r"^# (tests|pass|fail|cancelled|skipped) (\d+)$", result.stdout, re.MULTILINE,
    )}
    assert counts["tests"] > 0
    assert counts["pass"] == counts["tests"]
    assert counts["cancelled"] == counts["skipped"] == 0
    assert "# fail 0" in result.stdout


@pytest.mark.parametrize("name", ASSETS)
def test_import_success_cannot_hide_missing_component_resources(packaged_components, name):
    python, scratch, installed, _, suite = packaged_components
    path = installed / name
    data = path.read_bytes()
    try:
        path.unlink()
        # The runtime imports successfully, but actual resource access must fail.
        output = run(str(python), "-I", "-c", """
from importlib.resources import files
import plaina
import sys
try:
    files('plaina').joinpath('web', sys.argv[1]).read_bytes()
except FileNotFoundError:
    print('Imported package; resource is absent.')
else:
    raise AssertionError('Missing asset unexpectedly loaded.')
""", name, cwd=scratch)
        assert output.strip() == "Imported package; resource is absent."
        # Running beside a valid checkout must still fail for this installed path.
        result = browser_check(suite, installed, ROOT)
        (scratch / f"missing-{name}.txt").write_text(result.stdout + result.stderr, encoding="utf-8")
        assert result.returncode != 0
        assert "ENOENT" in result.stdout + result.stderr
        assert name in result.stdout + result.stderr
    finally:
        path.write_bytes(data)


def test_installed_entrypoints_cannot_fall_back_to_source_checkout(packaged_components):
    _, scratch, _, _, suite = packaged_components
    broken = scratch / "source-entrypoints"
    broken.mkdir()
    (broken / "components.js").write_text(
        "export { createTextView, createOutputView } from '../src/plaina/web/components.js';\n",
        encoding="utf-8",
    )
    (broken / "components.css").write_text(
        '@import "../src/plaina/web/components.css";\n', encoding="utf-8",
    )
    # These source entrypoints require ../src/plaina/web. An installed static
    # directory must reject that dependency even while the checkout exists.
    result = browser_check(suite, broken, ROOT)
    (scratch / "source-fallback-failure.txt").write_text(result.stdout + result.stderr, encoding="utf-8")
    assert result.returncode != 0
    assert "Failed to fetch dynamically imported module" in result.stdout + result.stderr
