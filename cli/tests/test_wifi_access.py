# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""Wi-Fi as a first-class connection: boot.py block, power save, busy boards,
remembered boards and their passwords, mDNS. No board required."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcuctl import boards, cli, config, mdns, sidecar, webrepl, wifiboard

ORIGINAL_BOOT = (
    "# This file is executed on every boot (including wake-boot from deepsleep)\n"
    "#import esp\n#esp.osdebug(None)\n#import webrepl\n#webrepl.start()\n\n\n"
)


def _settings_file(test, text, name="settings.toml"):
    """A settings.toml in a scratch folder that is removed when the test ends."""
    folder = tempfile.TemporaryDirectory()
    test.addCleanup(folder.cleanup)
    path = Path(folder.name) / name
    path.write_text(text, encoding="utf-8")
    return str(path)


class BootBlockTests(unittest.TestCase):
    def test_disable_gives_back_the_original_bytes(self):
        enabled = wifiboard.add_block(ORIGINAL_BOOT)
        self.assertTrue(enabled.endswith(ORIGINAL_BOOT))
        self.assertEqual(wifiboard.remove_block(enabled), ORIGINAL_BOOT)

    def test_the_block_needs_only_what_stock_micropython_has(self):
        block = wifiboard.render_block()
        self.assertIn("import network, time, webrepl", block)
        self.assertNotIn("secrets", block)
        self.assertIn("CIRCUITPY_WIFI_SSID", block)
        self.assertIn("webrepl.start()", block)
        self.assertNotIn("password=", block)
        # The PyDevices helper is an optional first try, never an import that can fail the block.
        self.assertIn("wifi_manager.remember(ssid, pw)", block)
        self.assertIn("wifi_manager.connect(setup=False, deadline_s=30)", block)
        self.assertIn("wifi_manager.connect(setup=False)", block)
        self.assertEqual(block.count("import wifi_manager"), 1)
        compile(block, "boot.py", "exec")

    def test_missing_webrepl_cfg_skips_start_and_prints_setup_help(self):
        import types

        net = types.ModuleType("network")
        net.STA_IF = 0
        net.WLAN = lambda _i: mock.Mock(isconnected=lambda: True)
        web = types.ModuleType("webrepl")
        web.start = mock.Mock(side_effect=TypeError("WebREPL password rejected"))
        block = compile(wifiboard.render_block(), "boot.py", "exec")
        for cfg, message in (
            (None, "mcuctl wifi-access: missing webrepl_cfg.py. Run 'import webrepl_setup'."),
            (types.ModuleType("webrepl_cfg"), "mcuctl wifi-access: TypeError"),
        ):
            with self.subTest(configured=cfg is not None):
                mods = {"network": net, "webrepl": web, "webrepl_cfg": cfg}
                out = io.StringIO()
                web.start.reset_mock()
                with mock.patch.dict(sys.modules, mods), contextlib.redirect_stdout(out):
                    exec(block, {})
                if cfg is None:
                    web.start.assert_not_called()
                else:
                    web.start.assert_called_once_with()
                self.assertEqual(out.getvalue().splitlines(), [message])

    def test_a_block_that_cannot_join_says_so_and_finishes(self):
        """Run the block on this interpreter with stand-ins for the board's modules."""
        import types

        class Wlan:
            def __init__(self, up=False):
                self.up = up

            def active(self, on):
                pass

            def isconnected(self):
                return self.up

            def connect(self, ssid, password):
                self.joined = (ssid, password)

        net = types.ModuleType("network")
        net.STA_IF = 0
        wlan = Wlan()
        net.WLAN = lambda _i: wlan
        started = []
        web = types.ModuleType("webrepl")
        web.start = lambda *a, **k: started.append((a, k))
        path = _settings_file(self, 'CIRCUITPY_WIFI_SSID = "net"\nCIRCUITPY_WIFI_PASSWORD = "pw"\n')
        clock = {"t": 0}
        limit = {"up_at": 0}
        tm = types.ModuleType("time")
        tm.ticks_ms = lambda: clock["t"]
        tm.ticks_diff = lambda a, b: a - b

        def sleep_ms(ms):
            clock["t"] += ms
            if clock["t"] >= limit["up_at"]:
                wlan.up = True

        tm.sleep_ms = sleep_ms
        mods = {
            "network": net, "webrepl": web, "webrepl_cfg": types.ModuleType("webrepl_cfg"),
            "time": tm, "wifi_manager": None,
        }
        block = wifiboard.render_block(settings_path=path)
        for up_at, joined in ((500, True), (10**9, False)):
            limit["up_at"] = up_at
            started.clear()
            wlan.up = False
            clock["t"] = 0
            out = io.StringIO()
            with mock.patch.dict(sys.modules, mods), contextlib.redirect_stdout(out):
                exec(compile(block, "boot.py", "exec"), {})
            self.assertEqual(wlan.joined, ("net", "pw"))
            self.assertEqual(started, [((), {})] if joined else [])
            self.assertEqual("no Wi-Fi yet" in out.getvalue(), not joined)

    def _run_block_with_manager(self, connect, remember=True, settings='CIRCUITPY_WIFI_SSID = "net"\nCIRCUITPY_WIFI_PASSWORD = "pw"\n'):
        """Run the block with a stand-in wifi_manager; return (own join called, started, calls, output)."""
        import types

        class Wlan:
            up = False
            own_join = False

            def active(self, on):
                pass

            def isconnected(self):
                return self.up

            def connect(self, ssid, password):
                self.own_join = True

        wlan = Wlan()
        net = types.ModuleType("network")
        net.STA_IF = 0
        net.WLAN = lambda _i: wlan
        started = []
        web = types.ModuleType("webrepl")
        web.start = lambda *a, **k: started.append(1)
        tm = types.ModuleType("time")
        tm.ticks_ms = lambda: 0
        tm.ticks_diff = lambda a, b: 10**9
        tm.sleep_ms = lambda ms: None
        calls = []
        wm = types.ModuleType("wifi_manager")

        def manager_connect(*a, **k):
            calls.append(k)
            return connect(wlan, calls, **k)

        wm.connect = manager_connect
        if remember:
            wm.remember = lambda ssid, password: calls.append(("remember", ssid, password))
        mods = {
            "network": net, "webrepl": web, "webrepl_cfg": types.ModuleType("webrepl_cfg"),
            "time": tm, "wifi_manager": wm,
        }
        out = io.StringIO()
        block = wifiboard.render_block(settings_path=_settings_file(self, settings))
        with mock.patch.dict(sys.modules, mods), contextlib.redirect_stdout(out):
            exec(compile(block, "boot.py", "exec"), {})
        return wlan.own_join, started, calls, out.getvalue()

    def test_a_manager_with_a_deadline_is_the_only_join(self):
        def connect(wlan, calls, setup, deadline_s):
            return None  # the deadline passed; it keeps joining in the background

        own, started, calls, out = self._run_block_with_manager(connect)
        self.assertEqual(calls, [("remember", "net", "pw"), {"setup": False, "deadline_s": 30}])
        self.assertFalse(own)
        self.assertEqual(started, [])
        self.assertIn("no Wi-Fi yet", out)

    def test_a_manager_that_joins_in_time_starts_webrepl(self):
        def connect(wlan, calls, setup, deadline_s):
            wlan.up = True

        own, started, _calls, _out = self._run_block_with_manager(connect)
        self.assertFalse(own)
        self.assertEqual(started, [1])

    def test_an_older_manager_without_deadline_is_called_without_it(self):
        def connect(wlan, calls, **k):
            if "deadline_s" in k:
                raise TypeError("unexpected keyword argument 'deadline_s'")
            wlan.up = True

        own, started, calls, _out = self._run_block_with_manager(connect)
        self.assertEqual(calls, [("remember", "net", "pw"), {"setup": False, "deadline_s": 30}, {"setup": False}])
        self.assertFalse(own)
        self.assertEqual(started, [1])

    def test_crlf_and_no_final_newline_survive_the_round_trip(self):
        original = "import gc\r\ngc.collect()"
        self.assertEqual(wifiboard.remove_block(wifiboard.add_block(original)), original)

    def test_a_boot_py_mcuctl_created_is_deleted_on_disable(self):
        created = wifiboard.add_block(None)
        self.assertIsNone(wifiboard.remove_block(created))

    def test_an_empty_boot_py_stays_an_empty_file(self):
        self.assertEqual(wifiboard.remove_block(wifiboard.add_block("")), "")

    def test_user_lines_added_after_enable_are_kept(self):
        enabled = wifiboard.add_block(ORIGINAL_BOOT) + "print('mine')\n"
        self.assertEqual(wifiboard.remove_block(enabled), ORIGINAL_BOOT + "print('mine')\n")

    def test_enable_twice_is_refused(self):
        with self.assertRaises(ValueError):
            wifiboard.add_block(wifiboard.add_block(ORIGINAL_BOOT))

    def test_disable_without_a_block_is_refused(self):
        with self.assertRaises(ValueError):
            wifiboard.remove_block(ORIGINAL_BOOT)

    def test_password_rules(self):
        for bad in ("", "abc", "abcdefghij", "pass\nword", "pässwort"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wifiboard.check_new_password(bad)
        self.assertEqual(wifiboard.check_new_password("123456789"), "123456789")

    def test_the_shown_diff_never_holds_the_password(self):
        cfg = wifiboard.webrepl_cfg_text("p4wifi")
        self.assertIn('PASS = "p4wifi"', cfg)
        diff = wifiboard.unified_diff(None, wifiboard.mask_secrets(cfg, "p4wifi"), "/webrepl_cfg.py")
        self.assertNotIn("p4wifi", diff)
        self.assertIn('+PASS = "(new)"', diff)
        self.assertTrue(diff.startswith("--- /dev/null\n+++ /webrepl_cfg.py\n"))

    def test_an_old_block_with_its_password_inline_is_masked_too(self):
        old = "try:\n    webrepl.start(password='sekrit')\nexcept Exception:\n    pass\n"
        self.assertNotIn("sekrit", wifiboard.mask_secrets(old))

    def test_the_cfg_file_is_quoted_like_upstreams(self):
        self.assertEqual(wifiboard.webrepl_cfg_text('a"b\\c').splitlines()[1], 'PASS = "a\\"b\\\\c"')
        self.assertTrue(wifiboard.cfg_is_ours(wifiboard.webrepl_cfg_text("abcd")))
        self.assertEqual(wifiboard.webrepl_cfg_text("abcd").splitlines()[2], 'BASE = "https://workbench.pydevices.com/"')
        self.assertFalse(wifiboard.cfg_is_ours('PASS = "abcd"\n'))


class SettingsTomlTests(unittest.TestCase):
    def test_keys_the_file_defines_itself_are_left_alone(self):
        text = 'CIRCUITPY_WIFI_SSID = "mine"\nOTHER = 1\n'
        self.assertEqual(
            wifiboard.settings_block_keys(text), ["CIRCUITPY_WIFI_PASSWORD", "CIRCUITPY_WEB_API_PASSWORD"]
        )
        self.assertEqual(len(wifiboard.settings_block_keys(None)), 3)

    def test_the_block_round_trips_at_the_top(self):
        original = 'SOMETHING = "x"\n[table]\nk = 1'
        enabled = wifiboard.render_settings_block(list(wifiboard.SETTINGS_KEYS)) + original
        self.assertEqual(wifiboard.remove_block(enabled), original)
        self.assertEqual(wifiboard.settings_keys_outside_block(enabled), {"SOMETHING"} & set(wifiboard.SETTINGS_KEYS))

    def run_on_board(self, keys, webpw, files):
        """Run the code the board runs, on this interpreter, over a dict of files."""

        class File:
            def __init__(self, name, mode):
                self.name, self.mode, self.buf = name, mode, ""
                if "w" not in mode and name not in files:
                    raise OSError(2)

            def read(self):
                return files[self.name]

            def write(self, text):
                self.buf += text

            def close(self):
                if "w" in self.mode:
                    files[self.name] = self.buf

        out = io.StringIO()
        env = {"open": lambda n, m="r": File(n, m), "getattr": getattr}
        with contextlib.redirect_stdout(out):
            exec(wifiboard.cp_enable_code(keys, webpw), env)
        return out.getvalue()

    def test_the_board_writes_the_web_password_block_and_the_preview_matches(self):
        files = {"/settings.toml": 'KEEP = "me"\n'}
        keys = ["CIRCUITPY_WEB_API_PASSWORD"]
        out = self.run_on_board(keys, 'pw"1\\x', files)
        self.assertIsNone(wifiboard.parse_cp_enable(out))
        text = files["/settings.toml"]
        self.assertIn('CIRCUITPY_WEB_API_PASSWORD = "pw\\"1\\\\x"', text)
        self.assertNotIn("secrets", text)
        self.assertEqual(
            wifiboard.mask_secrets(text),
            wifiboard.render_settings_block(keys) + 'KEEP = "me"\n',
        )
        self.assertEqual(wifiboard.remove_block(text), 'KEEP = "me"\n')

    def test_a_new_settings_toml_is_marked_as_created_and_removed_whole(self):
        files = {}
        out = self.run_on_board(["CIRCUITPY_WEB_API_PASSWORD"], "abcd", files)
        self.assertIsNone(wifiboard.parse_cp_enable(out))
        self.assertTrue(files["/settings.toml"].startswith("# >>> mcuctl wifi-access >>> (mcuctl created this file)\n"))
        self.assertIsNone(wifiboard.remove_block(files["/settings.toml"]))


class IdentityProbeTests(unittest.TestCase):
    def test_p4_never_constructs_wlan(self):
        script = """
import sys
sys.path.insert(0, ".")
class BoardSys:
 implementation=type("Implementation", (), {{ "_machine": {machine!r} }})()
 modules=sys.modules
sys.modules["sys"]=BoardSys()
assert "network" not in sys.modules
{prelude}
{probe}
{probe}
"""
        # CI always covers CPython. The same optional binaries as the
        # convert-secrets tests exercise the probe on both board interpreters.
        binaries = (
            sys.executable,
            os.environ.get("OMNIPYTHON_MICROPYTHON"),
            os.environ.get("OMNIPYTHON_CIRCUITPYTHON"),
        )
        machines = (
            "Generic ESP32P4 module with ESP32-P4",
            "Generic ESP32P4 module with pre revision 3 chip and ESP32C6 hosted WIFI with ESP32-P4",
            "Waveshare ESP32-P4-WIFI6-DEV-KIT, USB device on H2 with ESP32-P4",
        )
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "network.py").write_text(
                'STA_IF = 0\n'
                'def hostname():\n'
                ' return "test-board"\n'
                'def WLAN(interface):\n'
                ' print("WLAN constructed")\n'
                ' raise RuntimeError("radio must stay untouched")\n',
                encoding="utf-8",
            )
            Path(folder, "webrepl.py").write_text("listen_s = object()\n", encoding="utf-8")
            for binary in filter(None, binaries):
                for machine in machines:
                    for running in (False, True):
                        with self.subTest(binary=binary, machine=machine, webrepl_started=running):
                            proc = subprocess.run(
                                [binary, "-c", script.format(
                                    machine=machine, prelude="import network,webrepl" if running else "",
                                    probe=wifiboard.IDENTITY_CODE,
                                )],
                                cwd=folder,
                                capture_output=True,
                                text=True,
                                timeout=10,
                                check=True,
                            )
                            self.assertNotIn("WLAN constructed", proc.stdout)
                            identity = wifiboard.parse_identity(proc.stdout)
                            self.assertEqual(identity["machine"], machine)
                            self.assertEqual(identity["hostname"], "test-board")
                            self.assertNotIn("ip", identity)
                            self.assertEqual(identity["webrepl"], running)

    def test_other_boards_report_an_active_connected_station(self):
        wlan = mock.Mock()
        wlan.ifconfig.return_value = ("192.0.2.7",)
        for machine, driver in (
            ("ESP32 module with ESP32", "WLAN"),
            ("ESP32S3 module with ESP32-S3", "WLAN"),
            ("ESP module with ESP8266", "WLAN"),
            ("Raspberry Pi Pico W with RP2040", "CYW43"),
            ("Arduino GIGA R1 with STM32H747", "CYW43"),
        ):
            get_wlan = mock.Mock(__name__=driver, return_value=wlan)
            network = mock.Mock(WLAN=get_wlan, STA_IF=0, hostname=lambda: "board")
            modules = {"network": network, "webrepl": mock.Mock(listen_s=object())}
            for active, connected, expected in (
                (False, False, None),
                (True, False, None),
                (True, True, "192.0.2.7"),
            ):
                with self.subTest(machine=machine, active=active, connected=connected):
                    wlan.reset_mock()
                    get_wlan.reset_mock()
                    wlan.active.return_value = active
                    wlan.isconnected.return_value = connected
                    stdout = io.StringIO()
                    with (
                        mock.patch.dict(sys.modules, modules),
                        mock.patch.object(sys.implementation, "_machine", machine, create=True),
                        contextlib.redirect_stdout(stdout),
                    ):
                        exec(wifiboard.IDENTITY_CODE, {})
                    identity = wifiboard.parse_identity(stdout.getvalue())
                    self.assertEqual(identity.get("ip"), expected)
                    self.assertTrue(identity["webrepl"])
                    get_wlan.assert_called_once_with(network.STA_IF)
                    wlan.active.assert_called_once_with()
                    if expected:
                        wlan.ifconfig.assert_called_once_with()
                    else:
                        wlan.ifconfig.assert_not_called()


