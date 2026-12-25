# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""`mcuctl convert-secrets`: a secrets.py becomes a settings.toml, and no value is ever shown.

Every value here is made up. The round-trip tests run the written file through
a real CircuitPython's ``os.getenv`` and the boot.py block through a real
MicroPython; point ``OMNIPYTHON_MICROPYTHON`` and ``OMNIPYTHON_CIRCUITPYTHON``
at unix builds to run them, otherwise they skip.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from mcuctl import cli, convert_secrets, wifiboard

SRC = str(Path(__file__).resolve().parents[1] / "src")

#: Values with every character that has needed escaping, none of them real.
AWKWARD = {
    "quote": 'say "hi" now',
    "backslash": "C:\\net\\pass",
    "hash": "pass#word # not a comment",
    "unicode": "caf\u00e9 \u65e5\u672c\u8a9e \U0001f4f6",
    "controls": "tab\there\nnewline\rreturn\x01bell\x7f",
    "spaces": "  padded  ",
    "empty": "",
    "lookalikes": "\\u0041 [table] key = 'x'",
    "equals": "a=b=c",
}

SECRET_FILE = (
    "# my network\n"
    'WIFI_SSID = "ssid-' + "marker-7731" + '"\n'
    'WIFI_PASSWORD = "pw-marker-4410"\n'
    'API_TOKEN = "tok-marker-9902"\n'
    "PORT = 8080\n"
    "RATIO = 1.5\n"
)
MARKERS = ("marker-7731", "marker-4410", "marker-9902", "8080", "1.5")


def interpreter(name):
    path = os.environ.get(name)
    return path if path and os.access(path, os.X_OK) else None


def python_literal(text):
    return repr(text)


class Scratch(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)

    def write(self, text, name="secrets.py"):
        path = self.dir / name
        path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
        return path

    def run_cli(self, *args):
        """Run the command in this process; return (exit status, stdout, stderr, log text)."""
        out, err = io.StringIO(), io.StringIO()
        logs = io.StringIO()
        handler = logging.StreamHandler(logs)
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        status = 0
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    cli.main(["convert-secrets", *map(str, args)])
                except SystemExit as e:
                    status = e.code if isinstance(e.code, int) else 1
                    if isinstance(e.code, str):
                        print(e.code, file=sys.stderr)
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
        return status, out.getvalue(), err.getvalue(), logs.getvalue()


