"""End-to-end image replacement against a local HTTP server and a fake stick directory."""

import functools
import hashlib
import http.server
import os
import shutil
import tempfile
import threading
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

from ventoyupdate import updater, util
from ventoyupdate.providers import LocalImage, Release
from ventoyupdate.updater import UpdateOptions, update_image, update_ventoy_json

NEW = os.urandom(3 * 1024 * 1024 + 123)
OLD = os.urandom(2 * 1024 * 1024)
SHA = hashlib.sha256(NEW).hexdigest()


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


class UpdaterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.www = Path(tempfile.mkdtemp())
        (cls.www / "distro-2.0.iso").write_bytes(NEW)
        (cls.www / "SHA256SUMS").write_text(f"{SHA}  distro-2.0.iso\n")
        handler = functools.partial(Quiet, directory=str(cls.www))
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}/"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        shutil.rmtree(cls.www, ignore_errors=True)

    def setUp(self):
        self.stick = Path(tempfile.mkdtemp())
        self.cache = Path(tempfile.mkdtemp())
        (self.stick / "ISO").mkdir()
        (self.stick / "ISO" / "distro-1.0.iso").write_bytes(OLD)
        (self.stick / "ventoy").mkdir()
        (self.stick / "ventoy" / "ventoy.json").write_text(
            '{\n  "persistence": [ { "image": "/ISO/distro-1.0.iso", "backend": "/p.dat" } ],\n'
            '  "menu_alias": [ { "image": "/ISO/distro-1.0.iso.bak", "alias": "keep me" } ]\n}\n')
        self.img = LocalImage(path=str(self.stick / "ISO" / "distro-1.0.iso"), relpath="ISO/distro-1.0.iso",
                              size=len(OLD), filename="distro-1.0.iso", version="1.0")
        p = mock.patch.object(updater, "download_dir", return_value=self.cache)
        p.start()
        self.addCleanup(p.stop)
        util.clear_http_cache()

    def tearDown(self):
        shutil.rmtree(self.stick, ignore_errors=True)
        shutil.rmtree(self.cache, ignore_errors=True)

    def rel(self, sums="SHA256SUMS", sha=None):
        return Release("distro-2.0.iso", self.base + "distro-2.0.iso", "2.0",
                       sums_url=self.base + sums if sums else None, sha256=sha)

    def test_replace_and_fix_json(self):
        logs = []
        new = update_image(str(self.stick), self.img, self.rel(), UpdateOptions(), log=logs.append)
        self.assertEqual(Path(new).read_bytes(), NEW)
        self.assertFalse((self.stick / "ISO" / "distro-1.0.iso").exists())
        js = (self.stick / "ventoy" / "ventoy.json").read_text()
        self.assertIn('"/ISO/distro-2.0.iso"', js)
        self.assertIn('"/ISO/distro-1.0.iso.bak"', js)        # only exact paths are rewritten
        self.assertTrue((self.stick / "ventoy" / "ventoy.json.bak").exists())
        self.assertEqual(list(self.cache.iterdir()), [])      # download cache cleaned up
        self.assertFalse(any(p.name.endswith(".part") for p in self.stick.rglob("*")))

    def test_keep_old(self):
        update_image(str(self.stick), self.img, self.rel(), UpdateOptions(delete_old=False, keep_downloads=True),
                     log=lambda _: None)
        self.assertTrue((self.stick / "ISO" / "distro-1.0.iso").exists())
        self.assertTrue((self.stick / "ISO" / "distro-2.0.iso").exists())
        self.assertIn("distro-1.0.iso", (self.stick / "ventoy" / "ventoy.json").read_text())
        self.assertTrue((self.cache / "distro-2.0.iso").exists())

    def test_checksum_mismatch_leaves_stick_untouched(self):
        with self.assertRaises(RuntimeError):
            update_image(str(self.stick), self.img, self.rel(sums=None, sha="0" * 64), UpdateOptions(),
                         log=lambda _: None)
        self.assertEqual((self.stick / "ISO" / "distro-1.0.iso").read_bytes(), OLD)
        self.assertFalse((self.stick / "ISO" / "distro-2.0.iso").exists())
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_low_space_deletes_old_first(self):
        Usage = namedtuple("Usage", "total used free")
        tight = Usage(10**9, 0, len(NEW) - len(OLD) + updater.SPACE_MARGIN + 1024)
        logs = []
        with mock.patch.object(updater.shutil, "disk_usage", return_value=tight):
            update_image(str(self.stick), self.img, self.rel(), UpdateOptions(), log=logs.append)
        self.assertTrue(any("deleting distro-1.0.iso before copying" in l for l in logs))
        self.assertEqual((self.stick / "ISO" / "distro-2.0.iso").read_bytes(), NEW)

    def test_no_space_at_all(self):
        Usage = namedtuple("Usage", "total used free")
        with mock.patch.object(updater.shutil, "disk_usage", return_value=Usage(10**9, 0, 1024)):
            with self.assertRaises(RuntimeError):
                update_image(str(self.stick), self.img, self.rel(), UpdateOptions(), log=lambda _: None)
        self.assertEqual((self.stick / "ISO" / "distro-1.0.iso").read_bytes(), OLD)

    def test_resume_partial_download(self):
        (self.cache / "distro-2.0.iso.part").write_bytes(NEW[:1000000])
        update_image(str(self.stick), self.img, self.rel(), UpdateOptions(), log=lambda _: None)
        self.assertEqual((self.stick / "ISO" / "distro-2.0.iso").read_bytes(), NEW)

    def test_ventoy_json_bom_preserved(self):
        p = self.stick / "ventoy" / "ventoy.json"
        p.write_bytes(b'\xef\xbb\xbf{"image": "/ISO/distro-1.0.iso"}')
        self.assertEqual(update_ventoy_json(str(self.stick), "ISO/distro-1.0.iso", "ISO/distro-2.0.iso"), 1)
        self.assertEqual(p.read_bytes(), b'\xef\xbb\xbf{"image": "/ISO/distro-2.0.iso"}')


if __name__ == "__main__":
    unittest.main()