class ParseTests(unittest.TestCase):
    def test_identity_takes_the_last_dict_line_and_drops_a_zero_address(self):
        out = b"noise\r\n{'uid': 'e8f60ae0f070', 'ip': '0.0.0.0', 'hostname': 'mpy'}\r\n"
        self.assertEqual(wifiboard.parse_identity(out), {"uid": "e8f60ae0f070", "hostname": "mpy"})
        self.assertIsNone(wifiboard.parse_identity(b"Traceback ...\r\n"))

    def test_power_save_tuple(self):
        self.assertEqual(wifiboard.parse_pm(b"(1, 0, False)\r\n"), (1, 0, False))
        self.assertIsNone(wifiboard.parse_pm(b"oops"))

    def test_start_now_keeps_only_the_address(self):
        out = b"Connecting to: HomeNet\r\nwifi: ntp ok\r\nMCUCTL-IP 192.168.1.147\r\n"
        self.assertEqual(wifiboard.parse_start_now(out), "192.168.1.147")
        self.assertIsNone(wifiboard.parse_start_now(b"MCUCTL-IP -\r\n"))


class MdnsTests(unittest.TestCase):
    #: The P4's real answer to build_query("mpy-esp32p4.local", 0x1235).
    REPLY = bytes.fromhex(
        "1235840000010001000000000b6d70792d65737033327034056c6f63616c0000010001"
        "c00c00010001000000780004c0a80193"
    )

    def test_normalize(self):
        self.assertEqual(mdns.normalize("Board"), "board.local")
        self.assertEqual(mdns.normalize("board.local."), "board.local")

    def test_query_packet(self):
        q = mdns.build_query("mpy-esp32p4.local", 0x1235)
        self.assertEqual(q[:12].hex(), "123500000001000000000000")
        self.assertTrue(self.REPLY[12:12 + len(q) - 12] == q[12:])

    def test_parses_a_real_board_reply_with_a_compressed_name(self):
        self.assertEqual(mdns.parse_a_records(self.REPLY, "mpy-esp32p4.local"), ["192.168.1.147"])
        self.assertEqual(mdns.parse_a_records(self.REPLY, "other.local"), [])

    def test_a_query_is_not_an_answer(self):
        self.assertEqual(mdns.parse_a_records(mdns.build_query("x.local", 1), "x.local"), [])

    def test_resolve_prefers_the_system_resolver(self):
        with mock.patch.object(
            mdns.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.9", 0))]
        ), mock.patch.object(mdns, "query") as q:
            self.assertEqual(mdns.resolve("b")["via"], "system")
        q.assert_not_called()

    def test_resolve_falls_back_to_our_own_query(self):
        with mock.patch.object(
            mdns.socket, "getaddrinfo", side_effect=OSError("unknown")
        ), mock.patch.object(mdns, "query", return_value="10.0.0.7"):
            self.assertEqual(mdns.resolve("b"), {"name": "b.local", "ip": "10.0.0.7", "via": "mdns"})