class ParseTests(unittest.TestCase):
    def values(self, source):
        return convert_secrets.parse_secrets(source.encode("utf-8")).values

    def test_every_shape_people_used_for_the_wifi_login(self):
        for text in (
            'WIFI_SSID = "n"\nWIFI_PASSWORD = "p"\n',
            'SSID = "n"\nPASSWORD = "p"\n',
            'ssid = "n"\npassword = "p"\n',
            'wifi_ssid = "n"\nwifi_password = "p"\n',
            'secrets = {"ssid": "n", "password": "p"}\n',
            'secrets = {"ssid": "n", "password": "p"}\nWIFI_SSID = "n"\nWIFI_PASSWORD = "p"\n',
            'CIRCUITPY_WIFI_SSID = "n"\nCIRCUITPY_WIFI_PASSWORD = "p"\n',
        ):
            self.assertEqual(
                self.values(text), {"CIRCUITPY_WIFI_SSID": "n", "CIRCUITPY_WIFI_PASSWORD": "p"}, text
            )

    def test_other_strings_and_integers_keep_their_names(self):
        got = self.values(
            'WIFI_SSID = "n"\nAPI_TOKEN = "t"\nPORT = 80\nsecrets = {"ssid": "n", "aio_username": "u", "aio_key": "k"}\n'
        )
        self.assertEqual(
            got,
            {"CIRCUITPY_WIFI_SSID": "n", "API_TOKEN": "t", "PORT": 80, "aio_username": "u", "aio_key": "k"},
        )

    def test_two_shapes_with_different_values_stop_naming_the_key_only(self):
        with self.assertRaises(convert_secrets.ConvertError) as caught:
            self.values('WIFI_SSID = "one-marker"\nsecrets = {"ssid": "two-marker", "password": "p"}\n')
        self.assertIn("CIRCUITPY_WIFI_SSID", str(caught.exception))
        self.assertNotIn("marker", str(caught.exception))

    def test_a_name_assigned_twice_takes_the_last_value_as_python_would(self):
        self.assertEqual(self.values('A = "1"\nA = "2"\n'), {"A": "2"})

    def test_what_settings_toml_cannot_hold_is_named_and_the_rest_kept(self):
        parsed = convert_secrets.parse_secrets(
            b'OK = "x"\nF = 1.5\nB = True\nL = ["a"]\nE = "a" + "b"\nN = None\nC = os.environ["HOME"]\nBY = b"x"\n'
            b"a, b = 1, 2\n"
        )
        self.assertEqual(parsed.values, {"OK": "x"})
        self.assertEqual({n for n, _ in parsed.skipped}, {"F", "B", "L", "E", "N", "C", "BY", "(line 9)"})

    def test_assignments_inside_blocks_are_reported_by_name_and_line_never_value(self):
        source = (
            "import os\n"
            "try:\n"
            '    A = "a-marker"\n'
            "except Exception:\n"
            '    A = "b-marker"\n'
            "if os.name:\n"
            '    B = "c-marker"\n'
            "with open('x') as f:\n"
            '    C = "d-marker"\n'
            "for i in range(2):\n"
            '    D = "e-marker"\n'
            "while 0:\n"
            '    E: str = "f-marker"\n'
            "if 1:\n"
            "    if 1:\n"
            '        secrets = {"ssid": "g-marker"}\n'
            'OK = "x"\n'
            'OK += "y-marker"\n'
        )
        parsed = convert_secrets.parse_secrets(source.encode())
        self.assertEqual(parsed.values, {"OK": "x"})
        names = {n for n, _ in parsed.skipped}
        for want in ("A (line 3)", "A (line 5)", "B (line 7)", "C (line 9)", "D (line 11)", "E (line 13)"):
            self.assertIn(want, names)
        self.assertTrue(any(n.startswith("secrets") and "line 16" in n for n in names), names)
        self.assertTrue(any("line 18" in n for n in names), names)
        self.assertNotIn("marker", repr(parsed.skipped))

    def test_nothing_is_ever_executed(self):
        marker = Path(tempfile.gettempdir()) / "mcuctl-convert-must-not-run"
        marker.unlink(missing_ok=True)
        self.addCleanup(lambda: marker.unlink(missing_ok=True))
        source = "import os\nos.system('touch %s')\nX = open('%s', 'w').write('x')\nY = \"y\"\n" % (marker, marker)
        self.assertEqual(self.values(source), {"Y": "y"})
        self.assertFalse(marker.exists())

    def test_a_name_that_cannot_be_a_key_is_reported_without_its_value(self):
        parsed = convert_secrets.parse_secrets('secrets = {"api-key": "v-marker", "ok": "w"}\n'.encode())
        self.assertEqual(parsed.values, {"ok": "w"})
        self.assertNotIn("marker", repr(parsed.skipped))
        self.assertEqual(len(parsed.skipped), 1)


class QuoteTests(unittest.TestCase):
    def test_what_is_written_reads_back_through_our_reader(self):
        for name, value in AWKWARD.items():
            with self.subTest(name):
                self.assertEqual(convert_secrets._read_value(convert_secrets.quote(value)), value)

    def test_a_standard_toml_parser_agrees(self):
        try:
            import tomllib
        except ImportError:
            self.skipTest("needs Python 3.11 or later")
        for name, value in AWKWARD.items():
            with self.subTest(name):
                self.assertEqual(tomllib.loads("K = " + convert_secrets.quote(value))["K"], value)


