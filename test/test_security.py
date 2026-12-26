#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Author: @spacemany2k38
# 2026-12-26

import hashlib
import http.server
import os
import ssl
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.commands import install, remove, update
from app.core import fetcher as fetcher_module
from app.core.errors import IntegrityError, PgetError
from app.core.fetcher import GitHubFetcher, sha256_file
from app.core import script_installer
from app.core.installer import Installer
from app.utils import paths
from app.utils.names import is_valid_name, is_valid_version

_SAVED = {}


def setUpModule():
    """Point pget at a throwaway home, so the real ~/.pget is never touched."""
    home = Path(tempfile.mkdtemp(prefix="pget-test-home-"))
    _SAVED["home"] = os.environ.get("HOME")
    _SAVED["paths"] = {
        name: getattr(paths, name)
        for name in ("PGET_ROOT", "PGET_BIN", "PGET_HELPERS", "SYSTEM_BIN")
    }
    _SAVED["scripts"] = (
        script_installer.PGET_SCRIPTS, script_installer.LEGACY_SCRIPTS,
    )
    os.environ["HOME"] = str(home)
    paths.PGET_ROOT = home / ".pget"
    paths.PGET_BIN = paths.PGET_ROOT / "bin"
    paths.PGET_HELPERS = paths.PGET_ROOT / "helpers"
    paths.SYSTEM_BIN = None
    script_installer.PGET_SCRIPTS = paths.PGET_ROOT / "script"
    script_installer.LEGACY_SCRIPTS = paths.PGET_ROOT / "scripts"
    _SAVED["tmp"] = home


def tearDownModule():
    import shutil
    for name, value in _SAVED["paths"].items():
        setattr(paths, name, value)
    script_installer.PGET_SCRIPTS, script_installer.LEGACY_SCRIPTS = _SAVED["scripts"]
    if _SAVED["home"] is None:
        os.environ.pop("HOME", None)
    else:
        os.environ["HOME"] = _SAVED["home"]
    shutil.rmtree(_SAVED["tmp"], ignore_errors=True)

PAYLOAD = b"#!/bin/sh\necho pynosaur\n"
PAYLOAD_SHA = hashlib.sha256(PAYLOAD).hexdigest()
ONE = b"#!/bin/sh\necho 0.1.0\n"
TWO = b"#!/bin/sh\necho 0.2.0\n"


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAYLOAD
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _fetcher():
    """A fetcher that never touches the network on construction."""
    with mock.patch.object(
        fetcher_module, "_build_ssl_context",
        return_value=ssl.create_default_context(),
    ):
        return GitHubFetcher()


class TestNames(unittest.TestCase):
    """Only plain names and versions may reach a URL or a path."""

    def test_plain_names_pass(self):
        for name in ("yday", "pget", "ttm2k", "my-tool", "my_tool", "A1"):
            self.assertTrue(is_valid_name(name), name)

    def test_unsafe_names_fail(self):
        bad = (
            "", ".", "..", "../python/cpython", "a/b", "a\\b", "a b", "-x",
            "a.b", "a@b", "a?x=1", "a#b", "a%2Fb", "x" * 65, None, 7,
        )
        for name in bad:
            self.assertFalse(is_valid_name(name), repr(name))

    def test_versions(self):
        for version in ("0.1.0", "v0.1.0", "1.2.0", "1.0.0-rc1"):
            self.assertTrue(is_valid_version(version), version)
        for version in ("", "..", "0.1.0/../x", "1..2", "latest", "v", None):
            self.assertFalse(is_valid_version(version), repr(version))

    def test_fetcher_refuses_unsafe_names(self):
        fetcher = _fetcher()
        with mock.patch.object(fetcher, "fetch_json") as fetch_json:
            for call in (
                fetcher.get_repo_info,
                fetcher.get_latest_release,
                fetcher.download_source,
            ):
                with self.assertRaises(PgetError):
                    call("../python/cpython")
            with self.assertRaises(PgetError):
                fetcher.get_release_by_tag("yday", "0.1.0/../../x")
            fetch_json.assert_not_called()

    def test_commands_refuse_unsafe_names(self):
        with mock.patch.object(install, "GitHubFetcher", return_value=_fetcher()):
            self.assertFalse(install.run(["../python/cpython"]))
            self.assertFalse(install.run(["yday@../../x"]))
        with mock.patch.object(update, "GitHubFetcher", return_value=_fetcher()):
            self.assertFalse(update.run(["../x"]))
        self.assertFalse(remove.run(["../helpers"]))


