"""Exercise port layout and wiring on the installed loopback workspace."""

import os
import queue
import subprocess
import threading

from test_package import installed_package


def test_long_port_labels_keep_the_gap_clear(installed_package, tmp_path):
    python, scratch, extracted, _ = installed_package
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    with subprocess.Popen(
        [python, "-I", "-B", "-m", "plaina.host", tmp_path / "workspace", "--port", "0"],
        cwd=scratch, stdout=subprocess.PIPE, text=True, creationflags=flags,
    ) as host:
        try:
            lines = queue.Queue()
            threading.Thread(target=lambda: lines.put(host.stdout.readline()), daemon=True).start()
            url = lines.get(timeout=15).strip()
            assert url.startswith("http://127.0.0.1:") and url.endswith("/"), url
            result = subprocess.run(
                ["node", "--test", "--test-reporter=tap", "--test-name-pattern=^long port labels",
                 extracted / "tests/browser/test_workbench.mjs"],
                cwd=scratch, creationflags=flags, timeout=90, capture_output=True,
                text=True, encoding="utf-8",
                env={**os.environ, "PLAINA_PORT_HITS_URL": url, "PLAINA_TEST_TMPDIR": str(tmp_path)},
            )
            print(url, tmp_path, result.stdout, result.stderr, sep="\n")
            assert result.returncode == 0
            assert "ok 1 - long port labels" in result.stdout
            assert "# pass 1\n" in result.stdout and "# skipped 0\n" in result.stdout
        finally:
            host.terminate()
            host.wait(timeout=15)