class StoreCase(unittest.TestCase):
    """A private ~/.mcuctl for each test."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        home = Path(self.td.name)
        self.patches = [
            mock.patch.object(config, "CONFIG_DIR", home),
            mock.patch.object(config, "CONFIG_PATH", home / "config.json"),
            mock.patch.dict(os.environ, {"MCUCTL_WEBREPL_PASSWORD": ""}),
        ]
        for p in self.patches:
            p.start()
        self.home = home
        boards._RESOLVED.clear()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.td.cleanup()


IDENTITY = {"uid": "e8f60ae0f070", "hostname": "mpy-esp32p4", "ip": "192.168.1.147"}


class BoardsTests(StoreCase):
    def test_a_serial_connect_with_wifi_up_is_remembered(self):
        boards.record_connect("COM4", {"board": IDENTITY})
        rows = boards.listing()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "mpy-esp32p4")
        self.assertEqual(rows[0]["device"], "ws://192.168.1.147")
        self.assertFalse(rows[0]["hasPassword"])
        stored = json.loads((self.home / "config.json").read_text())
        self.assertIn("e8f60ae0f070", stored["wifiBoards"])

    def test_wifi_down_is_not_remembered(self):
        boards.record_connect("COM4", {"board": {"uid": "abc", "hostname": "x"}})
        self.assertEqual(boards.listing(), [])

    def test_lookup_by_ip_or_hostname(self):
        boards.remember(IDENTITY)
        self.assertEqual(boards.uid_for_device("ws://192.168.1.147"), "e8f60ae0f070")
        self.assertEqual(boards.uid_for_device("ws://mpy-esp32p4.local:8266"), "e8f60ae0f070")
        self.assertIsNone(boards.uid_for_device("ws://10.9.9.9"))

    def test_a_second_address_keeps_the_ip_and_the_password(self):
        boards.remember(IDENTITY)
        boards.set_password("e8f60ae0f070", "p4wifi")
        # Reached at a name its first connect never saw, the board reports no ip.
        boards.record_connect("ws://desk-p4.lan", {"board": {"uid": "e8f60ae0f070"}})
        row = boards.listing()[0]
        self.assertEqual(row["ip"], "192.168.1.147")
        self.assertEqual(boards.load()["e8f60ae0f070"]["addresses"], ["192.168.1.147", "desk-p4.lan"])
        self.assertEqual(boards.uid_for_device("ws://desk-p4.lan"), "e8f60ae0f070")
        self.assertEqual(boards.get_password("ws://desk-p4.lan"), "p4wifi")
        self.assertEqual(boards.get_password("ws://192.168.1.147"), "p4wifi")

    def test_a_new_name_that_resolves_to_a_known_board_finds_its_password(self):
        boards.remember(IDENTITY)
        boards.set_password("e8f60ae0f070", "p4wifi")
        with mock.patch.object(boards, "_resolve", return_value="192.168.1.147"):
            self.assertEqual(boards.get_password("ws://never-seen.lan"), "p4wifi")

    def test_an_address_a_board_moved_off_goes_to_the_next_board_there(self):
        a = {"uid": "aaaa01", "ip": "192.168.1.128"}
        boards.remember(a)
        boards.set_password("aaaa01", "pw-a")
        boards.remember({"uid": "aaaa01", "ip": "192.168.1.150"})  # A moves by DHCP
        boards.remember({"uid": "bbbb02", "ip": "192.168.1.128"})
        boards.set_password("bbbb02", "pw-b")
        self.assertNotIn("192.168.1.128", boards.load()["aaaa01"]["addresses"])
        self.assertEqual(boards.uid_for_device("ws://192.168.1.128"), "bbbb02")
        self.assertEqual(boards.get_password("ws://192.168.1.128"), "pw-b")
        self.assertEqual(boards.get_password("ws://192.168.1.150"), "pw-a")

    def test_a_config_already_holding_a_duplicate_prefers_the_current_ip(self):
        config.update({"wifiBoards": {
            "aaaa01": {"ip": "192.168.1.150", "addresses": ["192.168.1.128", "192.168.1.150"], "seen": "2026-11-17T20:00:00"},
            "bbbb02": {"ip": "192.168.1.128", "seen": "2026-11-17T21:00:00"},
        }})
        self.assertEqual(boards.uid_for_device("ws://192.168.1.128"), "bbbb02")

    def test_an_unknown_local_name_is_looked_up_once_per_connect(self):
        boards.remember(IDENTITY)
        with mock.patch.object(boards, "_lookup", return_value=None) as look:
            for _ in range(4):
                boards.uid_for_device("ws://nobody.local")
                boards.get_password("ws://nobody.local")
        self.assertEqual(look.call_count, 1)

    def test_an_older_entry_without_addresses_still_reads(self):
        config.update({"wifiBoards": {"e8f60ae0f070": {"name": "p4", "ip": "192.168.1.147", "port": 8266}}})
        self.assertEqual(boards.uid_for_device("ws://192.168.1.147"), "e8f60ae0f070")
        boards.remember({"uid": "e8f60ae0f070"}, address="ws://p4.lan")
        self.assertEqual(boards.load()["e8f60ae0f070"]["addresses"], ["192.168.1.147", "p4.lan"])

    def test_passwords_are_per_board_in_a_0600_file(self):
        boards.remember(IDENTITY)
        boards.set_password("ws://192.168.1.147", "p4wifi")
        boards.remember({"uid": "0badc0de", "ip": "192.168.1.150"})
        boards.set_password("0badc0de", "other1")
        self.assertEqual(boards.get_password("ws://192.168.1.147"), "p4wifi")
        self.assertEqual(boards.get_password("ws://192.168.1.150"), "other1")
        path = self.home / boards.PASSWORDS_NAME
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertNotIn("p4wifi", (self.home / "config.json").read_text())

    def test_a_typed_address_password_moves_to_the_uid_after_connect(self):
        boards.set_password("ws://10.0.0.5", "typed1")
        self.assertIn("host:10.0.0.5:8266", boards.passwords())
        boards.record_connect(
            "ws://10.0.0.5", {"board": {"uid": "cafe01", "hostname": "b"}}, "typed1"
        )
        self.assertEqual(boards.passwords(), {"cafe01": "typed1"})
        self.assertEqual(boards.get_password("ws://10.0.0.5"), "typed1")

    def test_falls_back_to_the_phase_one_single_password(self):
        with mock.patch.dict(os.environ, {"MCUCTL_WEBREPL_PASSWORD": "global1"}):
            self.assertEqual(boards.get_password("ws://10.1.1.1"), "global1")

    def test_cli_connect_params_carry_the_boards_password_and_known(self):
        from mcuctl import cli

        boards.remember(IDENTITY)
        boards.set_password("e8f60ae0f070", "p4wifi")
        params = cli.connect_params("ws://192.168.1.147", 115200)
        self.assertEqual(params["password"], "p4wifi")
        self.assertTrue(params["known"])
        self.assertEqual(cli.connect_params("COM4", 115200), {"device": "COM4", "baud": 115200})


class FakeBoard:
    """Just enough of an mpremote transport for the Wi-Fi paths."""

    def __init__(self, *, pm=1, ble=False, boot=ORIGINAL_BOOT, prereqs=None):
        self.in_raw_repl = True
        self.pm = pm
        self.ble = ble
        self.files: dict[str, bytes] = {} if boot is None else {"/boot.py": boot.encode()}
        self.prereqs = prereqs or {"webrepl": True, "settings": True, "wifi": True, "secrets": None}
        self.cp_secrets_path = None
        self.cp_writable = True
        self.cp_readonly = False
        self.pm_log: list[int] = []
        self.fail_on: str | None = None
        # Where filesystems are mounted, and the folder the board started in.
        # An STM32 board has its drive at /flash and nothing writable at /.
        self.mounts = ["/"]
        self.cwd = "/"

    def mounted(self, path):
        return any(m == "/" or path == m or path.startswith(m + "/") for m in self.mounts)

    def _fake_os(self):
        """The calls BOOT_DIR_CODE makes, answered from this fake's files."""
        import types

        board = self

        def stat(p):
            p = p.rstrip("/") or "/"
            if p in board.files:
                return (0x8000,)
            if p == "/" or p in board.mounts or any(f.startswith(p + "/") for f in board.files):
                return (0x4000,)
            raise OSError(2)

        def statvfs(p):
            return (4096, 4096, 100 if board.mounted(p) else 0) + (0,) * 7

        return types.SimpleNamespace(getcwd=lambda: board.cwd, stat=stat, statvfs=statvfs)

    def exec(self, code):
        if self.fail_on and self.fail_on in code:
            raise OSError("connection reset")
        if code == wifiboard.BOOT_DIR_CODE:
            out = io.StringIO()
            with mock.patch.dict(sys.modules, {"os": self._fake_os()}), contextlib.redirect_stdout(out):
                exec(code, {})
            return out.getvalue().encode()
        if code == wifiboard.PM_READ_CODE:
            return repr((self.pm, 0, self.ble)).encode()
        if "config(pm=" in code:
            self.pm = int(code.split("pm=")[1].split(")")[0])
            self.pm_log.append(self.pm)
            return b""
        if code.startswith("_r={'webrepl':False"):
            return repr(self.prereqs).encode()
        if code == wifiboard.CP_READONLY_CODE:
            return repr(self.cp_readonly).encode()
        if code == wifiboard.CP_PREREQ_CODE:
            return repr({"secrets": self.cp_secrets_path}).encode()
        if code.startswith("def _mcuctl_cp("):
            return self._run_cp_enable(code)
        if "os.rename(" in code:  # a write lands as path.part, then this
            src, dest = eval(code.split("os.rename", 1)[1])
            self.files[dest] = self.files.pop(src)
        return b""

    def _run_cp_enable(self, code):
        """Run the code the CircuitPython board would, over this fake's files."""
        import types

        board = self

        class File:
            def __init__(self, name, mode):
                if "w" in mode and not board.cp_writable:
                    raise OSError(30)
                if "w" not in mode and name not in board.files:
                    raise OSError(2)
                self.name, self.mode, self.buf = name, mode, ""

            def read(self):
                return board.files[self.name].decode()

            def write(self, text):
                self.buf += text

            def close(self):
                if "w" in self.mode:
                    board.files[self.name] = self.buf.encode()

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            exec(code, {"open": lambda n, m="r": File(n, m)})
        return out.getvalue().encode()

    def fs_exists(self, path):
        return path in self.files

    def fs_readfile(self, path):
        return self.files[path]

    def fs_writefile(self, path, data, progress_callback=None):
        if not self.mounted(path):
            # What a write to the VFS root of an STM32 board raised: no message.
            raise Exception()
        self.files[path] = bytes(data)

    def fs_rmfile(self, path):
        del self.files[path]


