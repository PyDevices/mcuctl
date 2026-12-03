# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""The sidecar ends when stdin closes under a running request (no board required).

A sidecar whose caller was killed went on with its request, holding the
board's serial port for as long as the request took. Under WSL the Windows
sidecar outlives a Linux caller killed on its own, so the closed pipe is the
only sign the caller is gone.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


class OrphanTests(unittest.TestCase):
    def _start(self) -> subprocess.Popen:
        env = dict(os.environ, PYTHONPATH=str(SRC), MCUCTL_SESSION_ID=f"orphan-test-{os.getpid()}")
        env.pop("MCUCTL_EXIT_WITH_PARENT", None)
        proc = subprocess.Popen(
            [sys.executable, "-m", "mcuctl.sidecar"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
        )
        ready = json.loads(proc.stdout.readline())
        self.assertEqual(ready.get("method"), "ready")
        return proc

    def _finish(self, proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        for f in (proc.stdout, proc.stderr):
            f.close()

    def test_closed_stdin_ends_a_running_request(self):
        proc = self._start()
        try:
            # ssdp_scan waits out its whole timeout: a request that runs long.
            proc.stdin.write(json.dumps({"id": 1, "method": "ssdp_scan", "params": {"timeout": 60}}) + "\n")
            proc.stdin.flush()
            time.sleep(1.0)
            self.assertIsNone(proc.poll(), "the sidecar ended before stdin closed")
            start = time.monotonic()
            proc.stdin.close()
            proc.wait(timeout=15)
            self.assertLess(time.monotonic() - start, 10)
            self.assertIn("stdin closed during a request", proc.stderr.read())
        finally:
            self._finish(proc)

    def test_closed_stdin_when_idle_is_a_normal_exit(self):
        proc = self._start()
        try:
            proc.stdin.write(json.dumps({"id": 1, "method": "ping", "params": {}}) + "\n")
            proc.stdin.flush()
            self.assertEqual(json.loads(proc.stdout.readline()).get("id"), 1)
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=15), 0)
        finally:
            self._finish(proc)


if __name__ == "__main__":
    unittest.main()
