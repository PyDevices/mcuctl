# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""romfs takes -d and --baud before or after its subcommand."""

import contextlib
import io
import unittest

from mcuctl import cli


class RomfsDeviceOptionTests(unittest.TestCase):
    def parse(self, *argv):
        return cli.build_parser().parse_args(["romfs", *argv])

    def test_device_before_and_after_deploy(self):
        for argv in (
            ("-d", "COM115", "deploy", "image.romfs"),
            ("deploy", "-d", "COM115", "image.romfs"),
            ("deploy", "image.romfs", "-d", "COM115"),
        ):
            ns = self.parse(*argv)
            self.assertEqual((ns.device, ns.romfs_cmd, ns.path), ("COM115", "deploy", "image.romfs"), argv)

    def test_build_and_query_take_the_device_after(self):
        ns = self.parse("build", "-d", "COM1", "src", "-o", "out.romfs", "--partition", "1")
        self.assertEqual((ns.device, ns.path, ns.output, ns.partition), ("COM1", "src", "out.romfs", 1))
        self.assertEqual(self.parse("query", "-d", "COM1").device, "COM1")
        self.assertIsNone(self.parse("query").device)

    def test_deploy_from_release_takes_an_optional_version(self):
        ns = self.parse("deploy", "--from-release", "--preview", "-d", "COM1")
        self.assertEqual((ns.path, ns.from_release, ns.preview, ns.device), (None, "", True, "COM1"))
        ns = self.parse("deploy", "--from-release", "v1.0.0", "--force")
        self.assertEqual((ns.from_release, ns.force), ("v1.0.0", True))

    def test_deploy_requires_one_source(self):
        for argv in (("deploy",), ("deploy", "image.romfs", "--from-release")):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.parse(*argv)


if __name__ == "__main__":
    unittest.main()