class ConvertTests(Scratch):
    def test_a_run_writes_settings_beside_the_file_and_prints_names_only(self):
        src = self.write(SECRET_FILE)
        status, out, err, logs = self.run_cli(src)
        self.assertEqual(status, 1)  # RATIO is a float
        dest = self.dir / "settings.toml"
        self.assertEqual(
            dest.read_text(encoding="utf-8"),
            'CIRCUITPY_WIFI_SSID = "ssid-marker-7731"\nCIRCUITPY_WIFI_PASSWORD = "pw-marker-4410"\n'
            'API_TOKEN = "tok-marker-9902"\nPORT = 8080\n',
        )
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)
        self.assertIn("Wrote 4 key(s)", out)
        self.assertIn(str(dest), out)
        self.assertIn("RATIO", err)
        self.assertIn("couldn't be carried over", err)
        self.assertNotIn("you can delete", out)
        self.assertIn("Keep secrets.py", out)
        self.assertTrue(src.exists())
        for text in (out, err, logs):
            for marker in MARKERS:
                self.assertNotIn(marker, text)

    def test_a_skipped_block_assignment_stops_the_delete_advice_and_exits_one(self):
        src = self.write('WIFI_SSID = "n"\ntry:\n    WIFI_PASSWORD = "p-marker"\nexcept OSError:\n    pass\n')
        status, out, err, _ = self.run_cli(src)
        self.assertEqual(status, 1)
        self.assertIn("WIFI_PASSWORD (line 3)", err)
        self.assertNotIn("you can delete", out)
        self.assertNotIn("marker", out + err)

    def test_a_clean_file_exits_zero(self):
        src = self.write('WIFI_SSID = "n"\nWIFI_PASSWORD = "p"\n')
        status, out, err, _ = self.run_cli(src, "-o", self.dir / "out.toml")
        self.assertEqual((status, err), (0, ""))
        self.assertTrue((self.dir / "out.toml").exists())

    def test_a_syntax_error_names_the_line_and_never_shows_it(self):
        src = self.write('A = "fine"\nWIFI_PASSWORD = "pw-marker-4410 oops\nB = 1\n')
        status, out, err, logs = self.run_cli(src)
        self.assertNotEqual(status, 0)
        self.assertIn("line 2", err)
        for text in (out, err, logs):
            self.assertNotIn("marker", text)
        self.assertFalse((self.dir / "settings.toml").exists())

    def test_an_error_in_a_subprocess_leaves_no_value_in_a_traceback_either(self):
        src = self.write('WIFI_PASSWORD = "pw-marker-4410 oops\n')
        proc = subprocess.run(
            [sys.executable, "-X", "dev", "-m", "mcuctl", "convert-secrets", str(src)],
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "PYTHONPATH": SRC},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("marker", proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stdout + proc.stderr)

    def test_null_bytes_and_bad_encodings_do_not_leak(self):
        for data in (b'A = "pw-marker-4410"\x00\n', b'A = "pw-marker-4410 \xff"\n', b"# coding: nope\nA = 'pw-marker-4410'\n"):
            with self.subTest(data=data[:8]):
                src = self.write(data)
                status, out, err, logs = self.run_cli(src)
                self.assertNotEqual(status, 0)
                self.assertNotIn("marker", out + err + logs)

    def test_a_missing_file_and_an_empty_result_stop_plainly(self):
        status, _, err, _ = self.run_cli(self.dir / "nope.py")
        self.assertNotEqual(status, 0)
        self.assertIn("can't read", err)
        status, _, err, _ = self.run_cli(self.write("import os\nX = 1.5\n"))
        self.assertNotEqual(status, 0)
        self.assertIn("nothing", err)

    def test_a_conflicting_pair_writes_nothing(self):
        src = self.write('WIFI_SSID = "one-marker"\nsecrets = {"ssid": "two-marker"}\n')
        status, out, err, logs = self.run_cli(src)
        self.assertNotEqual(status, 0)
        self.assertIn("CIRCUITPY_WIFI_SSID", err)
        self.assertNotIn("marker", out + err + logs)
        self.assertFalse((self.dir / "settings.toml").exists())