def network_session(board: FakeBoard) -> sidecar.Session:
    s = sidecar.Session()
    s.transport = board
    s.device = "ws://10.0.0.5"
    s.interpreter = "micropython"
    return s


class PowerSaveTests(unittest.TestCase):
    def test_off_during_the_transfer_then_exactly_the_value_read(self):
        board = FakeBoard(pm=2)
        s = network_session(board)
        seen = []
        res = s.with_raw(s._transfer(lambda t: (seen.append(t.pm), {"ok": True})[1]))
        self.assertEqual(seen, [0])
        self.assertEqual(board.pm, 2)
        self.assertEqual(res["power_save"], {"changed": True, "was": 2, "during": 0, "restored": 2})

    def test_restored_when_the_transfer_fails(self):
        board = FakeBoard(pm=1)
        s = network_session(board)

        def boom(t):
            raise RuntimeError("ENOSPC")

        with self.assertRaisesRegex(RuntimeError, "ENOSPC"):
            s.with_raw(s._transfer(boom))
        self.assertEqual(board.pm, 1)

    def test_a_dropped_connection_says_it_stays_off_until_reset(self):
        board = FakeBoard(pm=1)
        s = network_session(board)

        def drop(t):
            board.fail_on = "config(pm=1)"
            raise RuntimeError("upload failed")

        with self.assertRaisesRegex(RuntimeError, "stays off until the board resets"):
            s.with_raw(s._transfer(drop))
        # The next transfer (after a reconnect) puts back 1, not the 0 it reads.
        board.fail_on = None
        res = s.with_raw(s._transfer(lambda t: {"ok": True}))
        self.assertEqual(board.pm, 1)
        self.assertEqual(res["power_save"]["restored"], 1)

    def test_left_alone_while_bluetooth_is_active(self):
        board = FakeBoard(pm=1, ble=True)
        s = network_session(board)
        res = s.with_raw(s._transfer(lambda t: {"ok": True}))
        self.assertEqual(board.pm_log, [])
        self.assertEqual(res["power_save"]["reason"], "Bluetooth is active")

    def test_serial_never_touches_it(self):
        board = FakeBoard(pm=1)
        s = network_session(board)
        s.device = "COM4"
        res = s.with_raw(s._transfer(lambda t: {"ok": True}))
        self.assertEqual(board.pm_log, [])
        self.assertNotIn("power_save", res)

    def test_a_batch_changes_it_once(self):
        board = FakeBoard(pm=1)
        s = network_session(board)
        s.transfer_begin()
        for _ in range(3):
            s.with_raw(s._transfer(lambda t: {"ok": True}))
        self.assertEqual(board.pm, 0)
        res = s.transfer_end()
        self.assertEqual(board.pm_log, [0, 1])
        self.assertEqual(res["power_save"]["restored"], 1)


