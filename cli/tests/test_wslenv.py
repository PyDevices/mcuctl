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
import unittest
from unittest import mock

from mcuctl import cli
from mcuctl.cli import (
    _WSL_INTEROP_FALLBACK,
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


class StaleWslInteropTests(unittest.TestCase):
    """A shell's WSL_INTEROP socket dies with its owner (mcuctl#28).

    Every Windows .exe launch then times out on accept4 with errno 110, the
    sidecar dies before ``ready``, and the old message sent the reader to the
    serial port -- which was fine the whole time.
    """

    def test_a_live_socket_is_left_alone(self):
        with (
            mock.patch.dict(os.environ, {"WSL_INTEROP": "/run/WSL/99_interop"}, clear=True),
            mock.patch("os.path.exists", return_value=True),
        ):
            self.assertIsNone(_live_wsl_interop())

    def test_a_dead_socket_falls_back_to_inits(self):
        with (
            mock.patch.dict(os.environ, {"WSL_INTEROP": "/run/WSL/99_interop"}, clear=True),
            mock.patch("os.path.exists", lambda p: p == _WSL_INTEROP_FALLBACK),
        ):
            self.assertEqual(_live_wsl_interop(), _WSL_INTEROP_FALLBACK)

    def test_no_fallback_when_init_socket_is_absent_too(self):
        with (
            mock.patch.dict(os.environ, {"WSL_INTEROP": "/run/WSL/99_interop"}, clear=True),
            mock.patch("os.path.exists", return_value=False),
        ):
            self.assertIsNone(_live_wsl_interop())

    def test_nothing_to_do_off_wsl(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(_live_wsl_interop())

    def test_spawn_env_substitutes_the_live_socket(self):
        env = {"WSL_DISTRO_NAME": "Ubuntu", "WSL_INTEROP": "/run/WSL/99_interop"}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch("os.path.exists", lambda p: p == _WSL_INTEROP_FALLBACK),
        ):
            spawned = _wslenv_forwarded_env("python.exe")
        self.assertIsNotNone(spawned)
        self.assertEqual(spawned["WSL_INTEROP"], _WSL_INTEROP_FALLBACK)

    def test_spawn_env_still_returns_none_when_everything_is_healthy(self):
        env = {"WSL_DISTRO_NAME": "Ubuntu", "WSL_INTEROP": "/run/WSL/99_interop"}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch("os.path.exists", return_value=True),
        ):
            self.assertIsNone(_wslenv_forwarded_env("python.exe"))


class SidecarDiedMessageTests(unittest.TestCase):
    def test_vsock_failure_is_named_and_not_blamed_on_the_port(self):
        stderr = "<3>WSL (387453 - ) ERROR: UtilAcceptVsock:280: accept4 failed 110"
        message = _sidecar_died_message(stderr)
        self.assertIn("WSL interop", message)
        self.assertIn(_WSL_INTEROP_FALLBACK, message)
        self.assertIn("not the serial port", message)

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

    def test_stale_socket_retries_and_keeps_environment_local(self):
        failed = self.process('', 'UtilAcceptVsock: accept4 failed 110\n')
        ready = self.process('{"type":"notify","method":"ready"}\n', '')
        env = {'WSL_DISTRO_NAME': 'Ubuntu', 'WSL_INTEROP': '/stale'}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch('os.path.exists', return_value=True), \
                mock.patch.object(cli, 'own_module_argv', return_value=['python.exe']), \
                mock.patch.object(cli.subprocess, 'Popen', side_effect=[failed, ready]) as popen, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            client = cli.SidecarClient('python.exe')
            self.assertEqual(os.environ['WSL_INTEROP'], '/stale')
        self.assertIs(client.proc, ready)
        self.assertEqual(popen.call_args_list[1].kwargs['env']['WSL_INTEROP'], cli._WSL_INTEROP_FALLBACK)
        self.assertNotIn('Try: export', err.getvalue())

    def test_retry_failure_shows_hint(self):
        def failed():
            return self.process('', 'accept4 failed 110\n')
        with mock.patch.dict(os.environ, {'WSL_INTEROP': '/stale'}, clear=True), \
                mock.patch('os.path.exists', return_value=True), \
                mock.patch.object(cli, 'own_module_argv', return_value=['python.exe']), \
                mock.patch.object(cli.subprocess, 'Popen', side_effect=[failed(), failed()]) as popen, \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            cli.SidecarClient('python.exe')
        self.assertEqual(popen.call_count, 2)
        self.assertIn('Try: export', err.getvalue())

    def test_unrelated_failure_is_not_retried(self):
        failed = self.process('', 'ImportError: missing module\n')
        with mock.patch.dict(os.environ, {'WSL_INTEROP': '/stale'}, clear=True), \
                mock.patch('os.path.exists', return_value=True), \
                mock.patch.object(cli, 'own_module_argv', return_value=['python.exe']), \
                mock.patch.object(cli.subprocess, 'Popen', return_value=failed) as popen, \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            cli.SidecarClient('python.exe')
        self.assertEqual(popen.call_count, 1)
        self.assertNotIn('Try: export', err.getvalue())

    def test_retry_with_different_error_keeps_hint(self):
        first = self.process('', 'accept4 failed 110\n')
        second = self.process('', 'ImportError: missing module\n')
        with mock.patch.dict(os.environ, {'WSL_INTEROP': '/stale'}, clear=True), \
                mock.patch('os.path.exists', return_value=True), \
                mock.patch.object(cli, 'own_module_argv', return_value=['python.exe']), \
                mock.patch.object(cli.subprocess, 'Popen', side_effect=[first, second]), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            cli.SidecarClient('python.exe')
        self.assertIn('Try: export', err.getvalue())
        self.assertIn('ImportError', err.getvalue())