class MergeTests(Scratch):
    def convert(self, secrets_text, existing=None, name="settings.toml"):
        src = self.write(secrets_text)
        out = self.dir / name
        if existing is not None:
            out.write_bytes(existing.encode("utf-8") if isinstance(existing, str) else existing)
        return src, out

    def test_every_byte_already_there_stays_and_only_missing_keys_are_added(self):
        existing = "# mine\r\nKEEP = 'single'  # note\r\n\r\nCIRCUITPY_WIFI_SSID = \"n\"\r\n"
        src, out = self.convert('WIFI_SSID = "n"\nWIFI_PASSWORD = "p"\nPORT = 1\n', existing)
        status, stdout, _, _ = self.run_cli(src, "-o", out)
        self.assertEqual(status, 0)
        new = out.read_bytes().decode()
        self.assertEqual(
            new,
            existing + 'CIRCUITPY_WIFI_PASSWORD = "p"\r\nPORT = 1\r\n',
        )
        self.assertIn("same value: CIRCUITPY_WIFI_SSID", stdout)

    def test_new_keys_go_above_the_first_table(self):
        existing = 'A = "a"\n\n[net]\nB = "b"\n'
        src, out = self.convert('WIFI_SSID = "n"\n', existing)
        self.assertEqual(self.run_cli(src, "-o", out)[0], 0)
        self.assertEqual(out.read_text(), 'A = "a"\nCIRCUITPY_WIFI_SSID = "n"\n\n[net]\nB = "b"\n')
        self.assertEqual(
            convert_secrets.existing_values(out.read_text()),
            {"A": "a", "CIRCUITPY_WIFI_SSID": "n"},
        )

    def test_a_file_with_no_final_newline_gets_one_before_the_new_line(self):
        src, out = self.convert('WIFI_SSID = "n"\n', 'A = "a"')
        self.run_cli(src, "-o", out)
        self.assertEqual(out.read_text(), 'A = "a"\nCIRCUITPY_WIFI_SSID = "n"\n')

    def test_a_different_value_names_the_key_and_writes_nothing(self):
        existing = 'CIRCUITPY_WIFI_PASSWORD = "old-marker"\nKEEP = 1\n'
        src, out = self.convert('WIFI_SSID = "n-marker"\nWIFI_PASSWORD = "new-marker"\nPORT = 2\n', existing)
        before = out.read_bytes()
        status, stdout, err, logs = self.run_cli(src, "-o", out)
        self.assertNotEqual(status, 0)
        self.assertIn("CIRCUITPY_WIFI_PASSWORD", err)
        self.assertNotIn("marker", stdout + err + logs)
        self.assertEqual(out.read_bytes(), before)

    def test_an_unreadable_existing_value_counts_as_different(self):
        src, out = self.convert('PORT = 1\n', "PORT = 1.5\n")
        self.assertNotEqual(self.run_cli(src, "-o", out)[0], 0)
        self.assertEqual(out.read_text(), "PORT = 1.5\n")

    def test_a_key_the_same_but_a_different_type_is_different(self):
        src, out = self.convert('PORT = "1"\n', "PORT = 1\n")
        self.assertNotEqual(self.run_cli(src, "-o", out)[0], 0)

    def test_nothing_new_leaves_the_file_untouched(self):
        existing = 'PORT = 1\n'
        src, out = self.convert('PORT = 1\n', existing)
        before = out.stat().st_mtime_ns
        status, stdout, _, _ = self.run_cli(src, "-o", out)
        self.assertEqual(status, 0)
        self.assertIn("Nothing to add", stdout)
        self.assertEqual(out.stat().st_mtime_ns, before)

    def test_a_second_run_is_a_no_op(self):
        src, out = self.convert(SECRET_FILE.replace("RATIO = 1.5\n", ""), None)
        self.assertEqual(self.run_cli(src, "-o", out)[0], 0)
        first = out.read_bytes()
        self.assertEqual(self.run_cli(src, "-o", out)[0], 0)
        self.assertEqual(out.read_bytes(), first)

    def test_an_existing_file_keeps_its_mode_and_no_scratch_file_is_left(self):
        src, out = self.convert('PORT = 2\n', "A = 1\n")
        out.chmod(0o644)
        self.run_cli(src, "-o", out)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o644)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["secrets.py", "settings.toml"])

    def test_a_failed_write_leaves_the_old_file_whole(self):
        src, out = self.convert('PORT = 2\n', "A = 1\n")
        real = os.replace

        def boom(*_a):
            raise OSError(28, "No space left")

        os.replace = boom
        try:
            status, _, err, _ = self.run_cli(src, "-o", out)
        finally:
            os.replace = real
        self.assertNotEqual(status, 0)
        self.assertEqual(out.read_text(), "A = 1\n")
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["secrets.py", "settings.toml"])