class WifiAccessTests(unittest.TestCase):
    def serial_session(self, board, interpreter="micropython"):
        s = network_session(board)
        s.device = "COM4"
        s.interpreter = interpreter
        return s

    def test_plan_then_apply_then_disable_restores_boot_py(self):
        board = FakeBoard()
        s = self.serial_session(board)
        plan = s.wifi_access_plan("enable", "p4wifi")
        self.assertEqual(plan["problems"], [])
        self.assertNotIn("p4wifi", json.dumps(plan))
        self.assertEqual(plan["paths"], ["/webrepl_cfg.py", "/boot.py"])
        self.assertIn('+PASS = "(new)"', plan["diff"])
        self.assertIn('+BASE = "https://workbench.pydevices.com/"', plan["diff"])
        s.wifi_access_apply("enable", "p4wifi", plan["sha256"])
        self.assertNotIn(b"p4wifi", board.files["/boot.py"])
        self.assertTrue(board.files["/boot.py"].endswith(ORIGINAL_BOOT.encode()))
        self.assertIn(b'PASS = "p4wifi"', board.files["/webrepl_cfg.py"])
        self.assertIn(b'\nBASE = "https://workbench.pydevices.com/"\n', board.files["/webrepl_cfg.py"])
        plan = s.wifi_access_plan("disable")
        self.assertNotIn("p4wifi", plan["diff"])
        s.wifi_access_apply("disable", None, plan["sha256"])
        self.assertEqual(board.files, {"/boot.py": ORIGINAL_BOOT.encode()})

    def test_enable_now_remembers_the_address_returned_by_the_join(self):
        board = FakeBoard()
        session = self.serial_session(board)
        plan = session.wifi_access_plan("enable", "p4wifi")
        identity = {"uid": "board1", "hostname": "mpy", "webrepl": True}
        execute = board.exec
        with (
            mock.patch.object(board, "exec_raw", create=True, return_value=(b"MCUCTL-IP 192.0.2.7\n", b"")),
            mock.patch.object(
                board, "exec", side_effect=lambda code: repr(identity) if code == wifiboard.IDENTITY_CODE else execute(code)
            ),
        ):
            result = session.wifi_access_apply("enable", "p4wifi", plan["sha256"], now=True)
        self.assertEqual(result["ip"], "192.0.2.7")
        self.assertEqual(result["board"], {**identity, "ip": "192.0.2.7"})
        self.assertEqual(session.board_identity, result["board"])

    def test_existing_webrepl_cfg_is_kept_byte_for_byte(self):
        board = FakeBoard()
        theirs = b'PASS = "theirs1"\r\nBASE = "http://example.test/wr/"'
        board.files["/webrepl_cfg.py"] = theirs
        s = self.serial_session(board)
        plan = s.wifi_access_plan("enable")
        self.assertFalse(plan.get("needs_password"))
        self.assertTrue(plan.get("keeps_webrepl_cfg"))
        self.assertEqual(plan["paths"], ["/boot.py"])
        self.assertNotIn("theirs1", json.dumps(plan))
        s.wifi_access_apply("enable", None, plan["sha256"])
        self.assertIn(b"mcuctl wifi-access", board.files["/boot.py"])
        self.assertEqual(board.files["/webrepl_cfg.py"], theirs)
        self.assertNotIn("/webrepl_cfg.py.mcuctl-orig", board.files)
        plan = s.wifi_access_plan("disable")
        s.wifi_access_apply("disable", None, plan["sha256"])
        self.assertEqual(board.files, {"/boot.py": ORIGINAL_BOOT.encode(), "/webrepl_cfg.py": theirs})

    def test_cli_replaces_existing_webrepl_config_and_saves_the_password(self):
        boot = wifiboard.render_block() + ORIGINAL_BOOT
        for enabled, has_backup in ((False, False), (True, False), (True, True)):
            with self.subTest(enabled=enabled, has_backup=has_backup):
                board = FakeBoard(boot=boot if enabled else ORIGINAL_BOOT)
                board.files["/webrepl_cfg.py"] = b'PASS = "theirs1"\n'
                if has_backup:
                    board.files["/webrepl_cfg.py.mcuctl-orig"] = b'PASS = "older"\n'
                session = self.serial_session(board)
                client = mock.Mock()
                client.call.side_effect = lambda method, params, session=session: getattr(session, method)(**params)
                ns = cli.build_parser().parse_args(["wifi", "enable", "-d", "COM4", "--yes", "--password", "p4wifi"])
                output = io.StringIO()
                with (
                    mock.patch.object(cli, "get_client", return_value=(client, "rpc")),
                    mock.patch.object(cli, "connect_device", return_value={"board": {"uid": "board1"}}),
                    mock.patch.object(boards, "set_password") as save,
                    mock.patch.object(boards, "record_connect"),
                    contextlib.redirect_stdout(output),
                ):
                    cli.cmd_wifi_access(ns)
                save.assert_called_once_with("board1", "p4wifi")
                self.assertIn("Replacing your WebREPL config; the old one is not kept.", output.getvalue().splitlines())
                self.assertIn('-PASS = "*****"', output.getvalue())
                self.assertIn('+PASS = "(new)"', output.getvalue())
                for secret in ("theirs1", "older", "p4wifi"):
                    self.assertNotIn(secret, output.getvalue())
                self.assertEqual(board.files, {
                    "/boot.py": boot.encode(),
                    "/webrepl_cfg.py": wifiboard.webrepl_cfg_text("p4wifi").encode(),
                })
                plan = session.wifi_access_plan("disable")
                session.wifi_access_apply("disable", None, plan["sha256"])
                self.assertEqual(board.files, {"/boot.py": ORIGINAL_BOOT.encode()})

    def test_same_password_plans_no_replacement(self):
        board = FakeBoard()
        board.files["/webrepl_cfg.py"] = wifiboard.webrepl_cfg_text("p4wifi").encode()
        plan = self.serial_session(board).wifi_access_plan("enable", "p4wifi")
        self.assertEqual(plan["paths"], ["/boot.py"])
        self.assertNotIn("Replacing your WebREPL config", plan["diff"])

    def test_fresh_board_plans_the_config_without_replacing(self):
        board = FakeBoard()
        plan = self.serial_session(board).wifi_access_plan("enable", "p4wifi")
        self.assertIn("/webrepl_cfg.py", plan["paths"])
        self.assertNotIn("Replacing your WebREPL config", plan["diff"])

    def test_same_password_with_legacy_backup_still_says_replacing(self):
        board = FakeBoard()
        board.files["/webrepl_cfg.py"] = wifiboard.webrepl_cfg_text("p4wifi").encode()
        board.files["/webrepl_cfg.py.mcuctl-orig"] = b'PASS = "older"\n'
        plan = self.serial_session(board).wifi_access_plan("enable", "p4wifi")
        self.assertIn("Replacing your WebREPL config; the old one is not kept.", plan["diff"])

    def test_cli_explains_how_to_save_the_existing_password(self):
        board = FakeBoard()
        board.files["/webrepl_cfg.py"] = b'PASS = "theirs1"\n'
        session = self.serial_session(board)
        client = mock.Mock()
        client.call.side_effect = lambda method, params: getattr(session, method)(**params)
        ns = cli.build_parser().parse_args(["wifi", "enable", "-d", "COM4", "--yes"])
        output = io.StringIO()
        with (
            mock.patch.object(cli, "get_client", return_value=(client, "rpc")),
            mock.patch.object(cli, "connect_device", return_value={"board": {"uid": "board1"}}),
            mock.patch.object(boards, "set_password") as save,
            contextlib.redirect_stdout(output),
        ):
            cli.cmd_wifi_access(ns)
        save.assert_not_called()
        self.assertIn("Using your existing WebREPL config.", output.getvalue())
        self.assertIn("mcuctl wifi password BOARD", output.getvalue())
        self.assertNotIn("theirs1", output.getvalue())

    def test_legacy_webrepl_backup_is_restored_on_enable_or_disable(self):
        for action in ("enable", "disable"):
            with self.subTest(action=action):
                board = FakeBoard(boot=wifiboard.render_block() + ORIGINAL_BOOT)
                theirs = b'PASS = "theirs1"\r\n'
                board.files["/webrepl_cfg.py"] = wifiboard.webrepl_cfg_text("p4wifi").encode()
                board.files["/webrepl_cfg.py.mcuctl-orig"] = theirs
                s = self.serial_session(board)
                plan = s.wifi_access_plan(action)
                self.assertEqual(plan["problems"], [])
                self.assertNotIn("theirs1", json.dumps(plan))
                with mock.patch.object(board, "exec_raw", create=True, return_value=(b"", b"")) as run:
                    s.wifi_access_apply(action, None, plan["sha256"], now=action == "enable")
                if action == "enable":
                    self.assertIn("sys.modules.pop('webrepl_cfg', None)", run.call_args.args[0])
                self.assertEqual(board.files["/webrepl_cfg.py"], theirs)
                self.assertNotIn("/webrepl_cfg.py.mcuctl-orig", board.files)
                self.assertNotIn("/webrepl_cfg.py.part", board.files)
                self.assertEqual(b"mcuctl wifi-access" in board.files["/boot.py"], action == "enable")

    def test_legacy_backup_is_removed_when_active_config_was_replaced_by_user(self):
        board = FakeBoard(boot=wifiboard.render_block() + ORIGINAL_BOOT)
        theirs = b'PASS = "current"\n'
        board.files["/webrepl_cfg.py"] = theirs
        board.files["/webrepl_cfg.py.mcuctl-orig"] = b'PASS = "older"\n'
        s = self.serial_session(board)
        plan = s.wifi_access_plan("disable")
        s.wifi_access_apply("disable", None, plan["sha256"])
        self.assertEqual(board.files, {"/boot.py": ORIGINAL_BOOT.encode(), "/webrepl_cfg.py": theirs})

    def test_legacy_backup_alone_supplies_config_on_enable(self):
        board = FakeBoard()
        theirs = b'PASS = "theirs1"\n'
        board.files["/webrepl_cfg.py.mcuctl-orig"] = theirs
        s = self.serial_session(board)
        plan = s.wifi_access_plan("enable")
        self.assertFalse(plan.get("needs_password"))
        s.wifi_access_apply("enable", None, plan["sha256"])
        self.assertEqual(board.files["/webrepl_cfg.py"], theirs)
        self.assertNotIn("/webrepl_cfg.py.mcuctl-orig", board.files)

    def test_no_webrepl_cfg_and_no_password_asks_for_one(self):
        s = self.serial_session(FakeBoard())
        plan = s.wifi_access_plan("enable", None)
        self.assertTrue(plan["needs_password"])

    def test_a_cfg_that_mcuctl_did_not_write_survives_disable_of_an_old_block(self):
        board = FakeBoard(boot=wifiboard.render_block() + ORIGINAL_BOOT)
        board.files["/webrepl_cfg.py"] = b'PASS = "theirs1"\n'
        s = self.serial_session(board)
        plan = s.wifi_access_plan("disable")
        self.assertEqual(plan["paths"], ["/boot.py"])
        s.wifi_access_apply("disable", None, plan["sha256"])
        self.assertEqual(board.files["/webrepl_cfg.py"], b'PASS = "theirs1"\n')

    def test_nothing_is_written_if_a_file_changed_since_the_plan(self):
        board = FakeBoard()
        s = self.serial_session(board)
        plan = s.wifi_access_plan("enable", "p4wifi")
        board.files["/boot.py"] += b"x = 1\n"
        with self.assertRaisesRegex(RuntimeError, "changed since you reviewed"):
            s.wifi_access_apply("enable", "p4wifi", plan["sha256"])
        self.assertNotIn(b"mcuctl", board.files["/boot.py"])
        self.assertNotIn("/webrepl_cfg.py", board.files)

    def test_missing_wifi_settings_say_which_two_lines_to_add(self):
        board = FakeBoard(prereqs={"webrepl": True, "settings": False, "wifi": False, "secrets": None})
        plan = self.serial_session(board).wifi_access_plan("enable", "p4wifi")
        self.assertEqual(len(plan["problems"]), 1)
        self.assertIn('CIRCUITPY_WIFI_SSID = "your network name"', plan["problems"][0])
        self.assertIn("CIRCUITPY_WIFI_PASSWORD", plan["problems"][0])
        self.assertNotIn("pydevices", plan["problems"][0].lower())
        self.assertEqual(plan["diff"], "")
        board = FakeBoard(prereqs={"webrepl": False, "settings": True, "wifi": False, "secrets": None})
        plan = self.serial_session(board).wifi_access_plan("enable", "p4wifi")
        self.assertEqual(len(plan["problems"]), 2)

    def test_an_old_secrets_py_gets_the_commands_that_carry_it_across(self):
        board = FakeBoard(prereqs={"webrepl": True, "settings": False, "wifi": False, "secrets": "/secrets.py"})
        plan = self.serial_session(board).wifi_access_plan("enable", "p4wifi")
        message = plan["problems"][0]
        for command in (
            "mcuctl get /secrets.py secrets.py",
            "mcuctl convert-secrets secrets.py",
            "mcuctl put settings.toml /settings.toml",
        ):
            self.assertIn(command, message)
        self.assertNotIn("mcuctl get /settings.toml", message)
        board = FakeBoard(prereqs={"webrepl": True, "settings": True, "wifi": False, "secrets": "/lib/secrets.py"})
        plan = self.serial_session(board).wifi_access_plan("enable", "p4wifi")
        self.assertIn("mcuctl get /settings.toml settings.toml;", plan["problems"][0])

    def test_an_existing_block_preserves_prerequisite_errors(self):
        boot = wifiboard.render_block() + ORIGINAL_BOOT
        board = FakeBoard(boot=boot, prereqs={"webrepl": True, "settings": False, "wifi": False, "secrets": "/secrets.py"})
        board.files["/webrepl_cfg.py"] = b'PASS = "kept"\n'
        plan = self.serial_session(board).wifi_access_plan("enable", None)
        self.assertEqual(len(plan["problems"]), 1, plan)
        self.assertNotIn("change the password", " ".join(plan["problems"]))

    def test_a_compiled_secrets_file_is_not_offered_for_conversion(self):
        for settings in (False, True):
            board = FakeBoard(
                prereqs={"webrepl": True, "settings": settings, "wifi": False, "secrets": "/lib/secrets.mpy"}
            )
            message = self.serial_session(board).wifi_access_plan("enable", "p4wifi")["problems"][0]
            self.assertNotIn("mcuctl get /lib/secrets.mpy", message)
            self.assertIn("original secrets.py", message)
            self.assertIn("CIRCUITPY_WIFI_SSID", message)
        board = FakeBoard(boot=None)
        board.cp_secrets_path = "/secrets.mpy"
        plan = self.serial_session(board, "circuitpython").wifi_access_plan("enable", "web1")
        self.assertNotIn("mcuctl get /secrets.mpy", plan["problems"][0])
        self.assertIn("original secrets.py", plan["problems"][0])

    def test_a_py_beats_an_mpy_wherever_they_sit_on_the_path(self):
        for code in (wifiboard.prereq_code(), wifiboard.CP_PREREQ_CODE):
            with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
                Path(first, "secrets.mpy").write_bytes(b"")
                Path(second, "secrets.py").write_bytes(b"")
                out = io.StringIO()
                with (
                    mock.patch.object(sys, "path", [first, second]),
                    contextlib.redirect_stdout(out),
                ):
                    exec(code, {})
                self.assertIn(str(Path(second, "secrets.py")), out.getvalue())

    def test_the_check_wants_a_double_quoted_value_as_the_boot_block_does(self):
        def ready(text):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp, "settings.toml")
                path.write_text(text)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    exec(wifiboard.prereq_code(str(path)), {})
                return eval(out.getvalue())["wifi"]

        self.assertTrue(ready('CIRCUITPY_WIFI_SSID = "n"\nCIRCUITPY_WIFI_PASSWORD = "p"\n'))
        self.assertFalse(ready("CIRCUITPY_WIFI_SSID = 'n'\nCIRCUITPY_WIFI_PASSWORD = \"p\"\n"))
        self.assertFalse(ready('CIRCUITPY_WIFI_SSID = "n"\nCIRCUITPY_WIFI_PASSWORD = 7\n'))
        self.assertFalse(ready('CIRCUITPY_WIFI_SSID = "n"\n'))

    def test_the_board_check_never_imports_the_secrets_file(self):
        for code in (wifiboard.prereq_code(), wifiboard.CP_PREREQ_CODE):
            self.assertNotIn("import secrets", code)
            self.assertNotIn("__import__", code)
            compile(code, "check", "exec")

    # An older mcuctl's block, which read secrets.py

    OLD_BLOCK = (
        "# >>> mcuctl wifi-access >>> written by mcuctl; \"Disable Wi-Fi access\" removes this block\n"
        "def _mcuctl_wifi():\n"
        "    from secrets import WIFI_SSID, WIFI_PASSWORD\n"
        "    print(WIFI_SSID)\n"
        "_mcuctl_wifi()\n"
        "# <<< mcuctl wifi-access <<<\n"
    )

    def test_an_older_block_is_swapped_for_the_current_one_in_place(self):
        board = FakeBoard(boot=self.OLD_BLOCK + ORIGINAL_BOOT)
        s = self.serial_session(board)
        plan = s.wifi_access_plan("enable", "p4wifi")
        self.assertEqual(plan["problems"], [])
        self.assertIn("-    from secrets import", plan["diff"])
        s.wifi_access_apply("enable", "p4wifi", plan["sha256"])
        boot = board.files["/boot.py"].decode()
        self.assertNotIn("secrets", boot)
        self.assertTrue(boot.endswith(ORIGINAL_BOOT))
        self.assertTrue(wifiboard.block_is_current(boot))
        plan = s.wifi_access_plan("disable")
        s.wifi_access_apply("disable", None, plan["sha256"])
        self.assertEqual(board.files["/boot.py"].decode(), ORIGINAL_BOOT)

    def test_an_older_block_in_a_file_mcuctl_created_stays_marked_as_created(self):
        old = self.OLD_BLOCK.replace(' written by mcuctl; "Disable Wi-Fi access" removes this block', " (mcuctl created this file)")
        board = FakeBoard(boot=old)
        s = self.serial_session(board)
        plan = s.wifi_access_plan("enable", "p4wifi")
        s.wifi_access_apply("enable", "p4wifi", plan["sha256"])
        plan = s.wifi_access_plan("disable")
        self.assertTrue(plan["delete"])

    def test_the_current_block_is_not_written_a_second_time(self):
        board = FakeBoard(boot=wifiboard.render_block() + ORIGINAL_BOOT)
        board.files["/webrepl_cfg.py"] = wifiboard.webrepl_cfg_text("p4wifi").encode()
        plan = self.serial_session(board).wifi_access_plan("enable")
        self.assertIn("already has mcuctl's Wi-Fi block", plan["problems"][0])

    # A board whose drive is /flash (STM32: the Arduino Giga R1)

    def flash_board(self, boot=ORIGINAL_BOOT):
        board = FakeBoard(boot=None)
        board.mounts = ["/flash"]
        board.cwd = "/flash"
        if boot is not None:
            board.files["/flash/boot.py"] = boot.encode()
        return board

    def test_a_flash_board_gets_its_files_in_flash(self):
        board = self.flash_board()
        s = self.serial_session(board)
        plan = s.wifi_access_plan("enable", "p4wifi")
        self.assertEqual(plan["problems"], [])
        self.assertEqual(plan["path"], "/flash/boot.py")
        self.assertEqual(plan["paths"], ["/flash/webrepl_cfg.py", "/flash/boot.py"])
        done = s.wifi_access_apply("enable", "p4wifi", plan["sha256"])
        self.assertEqual(done["path"], "/flash/boot.py")
        self.assertTrue(board.files["/flash/boot.py"].endswith(ORIGINAL_BOOT.encode()))
        self.assertIn(b'PASS = "p4wifi"', board.files["/flash/webrepl_cfg.py"])
        self.assertEqual(sorted(board.files), ["/flash/boot.py", "/flash/webrepl_cfg.py"])
        plan = s.wifi_access_plan("disable")
        s.wifi_access_apply("disable", None, plan["sha256"])
        self.assertEqual(board.files, {"/flash/boot.py": ORIGINAL_BOOT.encode()})

    def test_a_flash_board_with_the_block_already_gets_no_second_one(self):
        board = self.flash_board(boot=wifiboard.render_block(created=True, settings_path="/flash/settings.toml"))
        board.files["/flash/webrepl_cfg.py"] = b'PASS = "theirs1"\nBASE = "https://workbench.pydevices.com/"\n'
        before = dict(board.files)
        s = self.serial_session(board)
        plan = s.wifi_access_plan("enable", None)
        self.assertFalse(plan.get("needs_password"))
        self.assertEqual(len(plan["problems"]), 1)
        self.assertIn("/flash/boot.py already has mcuctl's Wi-Fi block", plan["problems"][0])
        with self.assertRaisesRegex(RuntimeError, "already has mcuctl's Wi-Fi block"):
            s.wifi_access_apply("enable", None, plan["sha256"])
        self.assertEqual(board.files, before)

    def test_a_flash_board_started_from_an_app_folder_still_finds_flash(self):
        board = self.flash_board()
        board.files["/flash/apps/home/main.py"] = b""
        board.cwd = "/flash/apps/home"
        plan = self.serial_session(board).wifi_access_plan("enable", "p4wifi")
        self.assertEqual(plan["path"], "/flash/boot.py")

    def test_an_empty_flash_board_puts_a_new_boot_py_in_flash(self):
        board = self.flash_board(boot=None)
        s = self.serial_session(board)
        plan = s.wifi_access_plan("enable", "abcd")
        self.assertEqual(plan["paths"], ["/flash/webrepl_cfg.py", "/flash/boot.py"])
        s.wifi_access_apply("enable", "abcd", plan["sha256"])
        self.assertIn(b"mcuctl wifi-access", board.files["/flash/boot.py"])

    def test_a_failed_write_says_what_it_wrote_where(self):
        # A board that answers "/" but can't write there: the write raises an
        # exception with no message, as the Giga's VFS root did.
        board = FakeBoard()
        board.mounts = ["/flash"]
        s = self.serial_session(board)
        with mock.patch.object(wifiboard, "BOOT_DIR_CODE", "print('MCUCTL-BOOTDIR', repr('/'))"):
            plan = s.wifi_access_plan("enable", "p4wifi")
            with self.assertRaises(RuntimeError) as caught:
                s.wifi_access_apply("enable", "p4wifi", plan["sha256"])
        msg = str(caught.exception)
        self.assertIn("/webrepl_cfg.py", msg)
        self.assertIn("couldn't write", msg)
        self.assertNotRegex(msg, r":\s*$")

    def test_an_error_with_no_message_still_says_what_it_was(self):
        from mcuctl import cli

        self.assertEqual(sidecar._exception_text(Exception()), "Exception with no message")
        bare = OSError()
        bare.errno = 19  # an errno with no text, as a transport may raise it
        self.assertEqual(sidecar._exception_text(bare), "OSError 19 (ENODEV)")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._emit_error_envelope(RuntimeError(""))
        self.assertEqual(json.loads(out.getvalue())["error"], "RuntimeError with no message")

    def test_enable_needs_serial(self):
        s = network_session(FakeBoard())
        with self.assertRaisesRegex(RuntimeError, "serial"):
            s.wifi_access_plan("enable", "p4wifi")

    def test_a_boot_py_mcuctl_created_is_removed_again(self):
        board = FakeBoard(boot=None)
        s = self.serial_session(board)
        plan = s.wifi_access_plan("enable", "abcd")
        self.assertFalse(plan["exists"])
        s.wifi_access_apply("enable", "abcd", plan["sha256"])
        plan = s.wifi_access_plan("disable")
        self.assertTrue(plan["delete"])
        s.wifi_access_apply("disable", None, plan["sha256"])
        self.assertEqual(board.files, {})

    # CircuitPython

    WIFI_LINES = b'CIRCUITPY_WIFI_SSID = "home net"\nCIRCUITPY_WIFI_PASSWORD = "joinpass"\n'

    def test_circuitpython_enable_adds_only_the_web_password_to_settings_toml(self):
        board = FakeBoard(boot=None)
        board.files["/settings.toml"] = self.WIFI_LINES + b'KEEP = "me"\n'
        s = self.serial_session(board, "circuitpython")
        plan = s.wifi_access_plan("enable", "web1")
        self.assertEqual(plan["problems"], [])
        self.assertEqual(plan["paths"], ["/settings.toml"])
        shown = json.dumps(plan)
        for secret in ("home net", "joinpass", "web1"):
            self.assertNotIn(secret, shown)
        self.assertEqual(plan["diff"].count("+CIRCUITPY"), 1)
        done = s.wifi_access_apply("enable", "web1", plan["sha256"])
        self.assertTrue(done["reset_needed"])
        text = board.files["/settings.toml"].decode()
        self.assertEqual(text.count("CIRCUITPY_WIFI_SSID"), 1)
        self.assertIn('CIRCUITPY_WEB_API_PASSWORD = "web1"', text)
        plan = s.wifi_access_plan("disable")
        s.wifi_access_apply("disable", None, plan["sha256"])
        self.assertEqual(board.files, {"/settings.toml": self.WIFI_LINES + b'KEEP = "me"\n'})

    def test_circuitpython_without_wifi_settings_is_explained(self):
        board = FakeBoard(boot=None)
        plan = self.serial_session(board, "circuitpython").wifi_access_plan("enable", "web1")
        self.assertIn('CIRCUITPY_WIFI_SSID = "your network name"', plan["problems"][0])
        self.assertEqual(plan["diff"], "")

    def test_circuitpython_with_an_old_secrets_py_gets_the_commands(self):
        board = FakeBoard(boot=None)
        board.cp_secrets_path = "/secrets.py"
        board.files["/settings.toml"] = b'KEEP = "me"\n'
        plan = self.serial_session(board, "circuitpython").wifi_access_plan("enable", "web1")
        for command in (
            "mcuctl get /settings.toml settings.toml",
            "mcuctl get /secrets.py secrets.py",
            "mcuctl convert-secrets secrets.py",
            "mcuctl put settings.toml /settings.toml",
        ):
            self.assertIn(command, plan["problems"][0])

    def test_a_drive_the_computer_has_mounted_is_written_through_the_drive(self):
        with tempfile.TemporaryDirectory() as tmp:
            drive = Path(tmp)
            (drive / "settings.toml").write_text('KEEP = "me"\n')
            board = FakeBoard(boot=None)
            board.cp_readonly = True
            board.files["/settings.toml"] = b'KEEP = "me"\n'
            s = self.serial_session(board, "circuitpython")
            s._circuitpy_msc_root = lambda: drive
            s._circuitpy_host_path = lambda p: drive / p.lstrip("/")
            plan = s.wifi_access_plan("enable", "web1")
            self.assertTrue(plan["needs_credentials"])
            self.assertEqual(plan["problems"], [])
            with self.assertRaisesRegex(RuntimeError, "Wi-Fi name and password"):
                s.wifi_access_apply("enable", "web1", plan["sha256"])
            creds = {"ssid": "home net", "password": "joinpass"}
            board.files["/settings.toml"] = b'KEEP = "me"\n'
            real_read = s._read_text
            s._read_text = lambda t, path: (drive / path.lstrip("/")).read_text()
            s.wifi_access_apply("enable", "web1", plan["sha256"], credentials=creds)
            text = (drive / "settings.toml").read_text()
            self.assertIn('CIRCUITPY_WIFI_SSID = "home net"', text)
            self.assertIn('CIRCUITPY_WEB_API_PASSWORD = "web1"', text)
            plan = s.wifi_access_plan("disable")
            self.assertNotIn("joinpass", plan["diff"])
            s.wifi_access_apply("disable", None, plan["sha256"])
            self.assertEqual((drive / "settings.toml").read_text(), 'KEEP = "me"\n')
            s._read_text = real_read

    def test_circuitpython_says_so_when_the_drive_is_read_only(self):
        board = FakeBoard(boot=None)
        board.cp_writable = False
        board.files["/settings.toml"] = self.WIFI_LINES
        s = self.serial_session(board, "circuitpython")
        plan = s.wifi_access_plan("enable", "web1")
        with self.assertRaisesRegex(RuntimeError, "can not write"):
            s.wifi_access_apply("enable", "web1", plan["sha256"])
        self.assertEqual(board.files, {"/settings.toml": self.WIFI_LINES})


