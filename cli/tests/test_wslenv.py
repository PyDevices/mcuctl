# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""WSLENV forwarding when spawning a Windows interpreter from WSL (mcuctl#12).

A Windows binary spawned from WSL only receives env vars named in WSLENV
(with a translation flag) — a plain env dict passed to subprocess is not
enough. MICROPYPATH is the reported case: it silently falls back to the
Windows interpreter's own default lib path with no error.
"""

from __future__ import annotations

import contextlib
import io
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from mcuctl import cli
from mcuctl.cli import (
    _is_windows_python,
    _live_wsl_interop,
    _sidecar_died_message,
    _wsl_path_for_windows_sidecar,
    _wslenv_forwarded_env,
)


class IsWindowsPythonTests(unittest.TestCase):
    def test_exe_suffix_is_windows(self):
        self.assertTrue(_is_windows_python("python.exe"))

    def test_mnt_c_path_is_windows(self):
        self.assertTrue(_is_windows_python("/mnt/c/Users/bob/python.exe"))

    def test_linux_python_is_not_windows(self):
        self.assertFalse(_is_windows_python("/usr/bin/python3"))


class WslenvForwardedEnvTests(unittest.TestCase):
    def _wsl_env(self, **extra):
        env = {"WSL_DISTRO_NAME": "Ubuntu", "MICROPYPATH": "/home/x/lib"}
        env.update(extra)
        return env

    def test_adds_micropypath_for_a_windows_target_on_wsl(self):
        with mock.patch.dict(os.environ, self._wsl_env(), clear=True):
            env = _wslenv_forwarded_env("python.exe")
        self.assertIsNotNone(env)
        self.assertEqual(env["WSLENV"], "MICROPYPATH/l")

    def test_preserves_existing_wslenv_entries(self):
        with mock.patch.dict(os.environ, self._wsl_env(WSLENV="FOO/p"), clear=True):
            env = _wslenv_forwarded_env("python.exe")
        self.assertEqual(env["WSLENV"], "FOO/p:MICROPYPATH/l")

    def test_does_not_duplicate_an_existing_forward(self):
        with mock.patch.dict(os.environ, self._wsl_env(WSLENV="MICROPYPATH/l"), clear=True):
            env = _wslenv_forwarded_env("python.exe")
        self.assertIsNone(env)

    def test_none_for_a_linux_target(self):
        with mock.patch.dict(os.environ, self._wsl_env(), clear=True):
            env = _wslenv_forwarded_env("/usr/bin/python3")
        self.assertIsNone(env)

    def test_none_off_wsl(self):
        env_vars = {"MICROPYPATH": "/home/x/lib"}
        with mock.patch.dict(os.environ, env_vars, clear=True):
            env = _wslenv_forwarded_env("python.exe")
        self.assertIsNone(env)

    def test_adds_pythonpath_as_a_path_list(self):
        env_vars = {
            "WSL_DISTRO_NAME": "Ubuntu",
            "PYTHONPATH": "/home/x/mcuctl/cli/src",
        }
        with mock.patch.dict(os.environ, env_vars, clear=True):
            env = _wslenv_forwarded_env("python.exe")
        self.assertIsNotNone(env)
        self.assertEqual(env["WSLENV"], "PYTHONPATH/p")

    def test_forwards_both_micropypath_and_pythonpath(self):
        env_vars = {
            "WSL_DISTRO_NAME": "Ubuntu",
            "MICROPYPATH": "/home/x/lib",
            "PYTHONPATH": "/home/x/mcuctl/cli/src",
        }
        with mock.patch.dict(os.environ, env_vars, clear=True):
            env = _wslenv_forwarded_env("python.exe")
        self.assertEqual(env["WSLENV"], "MICROPYPATH/l:PYTHONPATH/p")

    def test_none_when_nothing_to_forward(self):
        with mock.patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu"}, clear=True):
            env = _wslenv_forwarded_env("python.exe")
        self.assertIsNone(env)


class WslPathForWindowsSidecarTests(unittest.TestCase):
    def test_translates_via_wslpath_on_wsl(self):
        fake = mock.Mock(returncode=0, stdout="\\\\wsl.localhost\\Ubuntu\\tmp\\tee.log\n")
        with mock.patch.dict(
            os.environ, {"WSL_DISTRO_NAME": "Ubuntu"}, clear=True
        ), mock.patch("mcuctl.cli.subprocess.run", return_value=fake) as run:
            got = _wsl_path_for_windows_sidecar("/tmp/tee.log")
        run.assert_called_once_with(
            ["wslpath", "-w", "/tmp/tee.log"], capture_output=True, text=True, timeout=3
        )
        self.assertEqual(got, "\\\\wsl.localhost\\Ubuntu\\tmp\\tee.log")

    def test_falls_back_to_unc_form_when_wslpath_is_unavailable(self):
        with mock.patch.dict(
            os.environ, {"WSL_DISTRO_NAME": "Ubuntu"}, clear=True
        ), mock.patch("mcuctl.cli.subprocess.run", side_effect=FileNotFoundError):
            got = _wsl_path_for_windows_sidecar("/tmp/tee.log")
        self.assertEqual(got, "\\\\wsl.localhost\\Ubuntu\\tmp\\tee.log")

    def test_leaves_a_windows_path_unchanged(self):
        with mock.patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu"}, clear=True):
            got = _wsl_path_for_windows_sidecar("C:\\tmp\\tee.log")
        self.assertEqual(got, "C:\\tmp\\tee.log")

    def test_leaves_path_unchanged_off_wsl(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            got = _wsl_path_for_windows_sidecar("/tmp/tee.log")
        self.assertEqual(got, "/tmp/tee.log")


class FakeClock:
    """Time that only moves when the code under test sleeps."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def patched(self):
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(cli.time, "monotonic", self.monotonic))
        stack.enter_context(mock.patch.object(cli.time, "sleep", self.sleep))
        return stack


