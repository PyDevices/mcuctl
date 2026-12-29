# SPDX-FileCopyrightText: 2026 Brad Barnett
#
# SPDX-License-Identifier: MIT

"""Firmware from OmniPython's own releases (mcuctl.firmware_download.OmnipythonBuilds).

No network: the manifest in fixtures/ is a trimmed copy of one a real
omnipython-builds release carries (``firmware.json``), and the release list is
built here in the shape GitHub's API returns it.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from mcuctl import firmware_download as fd

FIXTURES = Path(__file__).resolve().parent / "fixtures"
REPO_API = "https://api.github.com/repos/PyDevices/omnipython-builds"
API = REPO_API + "/releases?per_page=100&page=1"
TAG_API = REPO_API + "/releases/tags/"
MANIFEST = json.loads((FIXTURES / "omnipython-firmware.json").read_text("utf-8"))


def release(
    tag: str, *, draft: bool = False, manifest: bool = True, drop: str = "", created: str = ""
) -> dict:
    """A release as the API lists it, with the files MANIFEST names."""
    names = ["firmware.json"] if manifest else []
    for b in MANIFEST["builds"]:
        names += [f["name"] for f in b["files"] if drop not in f["name"] or not drop]
    base = f"https://github.com/PyDevices/omnipython-builds/releases/download/{tag}"
    assets = [
        {
            "name": n,
            "url": f"https://api.github.com/repos/PyDevices/omnipython-builds/releases/assets/{i}",
            "browser_download_url": f"{base}/{n}",
        }
        for i, n in enumerate(names, 100)
    ]
    return {
        "tag_name": tag,
        "draft": draft,
        "prerelease": False,
        "created_at": created,
        "assets": assets,
    }


class Network:
    """A fetcher serving a release list and each release's manifest."""

    def __init__(self, releases: list[dict]):
        self.releases = releases
        self.urls: list[str] = []

    def __call__(self, url: str, timeout: float = 30.0) -> str:
        self.urls.append(url)
        if url == API:
            return json.dumps(self.releases)
        if url.startswith(TAG_API):
            for rel in self.releases:
                if not rel["draft"] and url == TAG_API + rel["tag_name"]:
                    return json.dumps(rel)
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        for rel in self.releases:
            for a in rel["assets"]:
                if a["name"] == "firmware.json" and url in (a["url"], a["browser_download_url"]):
                    return json.dumps({**MANIFEST, "tag": rel["tag_name"]})
        raise RuntimeError(f"unexpected fetch in a test: {url}")