class BusyBoardTests(unittest.TestCase):
    def test_silent_webrepl_on_a_host_that_answers_ping_is_a_busy_board(self):
        s = sidecar.Session()
        err = webrepl.WebReplError("ws://10.0.0.5: no answer from 10.0.0.5:8266 in 5 s. ...")
        with mock.patch.object(webrepl, "host_answers_ping", return_value=True):
            msg = s._network_open_error("ws://10.0.0.5", err)
        self.assertEqual(msg, f"ws://10.0.0.5: {wifiboard.STUCK_MESSAGE}")

    def test_a_host_that_is_gone_keeps_the_plain_message(self):
        s = sidecar.Session()
        err = webrepl.WebReplError("ws://10.0.0.5: no answer from 10.0.0.5:8266 in 5 s.")
        with mock.patch.object(webrepl, "host_answers_ping", return_value=False):
            self.assertEqual(s._network_open_error("ws://10.0.0.5", err), str(err))

    def test_a_board_that_answered_before_and_goes_quiet_after_connecting_is_busy(self):
        s = sidecar.Session()
        s._answered.add("ws://10.0.0.5")
        err = webrepl.WebReplError("ws://10.0.0.5: no the password prompt within 5 s (got b'')")
        with mock.patch.object(webrepl, "host_answers_ping") as ping:
            self.assertIn(wifiboard.STUCK_MESSAGE, s._network_open_error("ws://10.0.0.5", err))
        ping.assert_not_called()

    def test_a_board_that_answered_before_and_is_now_off_is_not_called_busy(self):
        # A saved board that's switched off: the TCP connect times out and
        # ping gets no answer, so the plain "is the board on this network"
        # message stands.
        s = sidecar.Session()
        s._answered.add("ws://10.0.0.5")
        err = webrepl.WebReplError("ws://10.0.0.5: no answer from 10.0.0.5:8266 in 5 s.")
        with mock.patch.object(webrepl, "host_answers_ping", return_value=False):
            self.assertEqual(s._network_open_error("ws://10.0.0.5", err), str(err))

    def test_a_board_that_answered_before_and_still_answers_ping_is_busy(self):
        s = sidecar.Session()
        s._answered.add("ws://10.0.0.5")
        err = webrepl.WebReplError("ws://10.0.0.5: no answer from 10.0.0.5:8266 in 5 s.")
        with mock.patch.object(webrepl, "host_answers_ping", return_value=True):
            self.assertIn(wifiboard.STUCK_MESSAGE, s._network_open_error("ws://10.0.0.5", err))

    def test_a_refused_connection_is_not_called_busy(self):
        s = sidecar.Session()
        s._answered.add("ws://10.0.0.5")
        err = webrepl.WebReplError("ws://10.0.0.5: 10.0.0.5:8266 refused the connection.")
        self.assertEqual(s._network_open_error("ws://10.0.0.5", err), str(err))

    def _silent_board(self, answers=()):
        """A WebREPL link that answers only the bytes in ``answers``."""
        ws = mock.Mock(spec=webrepl.WebSocketSerial)
        ws.rx_total = 0
        ws.port = "ws://10.0.0.5"
        ws.is_open = True
        ws.inWaiting.return_value = 0

        def write(data):
            if any(key in data for key in answers):
                ws.rx_total += 6

        ws.write.side_effect = write
        return ws

    def _session(self, ws, *, raw=False):
        s = sidecar.Session()
        s.transport = mock.Mock(serial=ws, in_raw_repl=raw)
        s.NETWORK_INTERRUPT_WAIT = 0.4
        s.NETWORK_POKE_AFTER = 0.05
        s.NETWORK_POKE_EVERY = 0.1
        return s

    def test_a_board_that_answers_nothing_is_busy(self):
        # Firmware without the WebREPL Ctrl-C fix, in `while True: pass`:
        # the socket is never read, so neither Ctrl-C nor a poke is answered.
        ws = self._silent_board()
        with self.assertRaisesRegex(RuntimeError, "never yields"):
            self._session(ws).interrupt()
        writes = [c.args[0] for c in ws.write.call_args_list]
        self.assertEqual(writes[0], b"\r\x03")
        self.assertGreaterEqual(writes.count(b"\x02"), 2)

    def test_ctrl_c_that_gets_a_prompt_is_fine_and_not_poked(self):
        ws = self._silent_board(answers=(b"\x03",))
        result = self._session(ws).interrupt()
        self.assertTrue(result["ok"])
        self.assertIn("latency_ms", result)
        self.assertNotIn("poked", result)
        ws.write.assert_called_once_with(b"\r\x03")

    def test_a_silent_interrupt_is_found_out_by_the_poke(self):
        # A program that catches KeyboardInterrupt and ends quietly, or raw
        # REPL clearing its line: nothing comes back for Ctrl-C, but Ctrl-B
        # gets the banner, so the board is alive.
        ws = self._silent_board(answers=(b"\x02",))
        result = self._session(ws).interrupt()
        self.assertEqual(result["ok"], True)
        self.assertTrue(result["poked"])

    def test_a_session_holding_raw_repl_pokes_with_ctrl_a(self):
        ws = self._silent_board(answers=(b"\x01",))
        self.assertTrue(self._session(ws, raw=True).interrupt()["poked"])
        self.assertNotIn(b"\x02", [c.args[0] for c in ws.write.call_args_list])

    def _type_ctrl_c(self, ws):
        s = self._session(ws)
        s._repl_mode = True
        with mock.patch.object(s, "_start_repl_reader"), mock.patch.object(
            sidecar, "_notify"
        ) as notify:
            s.repl_write("Aw==")  # base64 of b"\x03"
            import time

            time.sleep(0.8)
        return notify

    def test_ctrl_c_typed_in_the_repl_reports_a_busy_board(self):
        notify = self._type_ctrl_c(self._silent_board())
        notify.assert_called_once_with("repl_error", {"message": wifiboard.STUCK_MESSAGE})

    def test_ctrl_c_typed_in_the_repl_is_fine_when_the_poke_answers(self):
        notify = self._type_ctrl_c(self._silent_board(answers=(b"\x02",)))
        notify.assert_not_called()

    def test_a_login_hung_up_by_a_closing_client_is_retried(self):
        busy = webrepl.WebReplError(
            "ws://10.0.0.5: the board closed the connection before the password prompt."
        )
        s = sidecar.Session()
        s.WEBREPL_BUSY_RETRIES = (0, 0)
        with mock.patch.object(webrepl, "open_transport", side_effect=[busy, "t"]) as op:
            self.assertEqual(s._open_transport("ws://10.0.0.5", 115200), "t")
        self.assertEqual(op.call_count, 2)
        with mock.patch.object(
            webrepl, "open_transport", side_effect=busy
        ) as op, self.assertRaisesRegex(webrepl.WebReplError, "password prompt"):
            s._open_transport("ws://10.0.0.5", 115200)
        self.assertEqual(op.call_count, 3)
        other = webrepl.WebReplError("ws://10.0.0.5: 10.0.0.5:8266 refused the connection.")
        with mock.patch.object(
            webrepl, "open_transport", side_effect=other
        ) as op, self.assertRaises(webrepl.WebReplError):
            s._open_transport("ws://10.0.0.5", 115200)
        self.assertEqual(op.call_count, 1)

    def test_mount_over_wifi_is_refused_with_a_reason(self):
        s = network_session(FakeBoard())
        with self.assertRaisesRegex(RuntimeError, "serial only"):
            s.mount("/tmp")


