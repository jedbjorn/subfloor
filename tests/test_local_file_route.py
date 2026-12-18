"""`/api/local-file/<absolute path>` — the route chat links to files on disk
are rewritten to. Over a real socket through the real `dispatch_http`, signed
in. The Subfloor directory and the suffix allowlist are the tenancy gates, so
refusals are asserted on the BODY: a 404 that still carried the bytes would
pass a status-only check.

Run:
    python3 -m pytest tests/test_local_file_route.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest import mock
from urllib.parse import quote

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

from test_ui_freshness import ServedAssetTestCase, server

CANARY = "CANARY-NOT-A-SERVED-TYPE\n"


class LocalFileRouteTest(ServedAssetTestCase):

    def setUp(self):
        super().setUp()
        # The fixture's temp dir stands in for the directory Subfloor runs
        # from; `outside` is a sibling of it.
        base = Path(self.tmp.name)
        self.root = base / "subfloor"
        self.files = self.root / "my shots"
        self.files.mkdir(parents=True)
        self.outside = base / "elsewhere"
        self.outside.mkdir()
        patch = mock.patch.object(server, "REPO_ROOT", self.root)
        patch.start()
        self.addCleanup(patch.stop)

    def url(self, path: Path) -> str:
        return "/api/local-file" + quote(str(path))

    def test_a_page_is_served_with_scripts_blocked(self):
        page = self.files / "report.html"
        page.write_text("<h1>report</h1>")
        status, headers, body = self.get(self.url(page))
        self.assertEqual(status, 200)
        self.assertEqual(body, b"<h1>report</h1>")
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.assertIn("script-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def test_media_round_trips_byte_identical(self):
        data = bytes(range(256)) * 4
        for name, ctype in (("a.png", "image/png"), ("b.MP4", "video/mp4"),
                            ("c.pdf", "application/pdf")):
            with self.subTest(name=name):
                (self.files / name).write_bytes(data)
                status, headers, body = self.get(self.url(self.files / name))
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], ctype)
                self.assertEqual(body, data)

    def test_types_off_the_allowlist_are_refused(self):
        for name in ("id_ed25519", "creds.json", "notes.txt", "x.js"):
            with self.subTest(name=name):
                (self.files / name).write_text(CANARY)
                status, _, body = self.get(self.url(self.files / name))
                self.assertEqual(status, 404)
                self.assertNotIn(b"CANARY", body)

    def test_a_symlink_is_judged_by_its_target(self):
        key = self.files / "id_ed25519"
        key.write_text(CANARY)
        (self.files / "innocent.png").symlink_to(key)
        status, _, body = self.get(self.url(self.files / "innocent.png"))
        self.assertEqual(status, 404)
        self.assertNotIn(b"CANARY", body)

    def test_directories_and_missing_files_are_misses(self):
        (self.files / "dir.html").mkdir()
        for path in (self.files / "dir.html", self.files / "gone.png"):
            with self.subTest(path=path):
                status, _, _ = self.get(self.url(path))
                self.assertEqual(status, 404)

    def test_an_oversize_file_is_refused(self):
        (self.files / "big.mp4").write_bytes(b"0123456789")
        with mock.patch.object(server, "_LOCAL_FILE_MAX_BYTES", 5):
            status, _, body = self.get(self.url(self.files / "big.mp4"))
        self.assertEqual(status, 404)
        self.assertNotIn(b"0123", body)

    def test_a_cross_origin_request_is_refused_by_the_gate(self):
        page = self.files / "report.html"
        page.write_text("<h1>report</h1>")
        status, _, body = self.get(self.url(page),
                                   headers={"Sec-Fetch-Site": "cross-site"})
        self.assertNotEqual(status, 200)
        self.assertNotIn(b"report", body)

    def test_it_needs_a_session(self):
        page = self.files / "report.html"
        page.write_text("<h1>report</h1>")
        status, _, body = self.get(self.url(page), headers={"Cookie": ""})
        self.assertNotEqual(status, 200)
        self.assertNotIn(b"report", body)

    def test_a_file_outside_the_subfloor_directory_is_refused(self):
        page = self.outside / "report.html"
        page.write_text(CANARY)
        for path in (self.url(page),
                     self.url(self.files) + "/../../elsewhere/report.html",
                     self.url(self.files) + "/%2e%2e/%2e%2e/elsewhere/report.html"):
            with self.subTest(path=path):
                status, _, body = self.get(path)
                self.assertEqual(status, 404)
                self.assertNotIn(b"CANARY", body)

    def test_a_sibling_whose_name_extends_the_root_is_outside(self):
        twin = Path(str(self.root) + "-twin")
        twin.mkdir()
        (twin / "a.png").write_text(CANARY)
        status, _, body = self.get(self.url(twin / "a.png"))
        self.assertEqual(status, 404)
        self.assertNotIn(b"CANARY", body)

    def test_a_symlink_out_of_the_subfloor_directory_is_refused(self):
        (self.outside / "shot.png").write_text(CANARY)
        (self.files / "shot.png").symlink_to(self.outside / "shot.png")
        status, _, body = self.get(self.url(self.files / "shot.png"))
        self.assertEqual(status, 404)
        self.assertNotIn(b"CANARY", body)

    # -- check and read are about the same file ------------------------------

    def test_a_directory_swapped_for_a_symlink_after_the_check_is_refused(self):
        """The race: the path is resolved and found inside the root, then a
        directory on it is replaced by a symlink out before the read. Stand
        in for the swap by having resolution see the pre-swap tree."""
        (self.outside / "report.html").write_text(CANARY)
        (self.root / "swapped").symlink_to(self.outside)
        real = os.path.realpath
        pre_swap = str(self.root / "swapped" / "report.html")

        def stale(p):
            return pre_swap if os.fspath(p) == pre_swap else real(p)

        with mock.patch.object(server.os.path, "realpath", side_effect=stale):
            data, reason = server._read_local_file(pre_swap)
        self.assertIsNone(data)
        self.assertNotIn("CANARY", reason)

    def test_a_file_that_grows_past_the_cap_after_the_check_is_refused(self):
        (self.files / "rec.mp4").write_bytes(b"0123456789")
        real = os.fstat

        def small(fd):
            st = list(real(fd))
            st[6] = 1  # st_size as it was when checked
            return os.stat_result(st)

        with mock.patch.object(server, "_LOCAL_FILE_MAX_BYTES", 5), \
                mock.patch.object(server.os, "fstat", side_effect=small):
            data, reason = server._read_local_file(str(self.files / "rec.mp4"))
        self.assertIsNone(data)
        self.assertEqual(reason, "file larger than 256 MiB")

    def test_a_fifo_is_refused_without_blocking(self):
        os.mkfifo(self.files / "pipe.mp4")
        data, _ = server._read_local_file(str(self.files / "pipe.mp4"))
        self.assertIsNone(data)
