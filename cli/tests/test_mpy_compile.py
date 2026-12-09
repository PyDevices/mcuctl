# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""Compile-on-upload via mpy-cross (mcuctl#4). No board or real mpy-cross required."""

from __future__ import annotations

import unittest
from unittest import mock


def _load_sidecar():
    from mcuctl import sidecar

    return sidecar


class FindMpyCrossTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_sidecar()

    def test_prefers_the_firmware_workspace_build(self):
        import os
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            built_dir = Path(td) / "mpy-cross" / "build"
            built_dir.mkdir(parents=True)
            built = built_dir / "mpy-cross"
            built.write_text("")
            with mock.patch(
                "mcuctl.firmware.find_micropython", return_value=Path(td)
            ), mock.patch.object(self.mod.shutil, "which", return_value="/usr/bin/mpy-cross"):
                exe = self.mod.find_mpy_cross(workspace=td)
            self.assertEqual(exe, str(built))
            self.assertTrue(os.path.isabs(exe))

    def test_falls_back_to_path(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "mpy-cross")
            Path(path).write_bytes(b"ok")
            with mock.patch("mcuctl.firmware.find_micropython", return_value=None), mock.patch.object(
                self.mod.shutil, "which", return_value=path
            ):
                exe = self.mod.find_mpy_cross()
            self.assertEqual(exe, path)

    def test_falls_back_to_mpy_cross_exe_on_path(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            path_exe = str(Path(td) / "mpy-cross.exe")
            Path(path_exe).write_bytes(b"MZ")

            def which(name: str):
                return path_exe if name == "mpy-cross.exe" else None

            with mock.patch("mcuctl.firmware.find_micropython", return_value=None), mock.patch.object(
                self.mod.shutil, "which", side_effect=which
            ), mock.patch.object(self.mod.sys, "platform", "win32"):
                exe = self.mod.find_mpy_cross()
            self.assertEqual(exe, path_exe)

    def test_prefers_mpy_cross_over_mpy_cross_exe_on_path(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "mpy-cross")
            path_exe = str(Path(td) / "mpy-cross.exe")
            Path(path).write_bytes(b"ok")
            Path(path_exe).write_bytes(b"MZ")

            def which(name: str):
                return {"mpy-cross": path, "mpy-cross.exe": path_exe}.get(name)

            with mock.patch("mcuctl.firmware.find_micropython", return_value=None), mock.patch.object(
                self.mod.shutil, "which", side_effect=which
            ):
                exe = self.mod.find_mpy_cross()
            self.assertEqual(exe, path)

    def test_windows_skips_linux_elf_in_the_firmware_tree(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            built_dir = Path(td) / "mpy-cross" / "build"
            built_dir.mkdir(parents=True)
            elf = built_dir / "mpy-cross"
            elf.write_bytes(b"\x7fELFnot-a-windows-binary")
            path_exe = str(Path(td) / "from-path.exe")
            Path(path_exe).write_bytes(b"MZ")

            def which(name: str):
                return path_exe if name == "mpy-cross.exe" else None

            with mock.patch(
                "mcuctl.firmware.find_micropython", return_value=Path(td)
            ), mock.patch.object(self.mod.shutil, "which", side_effect=which), mock.patch.object(
                self.mod.sys, "platform", "win32"
            ):
                exe = self.mod.find_mpy_cross(workspace=td)
            self.assertEqual(exe, path_exe)

    def test_raises_a_clear_error_when_nothing_is_found(self):
        with mock.patch("mcuctl.firmware.find_micropython", return_value=None), mock.patch.object(
            self.mod.shutil, "which", return_value=None
        ), self.assertRaises(RuntimeError) as ctx:
            self.mod.find_mpy_cross()
        self.assertIn("mpy-cross not found", str(ctx.exception))


class MpyCrossVersionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_sidecar()

    def test_parses_the_version_banner(self):
        proc = mock.Mock(stdout="MicroPython v1.24.0 on 2024-11-29; mpy-cross emitting mpy v6.3\n", stderr="")
        with mock.patch.object(self.mod.subprocess, "run", return_value=proc):
            self.assertEqual(self.mod.mpy_cross_version("mpy-cross"), (6, 3))

    def test_unparseable_output_is_a_clear_error(self):
        proc = mock.Mock(stdout="", stderr="not mpy-cross at all")
        with mock.patch.object(self.mod.subprocess, "run", return_value=proc), self.assertRaises(
            RuntimeError
        ) as ctx:
            self.mod.mpy_cross_version("mpy-cross")
        self.assertIn("could not determine mpy-cross version", str(ctx.exception))


class CompiledRemotePathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_sidecar()

    def test_a_py_name_becomes_mpy_keeping_the_directory(self):
        self.assertEqual(self.mod._compiled_remote_path("/lib/a.py"), "/lib/a.mpy")

    def test_a_bare_py_name_becomes_mpy(self):
        self.assertEqual(self.mod._compiled_remote_path("a.py"), "a.mpy")

    def test_an_mpy_name_is_kept(self):
        self.assertEqual(self.mod._compiled_remote_path("/lib/b.mpy"), "/lib/b.mpy")

    def test_any_other_name_is_refused(self):
        with self.assertRaises(RuntimeError) as ctx:
            self.mod._compiled_remote_path("/lib/a.txt")
        self.assertIn(".mpy", str(ctx.exception))


class BoardMpyVersionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_sidecar()

    def test_reads_the_low_byte_of_sys_implementation_mpy(self):
        session = self.mod.Session()
        t = mock.Mock()
        t.eval.return_value = 6
        self.assertEqual(session._board_mpy_version(t), 6)

    def test_a_board_without_mpy_attribute_reports_zero(self):
        session = self.mod.Session()
        t = mock.Mock()
        t.eval.side_effect = RuntimeError("no attribute")
        self.assertEqual(session._board_mpy_version(t), 0)


class PrepareMpyCompileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_sidecar()

    def test_rejects_circuitpython_before_touching_mpy_cross(self):
        session = self.mod.Session()
        session.interpreter = "circuitpython"
        with self.assertRaises(RuntimeError) as ctx:
            session._prepare_mpy_compile(mock.Mock())
        self.assertIn("MicroPython-only", str(ctx.exception))

    def test_matching_versions_return_the_exe(self):
        session = self.mod.Session()
        session.interpreter = "micropython"
        with mock.patch.object(
            self.mod, "find_mpy_cross", return_value="/ws/mpy-cross"
        ), mock.patch.object(self.mod, "mpy_cross_version", return_value=(6, 3)), mock.patch.object(
            session, "_board_mpy_version", return_value=6
        ), mock.patch.object(self.mod.config, "resolve", return_value=""):
            exe = session._prepare_mpy_compile(mock.Mock())
        self.assertEqual(exe, "/ws/mpy-cross")

    def test_a_version_mismatch_is_a_clear_error_not_a_silent_upload(self):
        session = self.mod.Session()
        session.interpreter = "micropython"
        with mock.patch.object(
            self.mod, "find_mpy_cross", return_value="/ws/mpy-cross"
        ), mock.patch.object(self.mod, "mpy_cross_version", return_value=(6, 3)), mock.patch.object(
            session, "_board_mpy_version", return_value=5
        ), mock.patch.object(self.mod.config, "resolve", return_value=""), self.assertRaises(
            RuntimeError
        ) as ctx:
            session._prepare_mpy_compile(mock.Mock())
        self.assertIn("mpy v6.3", str(ctx.exception))
        self.assertIn("mpy v5", str(ctx.exception))

    def test_a_board_that_does_not_report_its_mpy_version_is_not_blocked(self):
        session = self.mod.Session()
        session.interpreter = "micropython"
        with mock.patch.object(
            self.mod, "find_mpy_cross", return_value="/ws/mpy-cross"
        ), mock.patch.object(self.mod, "mpy_cross_version", return_value=(6, 3)), mock.patch.object(
            session, "_board_mpy_version", return_value=0
        ), mock.patch.object(self.mod.config, "resolve", return_value=""):
            exe = session._prepare_mpy_compile(mock.Mock())
        self.assertEqual(exe, "/ws/mpy-cross")


class CompileToMpyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_sidecar()

    def test_invokes_mpy_cross_and_reads_back_the_output(self):
        session = self.mod.Session()

        def fake_run(argv, **kw):
            out_path = argv[argv.index("-o") + 1]
            with open(out_path, "wb") as f:
                f.write(b"\xfdcompiled")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(self.mod.subprocess, "run", side_effect=fake_run):
            name, data = session._compile_to_mpy("mpy-cross", "a.py", b"print(1)\n")
        self.assertEqual(name, "a.mpy")
        self.assertEqual(data, b"\xfdcompiled")

    def test_a_compile_failure_raises_with_the_mpy_cross_stderr(self):
        session = self.mod.Session()
        proc = mock.Mock(returncode=1, stdout="", stderr="a.py:1: SyntaxError")
        with mock.patch.object(self.mod.subprocess, "run", return_value=proc), self.assertRaises(
            RuntimeError
        ) as ctx:
            session._compile_to_mpy("mpy-cross", "a.py", b"def(:\n")
        self.assertIn("SyntaxError", str(ctx.exception))


class FsWriteCompileOnUploadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_sidecar()

    def _session_with_fake_raw(self, t):
        session = self.mod.Session()
        session.interpreter = "micropython"
        session.with_raw = lambda fn, soft_reset=False: fn(t)
        session._ensure_cp_writable = lambda t: None
        session._sync_remote_fs = lambda t: None
        return session

    def test_compiles_py_files_and_writes_the_mpy_extension(self):
        t = mock.Mock()
        session = self._session_with_fake_raw(t)
        with mock.patch.object(
            session, "_prepare_mpy_compile", return_value="mpy-cross"
        ), mock.patch.object(
            session, "_compile_to_mpy", return_value=("a.mpy", b"COMPILED")
        ):
            result = session.fs_write("/a.py", self.mod.base64.b64encode(b"print(1)").decode(), mpy=True)
        t.fs_writefile.assert_called_once_with("/a.mpy.part", b"COMPILED", progress_callback=mock.ANY)
        t.exec.assert_called_once_with("import os\nos.rename('/a.mpy.part','/a.mpy')")
        self.assertEqual(result["path"], "/a.mpy")
        self.assertTrue(result["compiled"])

    def test_a_py_file_sent_to_an_mpy_name_is_compiled_there(self):
        # mcuctl#319: the remote name decided, so source landed as /a.mpy.
        t = mock.Mock()
        session = self._session_with_fake_raw(t)
        with mock.patch.object(
            session, "_prepare_mpy_compile", return_value="mpy-cross"
        ), mock.patch.object(
            session, "_compile_to_mpy", return_value=("a.mpy", b"M\x06COMPILED")
        ) as compile_:
            result = session.fs_write(
                "/lib/b.mpy", self.mod.base64.b64encode(b"print(1)").decode(), mpy=True, src_name="a.py"
            )
        compile_.assert_called_once_with("mpy-cross", "a.py", b"print(1)")
        t.fs_writefile.assert_called_once_with("/lib/b.mpy.part", b"M\x06COMPILED", progress_callback=mock.ANY)
        self.assertEqual(result["path"], "/lib/b.mpy")
        self.assertTrue(result["compiled"])

    def test_a_py_file_sent_to_another_py_name_lands_as_that_name_compiled(self):
        t = mock.Mock()
        session = self._session_with_fake_raw(t)
        with mock.patch.object(
            session, "_prepare_mpy_compile", return_value="mpy-cross"
        ), mock.patch.object(session, "_compile_to_mpy", return_value=("a.mpy", b"M\x06C")):
            result = session.fs_write(
                "/lib/b.py", self.mod.base64.b64encode(b"print(1)").decode(), mpy=True, src_name="a.py"
            )
        self.assertEqual(result["path"], "/lib/b.mpy")

    def test_source_is_never_written_under_an_mpy_name(self):
        t = mock.Mock()
        session = self._session_with_fake_raw(t)
        with self.assertRaises(RuntimeError) as ctx:
            session.fs_write("/a.mpy", self.mod.base64.b64encode(b"def hello():\n").decode())
        self.assertIn("isn't compiled bytecode", str(ctx.exception))
        t.fs_writefile.assert_not_called()

    def test_an_excluded_file_sent_to_an_mpy_name_is_refused(self):
        t = mock.Mock()
        session = self._session_with_fake_raw(t)
        with mock.patch.object(self.mod.config, "resolve", return_value=["boot.py", "main.py"]), self.assertRaises(
            RuntimeError
        ):
            session.fs_write(
                "/boot.mpy", self.mod.base64.b64encode(b"pass").decode(), mpy=True, src_name="boot.py"
            )
        t.fs_writefile.assert_not_called()

    def test_boot_py_is_never_compiled_even_when_mpy_is_requested(self):
        t = mock.Mock()
        session = self._session_with_fake_raw(t)
        with mock.patch.object(self.mod.config, "resolve", return_value=["boot.py", "main.py"]):
            result = session.fs_write("/boot.py", self.mod.base64.b64encode(b"pass").decode(), mpy=True)
        t.fs_writefile.assert_called_once_with("/boot.py.part", b"pass", progress_callback=mock.ANY)
        t.exec.assert_called_once_with("import os\nos.rename('/boot.py.part','/boot.py')")
        self.assertFalse(result["compiled"])

    def test_mpy_against_circuitpython_msc_is_a_clear_error(self):
        session = self.mod.Session()
        session._circuitpy_host_path = lambda path: mock.Mock()
        with self.assertRaises(RuntimeError) as ctx:
            session.fs_write("/a.py", self.mod.base64.b64encode(b"print(1)").decode(), mpy=True)
        self.assertIn("MicroPython-only", str(ctx.exception))

    def test_verify_hashes_the_compiled_bytes_not_the_source(self):
        t = mock.Mock()
        t.fs_hashfile.return_value = self.mod.host_sha256(b"COMPILED")
        session = self._session_with_fake_raw(t)
        with mock.patch.object(
            session, "_prepare_mpy_compile", return_value="mpy-cross"
        ), mock.patch.object(
            session, "_compile_to_mpy", return_value=("a.mpy", b"COMPILED")
        ):
            result = session.fs_write(
                "/a.py", self.mod.base64.b64encode(b"print(1)").decode(), mpy=True, verify=True
            )
        self.assertEqual(result["verified"], self.mod.host_sha256(b"COMPILED"))


class CpLocalToRemoteCompileOnUploadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_sidecar()

    def test_a_directory_copy_compiles_py_files_but_skips_the_excluded_ones(self):
        import os
        import tempfile

        session = self.mod.Session()
        session.interpreter = "micropython"
        session._circuitpy_msc_root = lambda: None
        session._remote_isdir = lambda t, path: False

        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "app"))
            with open(os.path.join(td, "app", "lib.py"), "w") as f:
                f.write("print(1)\n")
            with open(os.path.join(td, "app", "main.py"), "w") as f:
                f.write("print(2)\n")

            t = mock.Mock()
            copied: list[str] = []
            verified: list[str] = []
            with mock.patch.object(
                session, "_prepare_mpy_compile", return_value="mpy-cross"
            ), mock.patch.object(
                session,
                "_compile_to_mpy",
                side_effect=lambda exe, name, data: (name.replace(".py", ".mpy"), b"COMPILED"),
            ), mock.patch.object(self.mod.config, "resolve", return_value=["boot.py", "main.py"]):
                session._cp_local_to_remote(
                    t, os.path.join(td, "app"), "/app", False, copied, verified, mpy=True
                )

        self.assertIn("/app/lib.mpy", copied)
        self.assertIn("/app/main.py", copied)
        self.assertNotIn("/app/main.mpy", copied)

    def test_a_single_file_keeps_the_remote_name_it_was_given(self):
        import os
        import tempfile

        session = self.mod.Session()
        session.interpreter = "micropython"
        session._circuitpy_msc_root = lambda: None
        session._remote_isdir = lambda t, path: False

        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "a.py")
            with open(src, "w") as f:
                f.write("print(1)\n")
            t = mock.Mock()
            copied: list[str] = []
            with mock.patch.object(
                session, "_prepare_mpy_compile", return_value="mpy-cross"
            ), mock.patch.object(
                session, "_compile_to_mpy", return_value=("a.mpy", b"M\x06C")
            ), mock.patch.object(self.mod.config, "resolve", return_value=["boot.py", "main.py"]):
                session._cp_local_to_remote(t, src, "/lib/b.mpy", False, copied, [], mpy=True)

        self.assertEqual(copied, ["/lib/b.mpy"])


if __name__ == "__main__":
    unittest.main()