class DiscoveryRetryTests(unittest.TestCase):
    def test_resolve_retries_interop_failures_within_probe_timeout(self):
        for message in ('UtilAcceptVsock: accept4 failed 110',
                        'UtilConnectUnix: connect failed 111'):
            with self.subTest(message=message):
                def run(argv, *, failure=message, **kwargs):
                    recovered = (kwargs.get('env') or {}).get('WSL_INTEROP') == _WSL_INTEROP_FALLBACK
                    success = recovered or not argv[0].endswith('.exe')
                    return mock.Mock(returncode=0 if success else 1,
                                     stderr=b'' if success else failure.encode())

                env = {'WSL_DISTRO_NAME': 'Ubuntu', 'WSL_INTEROP': '/stale'}
                with mock.patch.dict(os.environ, env, clear=True), \
                        mock.patch.object(cli.config, 'resolve', return_value=None), \
                        mock.patch('os.path.exists', return_value=True), \
                        mock.patch.object(cli.subprocess, 'run', side_effect=run) as probe:
                    result = cli.resolve_python()
                    self.assertEqual(os.environ['WSL_INTEROP'], '/stale')
                self.assertTrue(result.endswith('python.exe'))
                self.assertEqual(probe.call_count, 2)
                retry = probe.call_args.kwargs
                self.assertGreater(retry['timeout'], 0)
                self.assertLessEqual(retry['timeout'], 15)
                self.assertEqual(retry['env']['WSL_INTEROP'], _WSL_INTEROP_FALLBACK)

    def test_unrelated_probe_failure_is_not_retried(self):
        failed = mock.Mock(returncode=1, stderr=b'ImportError: missing serial')
        with mock.patch.dict(os.environ, {'WSL_INTEROP': '/stale'}, clear=True), \
                mock.patch('os.path.exists', return_value=True), \
                mock.patch.object(cli.subprocess, 'run', return_value=failed) as run:
            self.assertEqual(cli._probe_python('python.exe', 15), 'ImportError: missing serial')
        self.assertEqual(run.call_count, 1)

    def test_retry_uses_only_remaining_probe_time(self):
        failed = mock.Mock(returncode=1, stderr=b'accept4 failed 110')
        ready = mock.Mock(returncode=0, stderr=b'')
        with mock.patch.dict(os.environ, {'WSL_INTEROP': '/stale'}, clear=True), \
                mock.patch('os.path.exists', return_value=True), \
                mock.patch.object(cli.time, 'monotonic', side_effect=[100, 104]), \
                mock.patch.object(cli.subprocess, 'run', side_effect=[failed, ready]) as run:
            self.assertIsNone(cli._probe_python('python.exe', 15))
        self.assertEqual(run.call_args_list[1].kwargs['timeout'], 11)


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
            fallback = pathlib.Path(tmp) / 'interop'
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
                        'cli._WSL_INTEROP_FALLBACK = os.environ["TEST_INTEROP"]; '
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
                    self.assertIn('Try: export', state.get('error', ''))
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=10)
                proc.stdout.close()
                proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