@contextlib.contextmanager
def wsl_sockets(*names):
    """A stand-in /run/WSL holding one empty file per name; yields their paths."""
    with tempfile.TemporaryDirectory() as tmp:
        for name in names:
            (pathlib.Path(tmp) / name).touch()
        with mock.patch.object(cli, "_WSL_INTEROP_DIR", tmp):
            yield {name: str(pathlib.Path(tmp) / name) for name in names}


WSL = {"WSL_DISTRO_NAME": "Ubuntu"}
INTEROP_ERROR = "<3>WSL (387453 - ) ERROR: UtilAcceptVsock:280: accept4 failed 110\n"


class StaleWslInteropTests(unittest.TestCase):
    """A shell's WSL_INTEROP socket dies with its owner (mcuctl#28).

    Every Windows .exe launch then times out on accept4 with errno 110, the
    sidecar dies before ``ready``, and the old message sent the reader to the
    serial port -- which was fine the whole time.
    """

    def test_a_live_socket_is_left_alone(self):
        with wsl_sockets("1_interop", "2_interop") as socks, \
                mock.patch.dict(os.environ, {"WSL_INTEROP": socks["2_interop"]}, clear=True):
            self.assertIsNone(_live_wsl_interop())

    def test_a_dead_socket_falls_back_to_one_that_exists(self):
        with wsl_sockets("1_interop") as socks, \
                mock.patch.dict(os.environ, {"WSL_INTEROP": "/run/WSL/99_interop"}, clear=True):
            self.assertEqual(_live_wsl_interop(), socks["1_interop"])

    def test_no_fallback_when_no_socket_exists(self):
        with wsl_sockets(), mock.patch.dict(os.environ, {"WSL_INTEROP": "/run/WSL/99_interop"}, clear=True):
            self.assertIsNone(_live_wsl_interop())

    def test_nothing_to_do_off_wsl(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(_live_wsl_interop())

    def test_spawn_env_substitutes_a_socket_that_exists(self):
        env = dict(WSL, WSL_INTEROP="/run/WSL/99_interop")
        with wsl_sockets("1_interop") as socks, mock.patch.dict(os.environ, env, clear=True):
            spawned = _wslenv_forwarded_env("python.exe")
        self.assertEqual(spawned["WSL_INTEROP"], socks["1_interop"])

    def test_spawn_env_still_returns_none_when_everything_is_healthy(self):
        with wsl_sockets("2_interop") as socks, \
                mock.patch.dict(os.environ, dict(WSL, WSL_INTEROP=socks["2_interop"]), clear=True):
            self.assertIsNone(_wslenv_forwarded_env("python.exe"))

    def test_the_shells_own_socket_is_tried_first_then_the_rest_in_order(self):
        with wsl_sockets("1_interop", "2_interop", "7_interop") as socks:
            order = cli._interop_sockets(socks["2_interop"])
        self.assertEqual([os.path.basename(p) for p in order], ["2_interop", "1_interop", "7_interop"])


class SidecarDiedMessageTests(unittest.TestCase):
    def test_vsock_failure_is_named_and_not_blamed_on_the_port(self):
        message = _sidecar_died_message(INTEROP_ERROR, retried=60)
        self.assertIn("WSL interop is down", message)
        self.assertIn("not the serial port", message)
        self.assertIn("retried for 60 s across the sockets in /run/WSL", message)
        self.assertIn("cmd.exe /c ver", message)
        self.assertIn("wsl --shutdown", message)
        self.assertNotIn("2_interop", message)

    def test_accept4_alone_is_enough_to_recognise_it(self):
        self.assertIn("WSL interop", _sidecar_died_message("accept4 failed 110"))

    def test_any_other_failure_keeps_the_old_message(self):
        message = _sidecar_died_message("ImportError: no module named serial")
        self.assertTrue(message.startswith("sidecar exited early:"))
        self.assertNotIn("WSL interop", message)


class SidecarRetryTests(unittest.TestCase):
    def process(self, stdout, stderr):
        proc = mock.Mock()
        proc.stdout = io.StringIO(stdout)
        proc.stderr = io.StringIO(stderr)
        return proc

    def launcher(self, working, fail_first=0, stderr=INTEROP_ERROR):
        """A Popen stand-in that only starts on a socket in ``working``, and
        not before its ``fail_first``-th launch. ``calls`` lists the sockets."""
        calls = []

        def popen(argv, **kwargs):
            calls.append((kwargs.get("env") or {}).get("WSL_INTEROP"))
            if calls[-1] in working and len(calls) > fail_first:
                return self.process('{"type":"notify","method":"ready"}\n', "")
            return self.process("", stderr)

        popen.calls = calls
        return popen

    def start(self, popen, env, python="python.exe"):
        with mock.patch.dict(os.environ, env, clear=True), FakeClock().patched(), \
                mock.patch.object(cli, "own_module_argv", return_value=[python]), \
                mock.patch.object(cli.subprocess, "Popen", popen), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                return cli.SidecarClient(python), err.getvalue(), None
            except SystemExit as exit_:
                return None, err.getvalue(), exit_

    def test_a_working_socket_is_found_when_the_shells_own_is_dead(self):
        with wsl_sockets("1_interop", "2_interop") as socks:
            popen = self.launcher(working={socks["1_interop"]})
            client, err, _ = self.start(popen, dict(WSL, WSL_INTEROP=socks["2_interop"]))
        self.assertIsNotNone(client)
        self.assertEqual(popen.calls[1:], [socks["1_interop"]])
        self.assertNotIn("WSL interop", err)

    def test_it_recovers_when_interop_comes_back_within_the_window(self):
        with wsl_sockets("1_interop", "2_interop") as socks:
            popen = self.launcher(working=set(socks.values()), fail_first=5)
            client, _, _ = self.start(popen, dict(WSL, WSL_INTEROP=socks["2_interop"]))
        self.assertIsNotNone(client)
        self.assertEqual(len(popen.calls), 6)

    def test_it_gives_up_after_the_window_and_says_interop_is_down(self):
        with wsl_sockets("1_interop", "2_interop") as socks:
            popen = self.launcher(working=set())
            client, err, exit_ = self.start(popen, dict(WSL, WSL_INTEROP=socks["2_interop"]))
        self.assertIsNone(client)
        self.assertIsNotNone(exit_)
        self.assertGreater(len(popen.calls), 10)
        self.assertEqual(set(popen.calls[1:]), set(socks.values()))
        self.assertIn("WSL interop is down", err)
        self.assertIn("retried for 6", err)
        self.assertIn("cmd.exe /c ver", err)
        self.assertNotIn("Try: export", err)

    def test_an_unrelated_failure_is_not_retried(self):
        with wsl_sockets("1_interop"):
            popen = self.launcher(working=set(), stderr="ImportError: missing module\n")
            client, err, exit_ = self.start(popen, dict(WSL, WSL_INTEROP="/stale"))
        self.assertIsNotNone(exit_)
        self.assertEqual(len(popen.calls), 1)
        self.assertNotIn("WSL interop", err)

    def test_a_different_error_after_retrying_keeps_the_interop_note(self):
        first = self.process("", "accept4 failed 110\n")
        second = self.process("", "ImportError: missing module\n")
        with wsl_sockets("1_interop"), mock.patch.dict(os.environ, dict(WSL, WSL_INTEROP="/stale"), clear=True), \
                mock.patch.object(cli, "own_module_argv", return_value=["python.exe"]), \
                mock.patch.object(cli.subprocess, "Popen", side_effect=[first, second]), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            cli.SidecarClient("python.exe")
        self.assertIn("accept4", err.getvalue())
        self.assertIn("ImportError", err.getvalue())

    def test_off_wsl_a_failing_launch_is_not_retried(self):
        with wsl_sockets("1_interop"):
            popen = self.launcher(working={"unused"})
            client, _, exit_ = self.start(popen, {})
        self.assertIsNotNone(exit_)
        self.assertEqual(len(popen.calls), 1)

    def test_a_linux_interpreter_is_not_retried(self):
        with wsl_sockets("1_interop"):
            popen = self.launcher(working={"unused"})
            client, _, exit_ = self.start(popen, dict(WSL, WSL_INTEROP="/stale"), python="/usr/bin/python3")
        self.assertIsNotNone(exit_)
        self.assertEqual(len(popen.calls), 1)

    def test_a_silent_hang_on_wsl_is_killed_at_the_deadline(self):
        hang = mock.Mock()
        hang.stderr = io.StringIO("")
        release = __import__("threading").Event()
        hang.stdout = mock.Mock()
        hang.stdout.readline.side_effect = lambda: (release.wait(10), "")[1]
        hang.kill.side_effect = release.set
        with mock.patch.dict(os.environ, dict(WSL), clear=True), mock.patch.object(cli, "_SIDECAR_READY_SECONDS", 0.2), \
                mock.patch.object(cli, "own_module_argv", return_value=["python.exe"]), \
                mock.patch.object(cli.subprocess, "Popen", return_value=hang), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            cli.SidecarClient("python.exe")
        hang.kill.assert_called_once()
        self.assertIn("sidecar ready timeout", err.getvalue())


class DiscoveryRetryTests(unittest.TestCase):
    def probe(self, popen_run, env, cand="python.exe"):
        clock = FakeClock()
        with mock.patch.dict(os.environ, env, clear=True), clock.patched(), \
                mock.patch.object(cli.subprocess, "run", side_effect=popen_run) as run:
            return cli._probe_python(cand, 15), run

    def runner(self, working, fail_first=0):
        calls = []

        def run(argv, **kwargs):
            calls.append((kwargs.get("env") or {}).get("WSL_INTEROP"))
            ok = calls[-1] in working and len(calls) > fail_first
            return mock.Mock(returncode=0 if ok else 1, stderr=b"" if ok else INTEROP_ERROR.encode())

        run.calls = calls
        return run

    def test_probe_finds_the_socket_that_works(self):
        for message in ("UtilAcceptVsock: accept4 failed 110", "UtilConnectUnix: connect failed 111"):
            with self.subTest(message=message), wsl_sockets("1_interop", "2_interop") as socks:
                calls = []

                def run(argv, *, calls=calls, message=message, good=socks["1_interop"], **kwargs):
                    sock = (kwargs.get("env") or {}).get("WSL_INTEROP")
                    calls.append(sock)
                    ok = sock == good
                    return mock.Mock(returncode=0 if ok else 1, stderr=b"" if ok else message.encode())

                why, _ = self.probe(run, dict(WSL, WSL_INTEROP=socks["2_interop"]))
                self.assertIsNone(why)
                self.assertEqual(calls[-1], socks["1_interop"])

    def test_probe_waits_out_a_drop(self):
        with wsl_sockets("1_interop", "2_interop") as socks:
            run = self.runner(set(socks.values()), fail_first=6)
            why, _ = self.probe(run, dict(WSL, WSL_INTEROP=socks["2_interop"]))
        self.assertIsNone(why)
        self.assertEqual(len(run.calls), 7)

    def test_probe_gives_up_after_the_window(self):
        with wsl_sockets("1_interop") as socks:
            run = self.runner(set())
            why, _ = self.probe(run, dict(WSL, WSL_INTEROP=socks["1_interop"]))
        self.assertIn("accept4 failed", why)
        self.assertGreater(len(run.calls), 10)
        self.assertLess(len(run.calls), 40)

    def test_unrelated_probe_failure_is_not_retried(self):
        failed = mock.Mock(returncode=1, stderr=b"ImportError: missing serial")
        with mock.patch.dict(os.environ, dict(WSL, WSL_INTEROP="/stale"), clear=True), \
                mock.patch.object(cli.subprocess, "run", return_value=failed) as run:
            self.assertEqual(cli._probe_python("python.exe", 15), "ImportError: missing serial")
        self.assertEqual(run.call_count, 1)

    def test_probe_off_wsl_is_not_retried(self):
        with wsl_sockets("1_interop"):
            run = self.runner({"unused"})
            why, _ = self.probe(run, {})
        self.assertIn("accept4 failed", why)
        self.assertEqual(len(run.calls), 1)


class HolderRetryTests(unittest.TestCase):
    def test_pump_retries_before_ready(self):
        self.run_holder("ready")

    def test_retry_launch_failure_keeps_interop_hint(self):
        self.run_holder("launch_failure")

    def test_second_broken_pipe_keeps_interop_hint(self):
        self.run_holder("second_broken_pipe")

    def test_stop_while_starting(self):
        self.run_holder("stop")

    def run_holder(self, scenario):
        import json
        import pathlib
        import subprocess
        import sys
        import tempfile
        import time

        with tempfile.TemporaryDirectory() as tmp:
            sockets = pathlib.Path(tmp) / 'run-wsl'
            sockets.mkdir()
            fallback = sockets / '1_interop'
            fallback.touch()
            fake = pathlib.Path(tmp) / 'python.exe'
            fake.write_text(f'#!{sys.executable}\n' + '''import os, sys, time
if os.environ["WSL_INTEROP"] != os.environ["TEST_INTEROP"]:
    print("UtilAcceptVsock: accept4 failed 110", file=sys.stderr, flush=True)
    sys.exit(1)
print('MCUCTL-HOLD-READY {}', file=sys.stderr, flush=True)
sys.stdin.readline()
time.sleep(10)
''')
            fake.chmod(0o755)
            env = dict(os.environ, HOME=tmp, WSL_INTEROP='/stale', WSL_DISTRO_NAME='Ubuntu',
                       TEST_INTEROP=str(fallback))
            if scenario == "launch_failure":
                fake.write_text(f'#!{sys.executable}\n' + "import os, sys\nos.unlink(__file__)\nprint('accept4 failed 110', file=sys.stderr, flush=True)\n")
                fake.chmod(0o755)
            elif scenario == "second_broken_pipe":
                fake.write_text(f'#!{sys.executable}\n' + "import sys\nprint('accept4 failed 110', file=sys.stderr, flush=True)\n")
                fake.chmod(0o755)
            elif scenario == "stop":
                fake.write_text(f'#!{sys.executable}\n' + "import time\ntime.sleep(30)\n")
                fake.chmod(0o755)
            payload = {'device': 'fake', 'pump_python': str(fake),
                       'pump_spec': {'padding': 'x' * 100000} if scenario in ('launch_failure', 'second_broken_pipe') else {},
                       'pump_env': env}
            (pathlib.Path(tmp) / '.mcuctl' / 'holds' / 'fake').mkdir(parents=True)
            launcher = ('import os, sys; from mcuctl import cli, hold; '
                        'cli._WSL_INTEROP_DIR = os.path.dirname(os.environ["TEST_INTEROP"]); '
                        'cli._INTEROP_RETRY_SECONDS = 2; cli._INTEROP_PAUSE_SECONDS = 0.1; '
                        'sys.exit(hold.daemon_main("fake"))')
            proc = subprocess.Popen([sys.executable, '-c', launcher],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, env=env)
            try:
                proc.stdin.write(json.dumps(payload) + '\n')
                proc.stdin.close()
                state_file = pathlib.Path(tmp) / '.mcuctl' / 'holds' / 'fake' / 'hold.json'
                state = {}
                for _ in range(100):
                    if state_file.exists():
                        break
                    time.sleep(0.05)
                if scenario == 'stop':
                    import socket
                    for _ in range(100):
                        try:
                            state = json.loads(state_file.read_text())
                            with socket.create_connection(('127.0.0.1', state['port']), timeout=1) as conn:
                                conn.sendall((json.dumps({'token': state['token'], 'op': 'stop'}) + '\n').encode())
                                conn.recv(1024)
                            break
                        except (OSError, KeyError, ValueError):
                            time.sleep(0.05)
                    proc.wait(timeout=10)
                for _ in range(100):
                    if state_file.exists():
                        state = json.loads(state_file.read_text())
                        if state.get('state') in ('ready', 'failed', 'stopped'):
                            break
                    time.sleep(0.05)
                expected = {'ready': 'ready', 'launch_failure': 'failed', 'second_broken_pipe': 'failed', 'stop': 'stopped'}[scenario]
                self.assertEqual(state.get('state'), expected, state)
                if scenario in ('launch_failure', 'second_broken_pipe'):
                    self.assertIn('WSL interop is down', state.get('error', ''))
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=10)
                proc.stdout.close()
                proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