@unittest.skipIf(sys.platform == "win32", "ping flags differ; covered by the POSIX branch")
class PingTests(unittest.TestCase):
    def test_a_reply_needs_a_ttl(self):
        done = mock.Mock(stdout="Reply from 10.0.0.1: Destination host unreachable.")
        with mock.patch("subprocess.run", return_value=done):
            self.assertFalse(webrepl.host_answers_ping("10.0.0.5"))
        done = mock.Mock(stdout="64 bytes from 10.0.0.5: icmp_seq=1 ttl=255 time=4 ms")
        with mock.patch("subprocess.run", return_value=done):
            self.assertTrue(webrepl.host_answers_ping("10.0.0.5"))
        with mock.patch("subprocess.run", side_effect=OSError("no ping")):
            self.assertIsNone(webrepl.host_answers_ping("10.0.0.5"))


class PwaRelayTests(StoreCase):
    def test_connect_gets_the_stored_password_and_the_board_is_remembered(self):
        from mcuctl import pwa

        boards.remember(IDENTITY)
        boards.set_password("e8f60ae0f070", "p4wifi")
        params = {"device": "ws://192.168.1.147"}
        keep = pwa._prepare_connect(params)
        self.assertEqual(params["password"], "p4wifi")
        self.assertTrue(params["known"])
        pwa._after_reply("connect", keep, {"board": dict(IDENTITY, ip="192.168.1.160")})
        self.assertEqual(boards.listing()[0]["ip"], "192.168.1.160")

    def test_a_typed_password_is_saved_only_when_asked(self):
        from mcuctl import pwa

        params = {"device": "ws://10.0.0.5", "password": "typed1"}
        keep = pwa._prepare_connect(params)
        pwa._after_reply("connect", keep, {"board": {"uid": "cafe01", "hostname": "b"}})
        self.assertEqual(boards.passwords(), {})
        params = {"device": "ws://10.0.0.5", "password": "typed1", "remember": True}
        keep = pwa._prepare_connect(params)
        self.assertNotIn("remember", params)
        pwa._after_reply("connect", keep, {"board": {"uid": "cafe01", "hostname": "b"}})
        self.assertEqual(boards.passwords(), {"cafe01": "typed1"})

    def test_local_methods_never_return_a_password(self):
        from mcuctl import pwa

        boards.remember(IDENTITY)
        pwa._local_method("wifi_password_set", {"board": "e8f60ae0f070", "password": "p4wifi"})
        rows = pwa._local_method("wifi_boards", {})
        self.assertTrue(rows[0]["hasPassword"])
        self.assertNotIn("p4wifi", json.dumps(rows))

    def test_forgetting_a_board_drops_it_and_its_password_for_good(self):
        from mcuctl import pwa

        boards.remember(IDENTITY)
        boards.set_password("e8f60ae0f070", "p4wifi")
        self.assertIn("wifi_board_forget", pwa.LOCAL_METHODS)
        self.assertEqual(pwa._local_method("wifi_board_forget", {"uid": "e8f60ae0f070"}), {"ok": True})
        self.assertEqual(pwa._local_method("wifi_boards", {}), [])
        self.assertEqual(json.loads((self.home / "config.json").read_text()).get("wifiBoards"), {})
        self.assertEqual(boards.passwords(), {})
        self.assertEqual(pwa._local_method("wifi_board_forget", {"uid": "e8f60ae0f070"}), {"ok": False})


if __name__ == "__main__":
    unittest.main()
