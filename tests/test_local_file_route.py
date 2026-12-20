"""`/api/local-file/<absolute path>` — the route chat links to files on disk
are rewritten to. Over a real socket through the real `dispatch_http`, signed
in. The Subfloor directory and the suffix allowlist are the tenancy gates, so
refusals are asserted on the BODY: a 404 that still carried the bytes would
pass a status-only check.

Run:
    python3 -m pytest tests/test_local_file_route.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from unittest import mock
from urllib.parse import quote

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

from test_ui_freshness import ENGINE, ServedAssetTestCase, server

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


class ProjectSharedMissTest(ServedAssetTestCase):
    """A chat's relative `shared/x.html` resolves into its OWN worktree. When
    that file is missing and the project handoff folder (`REPO_ROOT/shared`)
    has one by the same name, the 404 names it as a separate link — never a
    substitute, never without the marker, never past a gate."""

    def setUp(self):
        super().setUp()
        base = Path(self.tmp.name)
        self.root = base / "subfloor"
        self.project = self.root / "shared"
        self.worktree = self.root / ".sc-worktrees" / "dev"
        (self.worktree / "shared").mkdir(parents=True)
        self.project.mkdir()
        (self.worktree / "shared" / "both.html").write_text("WORKTREE COPY")
        (self.project / "both.html").write_text("PROJECT COPY")
        (self.project / "root only.html").write_text("PROJECT ONLY")
        self.outside = base / "elsewhere"
        self.outside.mkdir()
        patch = mock.patch.object(server, "REPO_ROOT", self.root)
        patch.start()
        self.addCleanup(patch.stop)

    def marked(self, path: Path, relative: str) -> str:
        return "/api/local-file" + quote(str(path)) + "?shared=" + quote(relative, safe="")

    def test_the_worktree_copy_wins(self):
        status, _, body = self.get(
            self.marked(self.worktree / "shared" / "both.html", "both.html"))
        self.assertEqual(status, 200)
        self.assertEqual(body, b"WORKTREE COPY")

    def test_a_miss_names_the_project_copy_without_serving_it(self):
        miss = self.worktree / "shared" / "root only.html"
        status, headers, body = self.get(self.marked(miss, "root only.html"))
        self.assertEqual(status, 404)
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.assertIn("script-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        page = body.decode()
        self.assertIn("Not in this chat's worktree", page)
        self.assertIn(f"No such file: <code>{miss}</code>", page)
        alternate = "/api/local-file" + quote(str(self.project / "root only.html"))
        self.assertIn(f'href="{alternate}"', page)
        self.assertNotIn("PROJECT ONLY", page)
        # Following it goes through the gates again and serves that copy.
        status, _, body = self.get(alternate)
        self.assertEqual(status, 200)
        self.assertEqual(body, b"PROJECT ONLY")

    def test_the_path_is_escaped_on_the_miss_page(self):
        name = '<img src=x onerror="a">.html'
        (self.project / name).write_text("PROJECT")
        status, _, body = self.get(self.marked(self.worktree / "shared" / name, name))
        self.assertEqual(status, 404)
        self.assertNotIn(b"<img", body)
        self.assertIn(b"&lt;img src=x onerror=&quot;a&quot;&gt;.html", body)

    def test_no_offer_without_every_condition(self):
        wt = self.worktree / "shared"
        (self.outside / "shared").mkdir()
        (self.outside / "shared" / "x.html").write_text(CANARY)
        (self.outside / "leak.html").write_text(CANARY)
        (self.project / "link.html").symlink_to(self.outside / "leak.html")
        (self.project / "dir.html").mkdir()
        (self.project / "key.txt").write_text(CANARY)
        cases = {
            # an exact link stays exact: no marker, no offer
            "unmarked": "/api/local-file" + quote(str(wt / "root only.html")),
            "no project copy": self.marked(wt / "nowhere.html", "nowhere.html"),
            "marker names another file": self.marked(wt / "root only.html", "both.html"),
            "dot-dot marker": self.marked(wt / "x.html", "../shared/root only.html"),
            "the project copy itself": self.marked(self.project / "gone.html", "gone.html"),
            "outside the directory": self.marked(self.outside / "shared" / "y.html", "y.html"),
            "symlink out": self.marked(wt / "link.html", "link.html"),
            "a directory": self.marked(wt / "dir.html", "dir.html"),
            "two markers": self.marked(wt / "root only.html", "root only.html")
                           + "&shared=root%20only.html",
            "not a served type": "/api/local-file" + quote(str(wt / "key.txt"))
                                 + "?shared=key.txt",
        }
        for label, url in cases.items():
            with self.subTest(case=label):
                status, headers, body = self.get(url)
                self.assertEqual(status, 404)
                self.assertEqual(headers["Content-Type"], "text/plain")
                self.assertNotIn(b"project shared", body)
                self.assertNotIn(b"CANARY", body)


class RelativeFileDispatchTest(ServedAssetTestCase):
    """`/api/conversations/{id}/file?relative=` over a real socket through
    the production `dispatch_http` and session gate: the signed-in owner's
    relative link is resolved against the stored worktree and redirected to
    `/api/local-file/`, whose gates then decide; nobody else gets a
    redirect, and no refusal names a path."""

    OWN = "cv_" + "3" * 32
    FOREIGN = "cv_" + "4" * 32

    def setUp(self):
        super().setUp()
        base = Path(self.tmp.name)
        self.root = base / "subfloor"
        self.worktree = self.root / ".sc-worktrees" / "dev"
        (self.worktree / "shared" / "Team Review").mkdir(parents=True)
        (self.root / "shared").mkdir()
        self.report = self.worktree / "shared" / "Team Review" / "Team Review.html"
        self.report.write_text("WORKTREE REPORT")
        (self.root / "shared" / "root only.html").write_text("PROJECT ONLY")
        db = base / "shell.db"
        con = sqlite3.connect(db)
        con.executescript((ENGINE / "schema.sql").read_text())
        for migration in sorted((ENGINE / "migrations").glob("*.sql")):
            con.executescript(migration.read_text())
        con.execute("INSERT INTO users (user_id,username,is_active) "
                    "VALUES (1,'operator',1),(2,'other',1)")
        con.execute(
            "INSERT INTO shells (shell_id,display_name,shortname,flavor,system_prompt,"
            "user_id,api_key) VALUES (1,'Dev','dev','dev','p',1,'shell-token'),"
            "(2,'Other','other','dev','p',2,'other-token')")
        for number, (conversation_id, shell_id, owner, worktree) in enumerate((
                (self.OWN, 1, 1, self.worktree),
                (self.FOREIGN, 2, 2, self.root / ".sc-worktrees" / "other"))):
            con.execute(
                "INSERT INTO conversations (conversation_id,shell_id,owner_user_id,"
                "harness,effort,worktree,state,title,starred,creation_idempotency_key,"
                "creation_request_hash,created_at,last_activity_at,closed_at) "
                "VALUES (?,?,?,'codex','high',?,'closed','F',0,?,?,"
                "'2026-12-20 10:00:00','2026-12-20 10:00:00','2026-12-20 10:00:00')",
                (conversation_id, shell_id, owner, str(worktree), f"k{number}", f"h{number}"))
        con.commit()
        con.close()
        for target, name, value in ((server, "REPO_ROOT", self.root),
                                    (server.conversation_routes, "DB_PATH", db)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def file(self, conversation_id: str, relative: str) -> str:
        return (f"/api/conversations/{conversation_id}/file?relative="
                + quote(relative, safe=""))

    def test_the_owner_is_redirected_to_the_gated_file_route(self):
        status, headers, body = self.get(
            self.file(self.OWN, "shared/Team Review/Team Review.html"))
        self.assertEqual(status, 302)
        self.assertEqual(body, b"")
        location = headers["Location"]
        self.assertEqual(location, "/api/local-file" + quote(str(self.report))
                         + "?shared=" + quote("Team Review/Team Review.html", safe=""))
        status, _, body = self.get(location)
        self.assertEqual((status, body), (200, b"WORKTREE REPORT"))
        # A project-only report misses in the worktree; the miss page names
        # the project copy, which then opens.
        status, headers, _ = self.get(self.file(self.OWN, "shared/root only.html"))
        status, _, page = self.get(headers["Location"])
        self.assertEqual(status, 404)
        alternate = "/api/local-file" + quote(str(self.root / "shared" / "root only.html"))
        self.assertIn(f'href="{alternate}"'.encode(), page)
        self.assertEqual(self.get(alternate)[2], b"PROJECT ONLY")

    def test_nobody_else_gets_a_redirect_and_no_refusal_names_a_path(self):
        cases = {
            "foreign chat": (self.file(self.FOREIGN, "shared/a.html"), {}),
            "missing chat": (self.file("cv_" + "9" * 32, "shared/a.html"), {}),
            "signed out": (self.file(self.OWN, "shared/a.html"), {"Cookie": ""}),
            "bearer": (self.file(self.OWN, "shared/a.html"),
                       {"Authorization": "Bearer shell-token"}),
            "cross-site": (self.file(self.OWN, "shared/a.html"),
                           {"Sec-Fetch-Site": "cross-site"}),
            "traversal": (self.file(self.OWN, "../../shared/root only.html"), {}),
            "absolute": (self.file(self.OWN, str(self.report)), {}),
        }
        for label, (path, headers) in cases.items():
            with self.subTest(case=label):
                status, response_headers, body = self.get(path, headers=headers)
                self.assertGreaterEqual(status, 400)
                self.assertNotIn("Location", response_headers)
                self.assertNotIn(str(self.root).encode(), body)
        _, _, foreign = self.get(self.file(self.FOREIGN, "shared/a.html"))
        _, _, missing = self.get(self.file("cv_" + "9" * 32, "shared/a.html"))
        self.assertEqual(json.loads(foreign), json.loads(missing))