@unittest.skipUnless(interpreter("OMNIPYTHON_CIRCUITPYTHON"), "set OMNIPYTHON_CIRCUITPYTHON to a unix CircuitPython")
class CircuitPythonReadsItBack(Scratch):
    #: Mount a FAT drive at /, put the file on it as the board would, ask os.getenv.
    DRIVER = """\
import os, sys
data = open(sys.argv[1], "rb").read()
class Ram:
    def __init__(self):
        self.data = bytearray(512 * 256)
    def readblocks(self, n, buf, off=0):
        buf[:] = self.data[n * 512 + off : n * 512 + off + len(buf)]
    def writeblocks(self, n, buf, off=None):
        off = off or 0
        self.data[n * 512 + off : n * 512 + off + len(buf)] = buf
    def ioctl(self, op, arg):
        return {4: 256, 5: 512}.get(op, 0)
dev = Ram()
os.VfsFat.mkfs(dev)
os.mount(os.VfsFat(dev), "/")
with open("/settings.toml", "wb") as f:
    f.write(data)
for key in sys.argv[2:]:
    value = os.getenv(key)
    print(key, "NONE" if value is None else str(value).encode("utf-8").hex())
"""

    def read_back(self, settings_path, keys):
        driver = self.write(self.DRIVER, "driver.py")
        proc = subprocess.run(
            [interpreter("OMNIPYTHON_CIRCUITPYTHON"), str(driver), str(settings_path), *keys],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-300:])
        got = {}
        for line in proc.stdout.splitlines():
            parts = line.split(" ")
            if len(parts) == 2:
                got[parts[0]] = None if parts[1] == "NONE" else bytes.fromhex(parts[1]).decode("utf-8")
        return got

    def test_awkward_values_come_back_exactly(self):
        lines = ["%s = %s\n" % (name.upper(), python_literal(v)) for name, v in AWKWARD.items()]
        lines += ['secrets = {"ssid": "net %s", "password": %s}\n' % (AWKWARD["quote"].replace('"', "'"), python_literal(AWKWARD["controls"]))]
        lines += ["COUNT = 42\n", "NEGATIVE = -7\n"]
        src = self.write("".join(lines))
        out = self.dir / "settings.toml"
        status, _, err, _ = self.run_cli(src, "-o", out)
        self.assertEqual(status, 0, err)
        keys = [n.upper() for n in AWKWARD] + ["CIRCUITPY_WIFI_SSID", "CIRCUITPY_WIFI_PASSWORD", "COUNT", "NEGATIVE"]
        got = self.read_back(out, keys)
        for name, value in AWKWARD.items():
            with self.subTest(name):
                self.assertEqual(got[name.upper()], value)
        self.assertEqual(got["CIRCUITPY_WIFI_SSID"], "net " + AWKWARD["quote"].replace('"', "'"))
        self.assertEqual(got["CIRCUITPY_WIFI_PASSWORD"], AWKWARD["controls"])
        self.assertEqual((got["COUNT"], got["NEGATIVE"]), ("42", "-7"))

    def test_a_merged_file_reads_back_with_both_the_old_and_new_keys(self):
        out = self.dir / "settings.toml"
        out.write_text('KEEP = "mine"\n[net]\nNOT_READ = "x"\n')
        src = self.write('WIFI_SSID = "n"\nWIFI_PASSWORD = "p#1"\n')
        self.assertEqual(self.run_cli(src, "-o", out)[0], 0)
        got = self.read_back(out, ["KEEP", "CIRCUITPY_WIFI_SSID", "CIRCUITPY_WIFI_PASSWORD"])
        self.assertEqual(got, {"KEEP": "mine", "CIRCUITPY_WIFI_SSID": "n", "CIRCUITPY_WIFI_PASSWORD": "p#1"})


