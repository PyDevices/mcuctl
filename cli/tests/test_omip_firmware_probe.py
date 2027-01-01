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

import ast
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcuctl import omip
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

    def test_rom_package_is_not_installed(self):
        rom = self.root / "rom" / "lib"
        (rom / "romworker").mkdir(parents=True)
        (rom / "romworker" / "__init__.py").write_text(WORKER)
        probe = PROBE.replace("'/rom/lib'", repr(str(rom)))
        script = "import sys\nsys.path[:] = ['firmware', %r, '/lib']\n" % str(rom)
        script += probe + "print(repr(_mcuctl_firmware(['romworker'], '/lib')))\n"
        out = subprocess.run([sys.executable, "-c", script], cwd=self.root, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        answer = ast.literal_eval(out.stdout.strip().splitlines()[-1])
        plan = omip.Plan(channel="py", libs="/lib", firmware=lambda names, libs: answer)
        body = {"hashes": [["romworker/__init__.py", "12345678"]]}
        with mock.patch.object(omip, "look_up", return_value=(body, "https://example.test")):
            omip.walk(plan, "romworker", None, ["https://example.test"])
        self.assertEqual(plan.files, [])
        self.assertFalse((self.root / "ran").exists())

    def test_target_ahead_of_rom_can_override_it(self):
        rom = self.root / "rom" / "lib"
        rom.mkdir(parents=True)
        probe = PROBE.replace("'/rom/lib'", repr(str(rom)))
        script = "import sys\nsys.path[:] = ['/lib', %r, 'firmware']\n" % str(rom)
        script += probe + "print(repr(_mcuctl_firmware(['worker'], '/lib')))\n"
        out = subprocess.run([sys.executable, "-c", script], cwd=self.root, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "None")

    def test_rom_before_target_without_frozen_supplies_firmware_info(self):
        rom = self.root / "rom" / "lib"
        rom.mkdir(parents=True)
        (rom / "firmware_info.py").write_text("PACKAGES = {'romworker': '1.0'}\n")
        probe = PROBE.replace("'/rom/lib'", repr(str(rom)))
        script = "import sys\nsys.path[:] = [%r, '/lib']\n" % str(rom)
        script += probe + "print(repr(_mcuctl_packages('/lib')))\n"
        out = subprocess.run([sys.executable, "-c", script], cwd=self.root, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(ast.literal_eval(out.stdout.strip()), {"romworker": "1.0"})

    def test_requirements_use_firmware_paths_and_restore_shadowing_modules(self):
        libs = self.root / "lib"
        libs.mkdir()
        (libs / "local.py").write_text("ready = True\n")
        (libs / "driver.py").write_text("only_in_lib = True\n")
        (self.root / "firmware" / "driver.py").write_text("ready = True\n")
        (self.root / "firmware" / "esp32.py").write_text(
            "HEAP_EXEC = 1\n"
            "def idf_heap_info(cap):\n"
            " assert cap == HEAP_EXEC\n"
            " return [(100000, 80000, 16000, 0), (90000, 60000, 39999, 0)]\n"
        )
        probe = _load_sidecar().Session._OMIP_REQUIREMENTS_PROBE.replace("'.frozen'", "'firmware'")
        script = """
import sys
sys.path[0:0] = ['lib', 'firmware']
import driver, local
path = sys.path[:]
""" + probe + """
print(repr(_mcuctl_requirements(['sys.platform', 'driver.ready', 'driver.only_in_lib', 'local'], True)))
assert sys.path == path
assert sys.modules['driver'] is driver and sys.modules['local'] is local
"""
        for python in self.pythons():
            with self.subTest(python=python):
                out = subprocess.run([python, "-c", script], cwd=self.root, capture_output=True, text=True, timeout=60)
                self.assertEqual(out.returncode, 0, out.stderr)
                features, heap = ast.literal_eval(out.stdout.strip())
                self.assertEqual(features, {"sys.platform": True, "driver.ready": True,
                                            "driver.only_in_lib": False, "local": False})
                self.assertEqual(heap, 39999)


if __name__ == "__main__":
    unittest.main()