class Isolated(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        patcher = mock.patch.object(fd, "CACHE_ROOT", Path(td.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict("os.environ", {"GH_TOKEN": "", "GITHUB_TOKEN": ""})
        env.start()
        self.addCleanup(env.stop)

    def catalog(self, net):
        return fd.load_catalog(fetch=net, source="omnipython")


class CatalogTests(Isolated):
    def test_builds_become_boards_by_their_id(self):
        cat = self.catalog(Network([release("v0.8.0")]))
        by_id = {b["board"]: b for b in cat}
        self.assertEqual(set(by_id), {"mp-p4-devkit", "mp-s3-octal", "cp-feather-rp2040", "mp-giga-shield"})
        self.assertEqual(by_id["mp-p4-devkit"]["port"], "esp32")
        self.assertEqual(by_id["mp-p4-devkit"]["flash_offset"], "0x2000")
        self.assertEqual(by_id["cp-feather-rp2040"]["port"], "rp2")

    def test_the_default_catalog_never_reads_the_releases(self):
        net = Network([release("v0.8.0")])
        with mock.patch.object(fd, "SOURCES", [fd.MicroPythonOrg()]), self.assertRaises(RuntimeError):
            fd.load_catalog(fetch=net)
        self.assertNotIn(API, net.urls)

    def test_an_unknown_source_names_the_ones_there_are(self):
        with self.assertRaisesRegex(RuntimeError, "micropython, omnipython"):
            fd.sources_for("nowhere")

    def test_releases_without_a_manifest_are_not_firmware(self):
        net = Network([release("v0.9.0", manifest=False), release("v0.8.0")])
        self.assertEqual(len(self.catalog(net)), 4)

    def test_no_release_is_an_error_that_mentions_drafts(self):
        with self.assertRaisesRegex(RuntimeError, "GH_TOKEN"):
            self.catalog(Network([release("v0.9.0", manifest=False)]))

    def test_an_empty_answer_is_not_kept_for_a_later_call_with_a_token(self):
        calls = []

        def net(url, timeout=30.0):
            calls.append(url)
            if url == API:
                return json.dumps([release("staged-x", draft=True)] if os.environ.get("GH_TOKEN") else [])
            return json.dumps({**MANIFEST, "tag": "staged-x"})

        with self.assertRaisesRegex(RuntimeError, "GH_TOKEN"):
            self.catalog(net)
        with mock.patch.dict("os.environ", {"GH_TOKEN": "t"}):
            self.assertEqual(len(self.catalog(net)), 4)

    def test_an_unknown_board_lists_what_the_source_has(self):
        net = Network([release("v0.8.0")])
        cat = self.catalog(net)
        with self.assertRaisesRegex(RuntimeError, r"source omnipython.*Closest catalog names: mp-s3-octal,.*asset name"):
            fd.download_board("ESP32_GENERIC_S3", catalog=cat, source="omnipython", fetch=net)


class PickTests(Isolated):
    def pick(self, board, net, **kw):
        cat = self.catalog(net)
        return fd.pick_download(fd.find_variant(board, catalog=cat), fetch=net, **kw)

    def test_esp_boards_get_the_whole_image_at_the_manifests_offset(self):
        net = Network([release("v0.8.0")])
        p4 = self.pick("mp-p4-devkit", net, preview=True)
        self.assertTrue(p4["name"].endswith(".bin") and not p4["name"].endswith(".app.bin"))
        self.assertEqual(p4["offset"], "0x2000")
        self.assertEqual(len(p4["sha256"]), 64)
        self.assertEqual(self.pick("mp-s3-octal", net, preview=True)["offset"], "0x0")

    def test_rp2_gets_the_uf2(self):
        got = self.pick("cp-feather-rp2040", Network([release("v0.8.0")]), preview=True)
        self.assertEqual(got["kind"], "uf2")

    def test_the_newest_release_is_the_default_and_a_tag_selects_one(self):
        net = Network([release("v0.9.0"), release("v0.8.0")])
        self.assertEqual(self.pick("mp-s3-octal", net, preview=True)["version"], "v0.9.0")
        self.assertEqual(self.pick("mp-s3-octal", net, preview=True, version="v0.8.0")["version"], "v0.8.0")
        with self.assertRaisesRegex(RuntimeError, "version v0.7.0 not found"):
            self.pick("mp-s3-octal", net, preview=True, version="v0.7.0")

    def test_a_set_version_selects_its_prerelease_without_preview(self):
        net = Network([release("firmware-0.10.0rc2"), release("firmware-0.10.0rc1")])
        board = "mp-s3-octal"
        self.assertEqual(self.pick(board, net, preview=True)["version"], "firmware-0.10.0rc2")
        chosen = self.pick(board, net, version="0.10.0rc1")
        self.assertEqual(chosen["version"], "firmware-0.10.0rc1")
        self.assertEqual(chosen["channel"], "preview")
        self.assertEqual(chosen, self.pick(board, net, version="firmware-0.10.0rc1"))

    def test_an_older_staged_set_can_still_be_selected_by_tag(self):
        tag = MANIFEST["tag"]
        net = Network([release("firmware-0.10.0rc1"), release(tag)])
        self.assertEqual(self.pick("mp-s3-octal", net, version=tag)["version"], tag)

    def test_missing_version_lists_each_set_once_even_for_a_multipart_image(self):
        net = Network([release("firmware-0.10.0rc2"), release("firmware-0.10.0rc1")])
        with self.assertRaisesRegex(RuntimeError, r"Available versions: firmware-0.10.0rc2, firmware-0.10.0rc1$"):
            self.pick("mp-giga-shield", net, version="9.9.9")

    def test_the_manifest_marks_previews_so_a_plain_ask_for_a_release_fails(self):
        net = Network([release("v0.8.0")])
        with self.assertRaisesRegex(RuntimeError, "no release build"):
            self.pick("mp-s3-octal", net)

    def test_a_plain_ask_that_only_a_preview_answers_names_the_flag_and_the_set(self):
        net = Network([release("staged-x", draft=True)])
        with self.assertRaisesRegex(RuntimeError, r"--preview.*staged-x|staged-x.*--preview"):
            self.pick("mp-s3-octal", net)

    def test_a_file_the_manifest_lists_but_the_release_lacks_is_an_error(self):
        net = Network([release("v0.8.0", drop="spiram_oct")])
        cat = self.catalog(net)
        entry = fd.find_variant("mp-s3-octal", catalog=cat)
        with self.assertRaisesRegex(RuntimeError, "but has no such file"):
            fd.pick_download(entry, fetch=net, preview=True)

    def drafts_ahead_of_a_published_set(self):
        """The list as GitHub gives it to a token holder: every draft, then the published sets."""
        drafts = [
            release(f"firmware-2026.12.26.{n}", draft=True, created=f"2026-12-26T{n:02d}:00:00Z")
            for n in range(11, 0, -1)
        ]
        return Network(drafts + [release("firmware-2026.12.27", created="2026-12-27T01:57:00Z")])

    def test_a_published_set_newer_than_many_drafts_is_still_found(self):
        net = self.drafts_ahead_of_a_published_set()
        with mock.patch.dict("os.environ", {"GH_TOKEN": "t"}):
            newest = self.pick("mp-s3-octal", net, version="2026.12.27")
            named = self.pick("mp-s3-octal", net, version="2026.12.26.9", preview=True)
        self.assertIn("firmware-2026.12.27", newest["url"])
        self.assertEqual(named["version"], "firmware-2026.12.26.9")

    def test_the_release_list_is_read_page_by_page_until_a_short_page(self):
        pages = {
            1: [release("firmware-a", created="2026-01-02T00:00:00Z"), release("v1", manifest=False)],
            2: [release("firmware-b", created="2026-01-03T00:00:00Z")],
        }
        seen = []

        def net(url, timeout=30.0):
            if "/releases?" in url:
                seen.append(url)
                return json.dumps(pages[int(url.rsplit("page=", 1)[1])])
            return Network(pages[1] + pages[2])(url, timeout)

        with mock.patch.object(fd, "RELEASE_PAGE_SIZE", 2):
            tags = [r["tag_name"] for r in fd.OmnipythonBuilds()._releases(net, False)]
        self.assertEqual(tags, ["firmware-b", "firmware-a"])
        self.assertEqual(len(seen), 2)

    def test_a_draft_is_reached_through_the_api(self):
        net = Network([release("staged-x", draft=True)])
        got = self.pick("mp-s3-octal", net, preview=True)
        self.assertTrue(got["url"].startswith("https://api.github.com/repos/"), got["url"])
        self.assertTrue(got["name"].endswith(".bin"))


class FakeResponse:
    def __init__(self, body: bytes):
        self.body = body
        self.headers = {"Content-Length": str(len(body))}

    def read(self, n: int) -> bytes:
        chunk, self.body = self.body[:n], self.body[n:]
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class DownloadTests(Isolated):
    def test_a_micropython_board_and_variant_pick_the_exact_build(self):
        version = "0.10.0rc3"
        builds = [
            {"id": ident, "chip": "esp32s31", "board": "ESP32_GENERIC_S31", "variant": variant,
             "files": [{"role": "flash", "name": f"omnipython-{version}-esp32_generic_s31-{variant.lower()}.bin"}]}
            for ident, variant in (("mp-s31-box", "LCD_4_3C"), ("mp-s31-zero", "ZERO"))
        ]
        with mock.patch.dict(MANIFEST, version=version, builds=builds + MANIFEST["builds"]), \
                mock.patch.object(fd, "_open", return_value=FakeResponse(b"image")) as op:
            net = Network([release("firmware-" + version)])
            out = fd.download_board("ESP32_GENERIC_S31", mp_variant="ZERO", version=version,
                                    source="omnipython", fetch=net)
            self.assertEqual(out["board"], "mp-s31-zero")
            self.assertEqual(Path(out["artifact"]).name, f"omnipython-{version}-esp32_generic_s31-zero.bin")

            listed = fd.list_board("ESP32_GENERIC_S31", mp_variant="zero", source="omnipython", fetch=net)
            self.assertEqual(listed["board"], "mp-s31-zero")
            self.assertEqual(listed["downloads"][0]["name"], Path(out["artifact"]).name)

            op.reset_mock()
            with self.assertRaisesRegex(RuntimeError, r"ESP32_GENERIC_S31.*ZER0.*not in release firmware-0.10.0rc3"):
                fd.download_board("ESP32_GENERIC_S31", mp_variant="ZER0", version=version,
                                  source="omnipython", fetch=net)
            with self.assertRaisesRegex(RuntimeError, r"ESP32_GENERIC_S31 --variant ZER0.*Closest catalog names: mp-s31-zero,") as error:
                fd.download_board("ESP32_GENERIC_S31", mp_variant="ZER0", source="omnipython", fetch=net)
            suggestions = str(error.exception).split("Closest catalog names: ")[1].split(".")[0]
            self.assertEqual(len(suggestions.split(", ")), 5)
            op.assert_not_called()

            cat = self.catalog(net)
            zero = fd.find_board("mp-s31-zero", catalog=cat)
            cat.append({**zero, "board": "mp-another-s31-zero"})
            with self.assertRaisesRegex(RuntimeError, r"names 2 boards: .*mp-another-s31-zero.*mp-s31-zero"):
                fd.download_board("ESP32_GENERIC_S31", mp_variant="ZERO", source="omnipython",
                                  catalog=cat, fetch=net)
            op.assert_not_called()

    def test_release_image_names_download_the_catalog_board(self):
        version = "0.10.0rc1"
        prefix = f"omnipython-{version}-"
        short = "waveshare_esp32_s3_touch_lcd_7"
        mp = "mp-waveshare_esp32s3_touch_lcd_7"
        cp = "cp-waveshare_esp32s3_touch_lcd_7"
        sha = hashlib.sha256(b"image").hexdigest()
        builds = [
            {"id": ident, "chip": "esp32s3", "files": [
                {"role": "flash", "name": prefix + name + ".bin", "sha256": sha}
            ]}
            for ident, name in (("mp-s3-lcd7", short), ("cp-s3-lcd7", cp))
        ]
        with mock.patch.dict(MANIFEST, version=version, builds=builds), \
                mock.patch.object(fd, "_open", return_value=FakeResponse(b"image")):
            net = Network([release("firmware-" + version)])
            for name in (short, mp, mp + ".bin", prefix + short, prefix + short + ".bin", prefix + mp, prefix + mp + ".bin"):
                with self.subTest(name=name):
                    out = fd.download_board(name, version=version, source="omnipython", fetch=net)
                    self.assertEqual(out["board"], "mp-s3-lcd7")
                    self.assertEqual(Path(out["artifact"]).name, prefix + short + ".bin")
            cat = self.catalog(net)
            self.assertEqual(fd.resolve_board(prefix + cp, cat)["board"], "cp-s3-lcd7")
            self.assertIsNone(fd.resolve_board(mp, cat, interpreter="circuitpython"))

    def test_a_named_old_release_selects_its_own_board_and_offset(self):
        version = "firmware-0.10.0rc1"
        old = release(version)
        recent = [release(f"firmware-0.10.0rc{i}") for i in range(13, 1, -1)]
        net = Network([*recent, old])
        builds = [{**b, "flash_offset": "0x2000"} for b in MANIFEST["builds"]]
        for build in builds:
            build["files"] = [{**f, "sha256": hashlib.sha256(b"image").hexdigest()} for f in build["files"]]
        with mock.patch.dict(MANIFEST, builds=builds), mock.patch.object(
            fd, "_open", return_value=FakeResponse(b"image")
        ):
            out = fd.download_board("mp-s3-octal", version="0.10.0rc1", fetch=net)
        self.assertEqual(out["version"], version)
        self.assertEqual(out["flashOffset"], "0x2000")
        self.assertIn(f"/{version}/", out["url"])
        self.assertNotIn(API, net.urls)

    def run_download(self, body: bytes, sha: str, **kw):
        manifest = json.loads(json.dumps(MANIFEST))
        for b in manifest["builds"]:
            if b["id"] == "mp-s3-octal":
                for f in b["files"]:
                    if f["role"] == "flash":
                        f["sha256"] = sha
        rels = [release("staged-x", draft=True)]

        def fetch(url, timeout=30.0):
            if url == API:
                return json.dumps(rels)
            return json.dumps(manifest)

        with mock.patch.object(fd, "_open", return_value=FakeResponse(body)) as op:
            out = fd.download_board("mp-s3-octal", preview=True, source="omnipython", fetch=fetch, **kw)
        return out, op

    def test_a_download_is_checked_and_named_after_the_file_not_the_asset_id(self):
        body = b"image"
        out, op = self.run_download(body, hashlib.sha256(body).hexdigest())
        self.assertTrue(Path(out["artifact"]).name.startswith("omnipython-mp-esp32_generic_s3-spiram_oct-"))
        self.assertEqual(out["sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(out["flashOffset"], "0x0")
        self.assertEqual(out["catalogSource"], "omnipython-builds")

    def test_a_wrong_checksum_is_an_error_and_leaves_no_file(self):
        with self.assertRaisesRegex(RuntimeError, "release lists"):
            self.run_download(b"image", "0" * 64)
        self.assertEqual(list((fd.cache_root() / "files").iterdir()), [])

    def test_a_cached_copy_with_the_wrong_checksum_says_how_to_fix_it(self):
        body = b"image"
        self.run_download(body, hashlib.sha256(body).hexdigest())
        # The release's manifest is cached for an hour; a changed checksum
        # arrives with a fresh one.
        for f in (fd.cache_root() / "pages").iterdir():
            f.unlink()
        (fd.cache_root() / "index" / "omnipython-releases-anon.json").unlink()
        with self.assertRaisesRegex(RuntimeError, "--force"):
            self.run_download(b"other", "0" * 64)

    def test_the_token_goes_only_to_the_api_and_not_across_a_redirect(self):
        with mock.patch.dict("os.environ", {"GH_TOKEN": "t0ken"}):
            api = fd._request("https://api.github.com/repos/x/y/releases/assets/1")
            plain = fd._request("https://github.com/x/y/releases/download/v1/a.bin")
            self.assertEqual(api.get_header("Authorization"), "Bearer t0ken")
            self.assertEqual(api.get_header("Accept"), "application/octet-stream")
            self.assertIsNone(plain.get_header("Authorization"))
            handler = fd._DropAuthOffHost()
            new = handler.redirect_request(
                api, None, 302, "Found", {}, "https://release-assets.githubusercontent.com/a?sig=1"
            )
            self.assertIsNone(new.get_header("Authorization"))


if __name__ == "__main__":
    unittest.main()


class NightlyTests(Isolated):
    NAME = "omnipython-2026.12.27.3-esp32_generic_s31-lcd_4_3c.bin"
    BUILT = "2026-12-27T15:55:05Z"

    def setUp(self):
        super().setUp()
        self.assets = {}
        self.first = self.publish(1, b"old nightly")
        patcher = mock.patch.object(fd, "_open", side_effect=self.open_asset)
        self.open = patcher.start()
        self.addCleanup(patcher.stop)

    def publish(self, generation, data, *, expected=None, missing=False):
        def asset(asset_id, name):
            return {
                "id": asset_id, "name": name,
                "url": f"{REPO_API}/releases/assets/{asset_id}",
            }

        digest = hashlib.sha256(data).hexdigest() if expected is None else expected
        build = {"id": "mp-s31-box", "board": "ESP32_GENERIC_S31", "variant": "LCD_4_3C", "chip": "esp32s31"}
        other = {**build, "id": "mp-s31-zero", "variant": "ZERO", "files": []}
        build["files"] = [{"name": self.NAME, "sha256": digest, "role": "flash"}]
        manifest = asset(generation * 10, "nightly-firmware.json")
        image = asset(generation * 10 + 1, self.NAME)
        self.assets[manifest["url"]] = json.dumps({"built": self.BUILT, "builds": [build, other]})
        self.assets[image["url"]] = data
        self.release = {
            "id": generation, "tag_name": "nightly", "target_commitish": str(generation) * 40,
            "prerelease": True, "assets": [manifest] if missing else [manifest, image],
        }
        return image["url"]

    def fetch(self, url, timeout=30.0):
        if url == TAG_API + "nightly":
            return json.dumps(self.release)
        if url == REPO_API + "/git/ref/tags/nightly":
            return json.dumps({"object": {"sha": self.release["target_commitish"]}})
        return self.assets[url]

    def open_asset(self, req, timeout):
        return FakeResponse(self.assets[req.full_url])

    def download(self, **kw):
        return fd.download_board("ESP32_GENERIC_S31", mp_variant="LCD_4_3C", nightly=True, fetch=self.fetch, **kw)

    def test_exact_variant_and_same_filename_on_a_new_nightly(self):
        old = self.download()
        self.assertEqual((old["board"], old["variant"]), ("mp-s31-box", "LCD_4_3C"))
        self.assertEqual((old["channel"], old["built"], old["commit"]), ("nightly", self.BUILT, "1" * 40))
        self.assertEqual(fd.infer_flash_port(old["artifact"]), "esp32")
        self.assertTrue(self.download()["cached"])
        self.publish(2, b"new nightly")
        new = self.download()
        self.assertFalse(new["cached"])
        self.assertNotEqual(old["artifact"], new["artifact"])
        self.assertEqual(Path(new["artifact"]).read_bytes(), b"new nightly")

    def test_a_release_replaced_during_download_is_retried(self):
        def replace(req, timeout):
            if req.full_url == self.first:
                self.publish(2, b"new nightly")
            return self.open_asset(req, timeout)

        self.open.side_effect = replace
        out = self.download()
        self.assertEqual(out["commit"], "2" * 40)
        self.assertEqual(Path(out["artifact"]).read_bytes(), b"new nightly")

    def test_a_replaced_asset_returning_404_is_retried(self):
        def disappear(req, timeout):
            if req.full_url == self.first:
                self.publish(2, b"new nightly")
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
            return self.open_asset(req, timeout)

        self.open.side_effect = disappear
        self.assertEqual(self.download()["commit"], "2" * 40)

    def test_a_tag_moved_before_the_release_is_replaced_cannot_return_old_bytes(self):
        def fetch(url, timeout=30.0):
            if url.endswith("/git/ref/tags/nightly"):
                return json.dumps({"object": {"sha": "2" * 40}})
            return self.fetch(url, timeout)

        with self.assertRaisesRegex(RuntimeError, "nightly changed"):
            fd.download_board("mp-s31-box", nightly=True, fetch=fetch)

    def test_nightly_needs_the_exact_board_and_variant_or_filename(self):
        for board, variant in (("ESP32_GENERIC_S31", ""), ("ESP32_GENERIC_S31", "LCD_4_3"), ("mp-s31-box", "ZERO")):
            with self.subTest(board=board, variant=variant), self.assertRaisesRegex(RuntimeError, "no exact build"):
                fd.download_board(board, mp_variant=variant, nightly=True, fetch=self.fetch)
        self.open.assert_not_called()
        self.assertEqual(fd.download_board(self.NAME, nightly=True, fetch=self.fetch)["board"], "mp-s31-box")

    def test_missing_asset_or_checksum_stops_before_downloading(self):
        self.publish(1, b"payload", missing=True)
        with self.assertRaisesRegex(RuntimeError, "has no such file"):
            self.download()
        self.publish(1, b"payload", expected="")
        with self.assertRaisesRegex(RuntimeError, "no valid sha256"):
            self.download()
        self.open.assert_not_called()

    def test_bad_checksum_leaves_no_artifact(self):
        self.publish(1, b"payload", expected="0" * 64)
        with self.assertRaisesRegex(RuntimeError, "has sha256"):
            self.download()
        self.assertEqual(list(fd.CACHE_ROOT.rglob("*.bin")), [])

    def test_conflicting_options_fail_before_network_io(self):
        fetch = mock.Mock()
        for flags, error in (
            ({"preview": True, "nightly": True}, "cannot be combined"),
            ({"version": "firmware-2026.12.28", "nightly": True}, "cannot be combined"),
            ({"source": "micropython", "nightly": True}, "requires --source omnipython"),
            ({"version": "nightly"}, "use --nightly"),
        ):
            with self.subTest(flags=flags), self.assertRaisesRegex(ValueError, error):
                fd.download_board("mp-s31-box", fetch=fetch, **flags)
        fetch.assert_not_called()

class BoardNameTests(Isolated):
    """--board takes a board's name as well as a build id."""

    def setUp(self):
        super().setUp()
        self.cat = self.catalog(Network([release("v0.8.0")]))

    def test_a_board_listed_in_a_label_finds_its_build(self):
        self.assertEqual(fd.resolve_board("T-HMI", self.cat)["board"], "mp-s3-octal")
        self.assertEqual(fd.resolve_board("thmi", self.cat)["board"], "mp-s3-octal")

    def test_each_side_of_an_and_is_a_name(self):
        self.assertEqual(fd.resolve_board("ESP32-P4-WIFI6-DEV-KIT", self.cat)["board"], "mp-p4-devkit")

    def test_the_build_id_still_works(self):
        self.assertEqual(fd.resolve_board("MP-S3-OCTAL", self.cat)["board"], "mp-s3-octal")

    def test_a_staged_image_name_is_also_a_board_name(self):
        name = "omnipython-mp-esp32_generic_s3-spiram_oct-staged-plan-close-20261115.bin"
        self.assertEqual(fd.resolve_board(name, self.cat)["board"], "mp-s3-octal")

    def test_catalog_alias_resolves_to_the_renamed_image(self):
        legacy = "waveshare_esp32_p4_wifi6_touch_lcd_4b_pre_rev3"
        version = "2026.12.29"
        filename = f"omnipython-{version}-esp32_generic_p4-pre_rev3_c6_wifi.bin"
        panel = {
            "id": "mp-p4-panel",
            "label": "ESP32-P4-WIFI6-Touch-LCD-4B (P4 before revision 3, P4 Panel)",
            "chip": "esp32p4",
            "board": "ESP32_GENERIC_P4",
            "variant": "PRE_REV3_C6_WIFI",
            "asset_aliases": [legacy],
            "board_configs": ["esp32-p4-panel-rgb720-ft6336"],
            "files": [{"role": "flash", "name": filename}],
        }
        rel = release(f"firmware-{version}")
        rel["assets"].append({
            "name": filename,
            "browser_download_url": f"https://example.org/{filename}",
        })
        net = Network([rel])
        historical = "omnipython-2026.12.28-waveshare_esp32_p4_wifi6_touch_lcd_4b_pre_rev3.bin"
        with (
            mock.patch.object(fd.OmnipythonBuilds, "_releases", return_value=[rel]),
            mock.patch.object(
                fd.OmnipythonBuilds, "_manifest", return_value={"version": version, "builds": [panel]}
            ),
        ):
            cat = self.catalog(net)
            for name in (legacy, filename, panel["board_configs"][0], "P4 Panel"):
                with self.subTest(name=name):
                    entry = fd.resolve_board(name, cat)
                    self.assertIsNotNone(entry)
                    self.assertEqual(fd.pick_download(entry, fetch=net)["name"], filename)
            entry = fd.resolve_board(historical, cat)
            self.assertIsNotNone(entry)
            self.assertEqual(fd.pick_download(entry, fetch=net)["name"], filename)
            with self.assertRaisesRegex(RuntimeError, r"version 2026[.]12[.]28 not found"):
                fd.pick_download(entry, version="2026.12.28", fetch=net)

    def test_a_name_that_fits_several_builds_is_an_error_listing_them(self):
        cat = self.cat + [{**self.cat[0], "board": "cp-s3-octal", "interpreter": "circuitpython",
                           "title": next(b for b in self.cat if b["board"] == "mp-s3-octal")["title"],
                           "model": next(b for b in self.cat if b["board"] == "mp-s3-octal")["title"]}]
        with self.assertRaisesRegex(RuntimeError, r"names 2 boards: (?=.*CircuitPython \(cp-s3-octal\))(?=.*MicroPython \(mp-s3-octal\))"):
            fd.resolve_board("T-HMI", cat)
        self.assertEqual(fd.resolve_board("T-HMI", cat, interpreter="circuitpython")["board"], "cp-s3-octal")

    def test_part_of_a_title_matches_when_no_name_does(self):
        self.assertEqual(fd.resolve_board("Display Shield", self.cat)["board"], "mp-giga-shield")

    def test_no_match_is_none(self):
        self.assertIsNone(fd.resolve_board("ESP32_GENERIC_S3", self.cat))

    def test_download_list_takes_a_name(self):
        out = fd.list_board("Feather RP2040", catalog=self.cat, source="omnipython",
                            fetch=Network([release("v0.8.0")]))
        self.assertEqual(out["board"], "cp-feather-rp2040")
        self.assertEqual(out["interpreter"], "circuitpython")


class RunningBoardTests(Isolated):
    def test_a_micropython_build_string_finds_its_board(self):
        cat = self.catalog(Network([release("v0.8.0")]))
        build = next(b for b in cat if b["board"] == "mp-s3-octal")
        found = fd.match_running(cat, build=f"{build['build_board']}-{build['build_variant']}")
        self.assertEqual([b["board"] for b in found], ["mp-s3-octal"])

    def test_nothing_running_matches_nothing(self):
        cat = self.catalog(Network([release("v0.8.0")]))
        self.assertEqual(fd.match_running(cat), [])


class DefaultSourceTests(Isolated):
    """With no ``--source``, OmniPython's releases are the catalog."""

    def both(self):
        """A fetcher serving the release list and micropython.org's board index."""
        net = Network([release("v0.8.0")])
        index = (FIXTURES / "micropython-boards-index.json").read_text("utf-8")
        calls: list[str] = []

        def fetch(url: str, timeout: float = 30.0) -> str:
            calls.append(url)
            if url == fd.MICROPYTHON_BOARD_INDEX:
                return index
            return net(url, timeout)

        return fetch, calls

    def test_no_source_reads_the_omnipython_releases(self):
        fetch, calls = self.both()
        cat = fd.load_catalog(fetch=fetch)
        self.assertEqual({b["source"] for b in cat}, {fd.OmnipythonBuilds.name})
        self.assertIn(API, calls)
        self.assertNotIn(fd.MICROPYTHON_BOARD_INDEX, calls)

    def test_no_source_lists_an_omnipython_board(self):
        fetch, _ = self.both()
        out = fd.list_board("mp-s3-octal", fetch=fetch)
        self.assertEqual(out["board"], "mp-s3-octal")
        self.assertEqual(out["catalogSource"], fd.OmnipythonBuilds.name)

    def test_every_command_line_parser_defaults_to_omnipython(self):
        from mcuctl import cli, firmware

        for parser, prefix in ((firmware.build_parser(), []), (cli.build_parser(), ["firmware"])):
            for sub in ("download-tree", "download-list", "download"):
                argv = prefix + [sub] + ([] if sub == "download-tree" else ["--board", "x"])
                self.assertEqual(parser.parse_args(argv).source, "omnipython", sub)

    def test_the_web_flasher_defaults_to_omnipython(self):
        from mcuctl import webflash

        self.assertEqual(webflash.WebFlasher._source({}), "omnipython")

    def test_a_miss_in_the_default_says_micropython_org_has_it(self):
        fetch, _ = self.both()
        fd.load_catalog(fetch=fetch, source="micropython")  # warms micropython.org's cache
        with self.assertRaisesRegex(RuntimeError, r"source omnipython.*micropython\.org lists it: add --source micropython"):
            fd.list_board("ESP32_GENERIC_S3", fetch=fetch)

    def test_a_miss_in_micropython_org_says_omnipython_has_it(self):
        fetch, _ = self.both()
        fd.load_catalog(fetch=fetch, source="omnipython")  # warms the releases' cache
        with self.assertRaisesRegex(RuntimeError, r"source micropython.*add --source omnipython"):
            fd.list_board("mp-s3-octal", fetch=fetch, source="micropython")

    def test_a_miss_with_the_other_catalog_not_cached_names_the_flag_and_fetches_nothing(self):
        fetch, calls = self.both()
        with self.assertRaisesRegex(RuntimeError, r"source omnipython.*add --source micropython"):
            fd.list_board("ESP32_GENERIC_S3", fetch=fetch)
        self.assertNotIn(fd.MICROPYTHON_BOARD_INDEX, calls)

    def test_a_name_neither_catalog_has_is_still_an_error(self):
        fetch, _ = self.both()
        fd.load_catalog(fetch=fetch, source="micropython")
        with self.assertRaises(RuntimeError) as cm:
            fd.list_board("NO_SUCH_BOARD", fetch=fetch)
        self.assertNotIn("lists it", str(cm.exception))
