"""Place a report through the browser served by the installed wheel."""

import os
import subprocess

from test_package import installed_package


def test_place_same_title_by_identity(installed_package, tmp_path):
    python, scratch, extracted, _ = installed_package
    result = subprocess.run(
        ["node", "--test", "--test-reporter=tap",
         extracted / "tests/browser/test_workflow_palette_identity.mjs"],
        cwd=scratch, capture_output=True, text=True, encoding="utf-8", timeout=90,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        env={**os.environ, "PLAINA_INSTALLED_PYTHON": str(python),
             "PLAINA_TEST_TMPDIR": str(tmp_path)},
    )
    print(tmp_path, result.stdout, result.stderr, sep="\n")
    assert result.returncode == 0
    assert "ok 1 - place the intended report" in result.stdout
    assert "# pass 1\n" in result.stdout and "# skipped 0\n" in result.stdout
