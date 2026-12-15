# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""The check ``mcuctl omip`` runs on the board for modules its firmware has.

The check's own code runs here, in this Python and in a desktop MicroPython
when one is on the PATH, with a folder standing in for the firmware's
``.frozen``. MicroPython reads ``.frozen`` as the firmware itself, never as a
folder, so the folder goes by another name.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_helpers import _load_sidecar

PROBE = _load_sidecar().Session._OMIP_FIRMWARE_PROBE.replace("'.frozen'", "'firmware'")

# A module whose body does work when it runs, as a driver that starts a timer does.
WORKER = "import sys\nopen('ran', 'w').write('ran')\n"


class FirmwareProbe(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        frozen = self.root / "firmware"
        (frozen / "worker").mkdir(parents=True)
        (frozen / "worker" / "__init__.py").write_text(WORKER)
        (frozen / "plain.py").write_text(WORKER)

    def script(self, names):
        return (
            "import sys\n"
            "sys.path.append('firmware')\n"
            + PROBE
            + "print(repr(_mcuctl_firmware(%r, '/lib')))\n" % (names,)
        )

    def check(self, python, names):
        out = subprocess.run(
            [python, "-c", self.script(names)], cwd=self.root, capture_output=True, text=True, timeout=60
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.strip().splitlines()[-1]

    def pythons(self):
        found = [sys.executable]
        micropython = os.environ.get("MCUCTL_TEST_MICROPYTHON") or shutil.which("micropython")
        if micropython:
            found.append(micropython)
        return found

    def test_a_module_found_is_not_run(self):
        for python in self.pythons():
            with self.subTest(python=python):
                answer = self.check(python, ["worker", "plain", "absent"])
                self.assertEqual(answer.replace('"', "'"), "(['frozen', 'frozen', None], (), {})")
                self.assertFalse((self.root / "ran").exists(), "the check ran the module's body")


if __name__ == "__main__":
    unittest.main()