class TestSSL(unittest.TestCase):
    """Without certificates pget stops instead of going unverified."""

    def test_fails_closed_without_certificates(self):
        with mock.patch.object(
            fetcher_module, "_build_ssl_context", return_value=None,
        ):
            with self.assertRaises(PgetError):
                GitHubFetcher()

    def test_verified_context_by_default(self):
        fetcher = _fetcher()
        self.assertEqual(fetcher.ssl_context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(fetcher.ssl_context.check_hostname)

    def test_explicit_opt_out_still_works(self):
        fetcher = GitHubFetcher(verify_ssl=False)
        self.assertEqual(fetcher.ssl_context.verify_mode, ssl.CERT_NONE)

    def test_offline_keeps_verification(self):
        import urllib.error
        with mock.patch.object(
            fetcher_module.urllib.request, "urlopen",
            side_effect=urllib.error.URLError(OSError("no route to host")),
        ):
            ctx = fetcher_module._build_ssl_context(verify=True)
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)


class TestChecksum(unittest.TestCase):
    """A release file is installed only if it matches GitHub's SHA-256."""

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}/asset"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _release(self, digest):
        asset = {"name": "demo-0.1.0-test", "browser_download_url": self.url}
        if digest is not None:
            asset["digest"] = digest
        return {"tag_name": "v0.1.0", "assets": [asset]}

    def _download(self, digest):
        fetcher = _fetcher()
        with mock.patch.dict(os.environ, {"no_proxy": "*", "NO_PROXY": "*"}):
            return fetcher._download_release_asset(
                "demo", self._release(digest), "demo-0.1.0-test",
            )

    def test_matching_checksum_is_accepted(self):
        path = self._download("sha256:" + PAYLOAD_SHA)
        self.assertTrue(path.exists())
        self.assertEqual(sha256_file(path), PAYLOAD_SHA)
        self.assertFalse(path.with_name(path.name + ".part").exists())

    def test_uppercase_digest_is_accepted(self):
        self.assertIsNotNone(self._download("SHA256:" + PAYLOAD_SHA.upper()))

    def test_wrong_checksum_is_refused_and_deleted(self):
        with self.assertRaises(IntegrityError):
            self._download("sha256:" + "0" * 64)
        self.assertFalse(paths.get_cache_path("demo", "demo-0.1.0-test").exists())

    def test_missing_checksum_is_refused(self):
        for digest in (None, "", "md5:abc", "sha256:abc"):
            with self.assertRaises(IntegrityError):
                self._download(digest)

    def test_amd64_release_is_found_on_x86_64(self):
        fetcher = _fetcher()
        release = {
            "tag_name": "v0.1.0",
            "assets": [{
                "name": "demo-0.1.0-linux-amd64",
                "browser_download_url": self.url,
                "digest": "sha256:" + PAYLOAD_SHA,
            }],
        }
        with mock.patch.object(fetcher, "get_latest_release", return_value=release), \
                mock.patch.dict(os.environ, {"no_proxy": "*", "NO_PROXY": "*"}):
            path, tag = fetcher.download_binary("demo", "linux-x86_64")
        self.assertEqual(tag, "v0.1.0")
        self.assertEqual(path.name, "demo-0.1.0-linux-amd64")

    def test_missing_asset_is_not_an_error(self):
        fetcher = _fetcher()
        release = self._release("sha256:" + PAYLOAD_SHA)
        self.assertIsNone(
            fetcher._download_release_asset("demo", release, "other-asset"),
        )


