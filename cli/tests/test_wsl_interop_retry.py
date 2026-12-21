# SPDX-License-Identifier: MIT

"""Retry Windows process startup after a stale WSL interop socket."""

import contextlib
import io
import os
import unittest
from unittest import mock

from mcuctl import cli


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