@unittest.skipUnless(interpreter("OMNIPYTHON_MICROPYTHON"), "set OMNIPYTHON_MICROPYTHON to a unix MicroPython")
class BootBlockOnMicroPython(Scratch):
    """The boot.py block, run by a real MicroPython against a converted file."""

    DRIVER = """\
import sys
class Mod:
    pass
net = Mod()
net.STA_IF = 0
class Wlan:
    def active(self, on): pass
    def isconnected(self): return self.up
    def connect(self, ssid, pw): print("JOIN", ssid.encode().hex(), pw.encode().hex()); self.up = True
    up = False
w = Wlan()
net.WLAN = lambda i: w
sys.modules["network"] = net
web = Mod()
web.start = lambda: print("WEBREPL")
sys.modules["webrepl"] = web
if len(sys.argv) <= 3 or sys.argv[3] != "no-cfg":
    sys.modules["webrepl_cfg"] = Mod()
if sys.argv[2] == "none":
    sys.modules["wifi_manager"] = None
elif sys.argv[2] == "manager":
    wm = Mod()
    wm.remember = lambda s, p: print("REMEMBER", s.encode().hex(), p.encode().hex())
    def connect(**k):
        print("CONNECT")
        w.up = True
    wm.connect = connect
    sys.modules["wifi_manager"] = wm
elif sys.argv[2] == "old-manager":
    wm = Mod()
    wm.connect = lambda **k: print("CONNECT")
    sys.modules["wifi_manager"] = wm
exec(open(sys.argv[1]).read())
"""

    def run_block(self, settings_text, manager="none", cfg="cfg"):
        settings = self.write(settings_text, "settings.toml")
        block = self.write(wifiboard.render_block(settings_path=str(settings)), "block.py")
        driver = self.write(self.DRIVER, "driver.py")
        proc = subprocess.run(
            [interpreter("OMNIPYTHON_MICROPYTHON"), str(driver), str(block), manager, cfg],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=self.dir,
        )
        return proc.stdout, proc.stderr

    def converted(self, ssid, password):
        src = self.write("WIFI_SSID = %r\nWIFI_PASSWORD = %r\nOTHER = 'x'\n" % (ssid, password))
        out = self.dir / ("from-secrets-%d.toml" % len(list(self.dir.iterdir())))
        status, _, err, _ = self.run_cli(src, "-o", out)
        self.assertEqual(status, 0, err)
        return out.read_text(encoding="utf-8")

    def test_awkward_login_values_reach_the_manager_exactly(self):
        for name, value in AWKWARD.items():
            with self.subTest(name):
                text = self.converted("net-" + value, value)
                stdout, stderr = self.run_block(text, "manager")
                want = "REMEMBER %s %s" % (("net-" + value).encode().hex(), value.encode().hex())
                self.assertIn(want, stdout.splitlines(), stderr)
                self.assertIn("WEBREPL", stdout)

    def test_with_no_manager_the_block_joins_by_itself(self):
        stdout, _ = self.run_block('CIRCUITPY_WIFI_SSID = "a\\"b"\nCIRCUITPY_WIFI_PASSWORD = "c\\\\d"\n')
        self.assertIn("JOIN %s %s" % ('a"b'.encode().hex(), "c\\d".encode().hex()), stdout)

    def test_a_manager_that_cannot_remember_is_left_to_the_plain_join(self):
        stdout, _ = self.run_block('CIRCUITPY_WIFI_SSID = "n"\nCIRCUITPY_WIFI_PASSWORD = "p"\n', "old-manager")
        self.assertIn("JOIN", stdout)
        self.assertNotIn("CONNECT", stdout)

    def test_the_first_line_for_a_key_wins_and_a_table_ends_the_search(self):
        text = 'CIRCUITPY_WIFI_SSID = "first"\nCIRCUITPY_WIFI_SSID = "second"\n[net]\nCIRCUITPY_WIFI_PASSWORD = "late"\n'
        stdout, _ = self.run_block(text)
        self.assertIn("JOIN %s %s" % (b"first".hex(), b"".hex()), stdout)

    def test_a_missing_ssid_says_so_and_joins_nothing(self):
        stdout, _ = self.run_block('CIRCUITPY_WIFI_PASSWORD = "p"\n')
        self.assertIn("no CIRCUITPY_WIFI_SSID", stdout)
        self.assertNotIn("JOIN", stdout)
        self.assertNotIn(b"p".hex(), stdout)

    def test_with_no_ssid_a_manager_still_tries_the_networks_it_remembers(self):
        for manager in ("manager", "old-manager"):
            with self.subTest(manager):
                stdout, stderr = self.run_block('OTHER = "x"\n', manager)
                self.assertIn("CONNECT", stdout.splitlines(), stderr)
                self.assertNotIn("REMEMBER", stdout)
                self.assertNotIn("JOIN", stdout)
                self.assertNotIn("no CIRCUITPY_WIFI_SSID", stdout)

    def test_a_comment_that_is_not_utf8_does_not_stop_the_join(self):
        text = b'# caf\xe9\nCIRCUITPY_WIFI_SSID = "n"\nCIRCUITPY_WIFI_PASSWORD = "p"\n'
        stdout, stderr = self.run_block(text)
        self.assertIn("JOIN %s %s" % (b"n".hex(), b"p".hex()), stdout, stderr)

    def test_an_eight_digit_escape_reads_the_same_as_the_converter_reads_it(self):
        stdout, stderr = self.run_block(
            'CIRCUITPY_WIFI_SSID = "a\\U0001f4f6b"\nCIRCUITPY_WIFI_PASSWORD = "p\\u00e9"\n', "manager"
        )
        want = "REMEMBER %s %s" % ("a\U0001f4f6b".encode().hex(), "p\u00e9".encode().hex())
        self.assertIn(want, stdout.splitlines(), stderr)

    def test_a_bad_escape_prints_no_part_of_the_value(self):
        stdout, stderr = self.run_block('CIRCUITPY_WIFI_SSID = "n"\nCIRCUITPY_WIFI_PASSWORD = "pw-marker-\\uMARK-tail"\n')
        self.assertNotIn("marker", stdout + stderr)
        self.assertNotIn("MARK", stdout + stderr)

    def test_missing_webrepl_cfg_skips_webrepl_and_prints_setup_help(self):
        stdout, stderr = self.run_block('CIRCUITPY_WIFI_SSID = "n"\nCIRCUITPY_WIFI_PASSWORD = "p"\n', "manager", "no-cfg")
        self.assertNotIn("WEBREPL", stdout, stderr)
        self.assertIn("mcuctl wifi-access: missing webrepl_cfg.py. Run 'import webrepl_setup'.", stdout.splitlines(), stderr)


class BlockNeedsNoSecretsFile(unittest.TestCase):
    def test_no_board_code_imports_a_secrets_module(self):
        for code in (wifiboard.render_block(), wifiboard.cp_enable_code(["CIRCUITPY_WEB_API_PASSWORD"], "x")):
            self.assertNotIn("import secrets", code)
            self.assertNotIn("from secrets", code)


if __name__ == "__main__":
    unittest.main()