class TestReplace(unittest.TestCase):
    """Installing over a tool swaps it in one step and leaves no leftovers."""

    def test_binary_is_replaced_in_one_step(self):
        installer = Installer()
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "first"
            second = Path(tmp) / "second"
            first.write_bytes(ONE)
            second.write_bytes(TWO)
            self.assertTrue(
                installer.install_binary(first, "demo", "0.1.0", "", "test"),
            )
            dest = paths.get_binary_path("demo")
            self.assertEqual(dest.read_bytes(), ONE)
            self.assertTrue(os.access(dest, os.X_OK))
            self.assertTrue(
                installer.install_binary(second, "demo", "0.2.0", "", "test"),
            )
            self.assertEqual(dest.read_bytes(), TWO)
            self.assertEqual(installer.get_installed_version("demo"), "0.2.0")
            leftovers = [p.name for p in dest.parent.iterdir() if p.name != "demo"]
            self.assertEqual(leftovers, [])
            self.assertTrue(installer.uninstall("demo"))

    def test_binary_that_cannot_run_is_not_installed(self):
        installer = Installer()
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good"
            broken = Path(tmp) / "broken"
            failing = Path(tmp) / "failing"
            good.write_bytes(ONE)
            broken.write_bytes(b"not a program")
            failing.write_bytes(b"#!/bin/sh\nexit 1\n")
            installer.install_binary(good, "sturdy", "0.1.0", "", "test")
            dest = paths.get_binary_path("sturdy")
            for bad in (broken, failing):
                self.assertFalse(
                    installer.install_binary(bad, "sturdy", "0.2.0", "", "test"),
                )
                self.assertEqual(dest.read_bytes(), ONE)
                self.assertEqual(installer.get_installed_version("sturdy"), "0.1.0")
            leftovers = [p.name for p in dest.parent.iterdir() if p.name != "sturdy"]
            self.assertEqual(leftovers, [])
            installer.uninstall("sturdy")

    def test_remove_takes_program_and_system_link(self):
        installer = Installer()
        with tempfile.TemporaryDirectory() as tmp:
            system_bin = Path(tmp) / "system-bin"
            system_bin.mkdir()
            source = Path(tmp) / "source"
            source.write_bytes(ONE)
            with mock.patch.object(paths, "SYSTEM_BIN", system_bin):
                installer.install_binary(source, "linked", "0.1.0", "", "test")
                link = system_bin / "linked"
                program = paths.get_binary_path("linked")
                self.assertTrue(link.is_symlink())
                self.assertTrue(program.exists())
                self.assertTrue(installer.uninstall("linked"))
                self.assertFalse(link.is_symlink())
                self.assertFalse(program.exists())
                self.assertFalse(installer.is_installed("linked"))
                self.assertFalse(installer.uninstall("linked"))

    def test_failed_download_keeps_installed_tool(self):
        installer = Installer()
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "first"
            first.write_bytes(ONE)
            installer.install_binary(first, "keepme", "0.1.0", "", "test")
        fetcher = _fetcher()
        release = {"tag_name": "v0.2.0", "assets": []}
        with mock.patch.object(update, "GitHubFetcher", return_value=fetcher), \
                mock.patch.object(install, "GitHubFetcher", return_value=fetcher), \
                mock.patch.object(fetcher, "get_latest_release", return_value=release), \
                mock.patch.object(fetcher, "get_repo_info", return_value={"html_url": "x"}), \
                mock.patch.object(fetcher, "url_exists", return_value=True), \
                mock.patch.object(fetcher, "download_app_directory", return_value=None):
            self.assertFalse(update.run(["keepme"]))
        self.assertEqual(paths.get_binary_path("keepme").read_bytes(), ONE)
        self.assertEqual(installer.get_installed_version("keepme"), "0.1.0")
        installer.uninstall("keepme")


if __name__ == '__main__':
    unittest.main()
