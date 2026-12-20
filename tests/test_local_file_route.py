"""`/api/local-file/<absolute path>` — the route chat links to files on disk
are rewritten to. Over a real socket through the real `dispatch_http`, signed
in. The Subfloor directory and the suffix allowlist are the tenancy gates, so
refusals are asserted on the BODY: a 404 that still carried the bytes would
pass a status-only check.

Run:
    python3 -m pytest tests/test_local_file_route.py
"""
from __future__ import annotations

import errno
import json
import os
import sqlite3
import stat
import sys
import tempfile
import unittest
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


class ConversationFileTest(ServedAssetTestCase):
    """`/api/conversations/{id}/file/<relative path>` over a real socket
    through the production `dispatch_http` and session gate. A chat's
    relative link is served from that conversation's OWN worktree: the owner
    check runs on every request, including a page's sibling assets, and the
    gated open is confined to the worktree, so a symlink cannot reach a
    sibling checkout, the project or anything outside. A true miss under
    `shared/` names a valid project copy as a separate link; nothing is ever
    substituted, and no refusal names a path."""

    OWN = "cv_" + "3" * 32
    FOREIGN = "cv_" + "4" * 32
    ROOT_CHAT = "cv_" + "5" * 32

    def setUp(self):
        super().setUp()
        base = Path(self.tmp.name)
        self.root = base / "subfloor"
        self.project = self.root / "shared"
        self.worktree = self.root / ".sc-worktrees" / "dev"
        self.sibling = self.root / ".sc-worktrees" / "other"
        self.outside = base / "elsewhere"
        self.team = self.worktree / "shared" / "Team Review"
        for folder in (self.team, self.sibling / "shared", self.project, self.outside):
            folder.mkdir(parents=True)
        (self.team / "Team Review.html").write_text(
            '<title>Team</title><img src="shot one.png"><script>x()</script>')
        (self.team / "shot one.png").write_bytes(b"PNG-WORKTREE")
        (self.worktree / "shared" / "both.html").write_text("WORKTREE COPY")
        (self.project / "both.html").write_text("PROJECT COPY")
        (self.project / "root only.html").write_text("PROJECT ONLY")
        (self.sibling / "shared" / "report.html").write_text("FOREIGN REPORT")
        (self.outside / "leak.html").write_text(CANARY)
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
            "(2,'Other','other','dev','p',2,'other-token'),"
            "(3,'Admin','admin','admin','p',1,'admin-token')")
        for number, (conversation_id, shell_id, owner, worktree) in enumerate((
                (self.OWN, 1, 1, self.worktree),
                (self.FOREIGN, 2, 2, self.sibling),
                (self.ROOT_CHAT, 3, 1, self.root))):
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

    def file(self, relative: str, conversation_id: str = OWN) -> str:
        return (f"/api/conversations/{conversation_id}/file/"
                + "/".join(quote(part, safe="") for part in relative.split("/")))

    def assert_refused(self, response, *secrets: bytes):
        status, headers, body = response
        self.assertEqual(status, 404)
        self.assertTrue(headers["Content-Type"].startswith("text/plain"))
        self.assertNotIn(b"project shared", body)
        self.assertNotIn(str(self.root).encode(), body)
        for secret in (b"CANARY", b"FOREIGN", b"PROJECT", *secrets):
            self.assertNotIn(secret, body)

    def test_the_owner_opens_a_page_and_its_sibling_assets(self):
        status, headers, body = self.get(self.file("shared/Team Review/Team Review.html"))
        self.assertEqual(status, 200)
        self.assertIn(b"<title>Team</title>", body)
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.assertIn("script-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Cache-Control"], "no-store")
        # `<img src="shot one.png">` resolves to the same route, same checks.
        status, headers, body = self.get(self.file("shared/Team Review/shot one.png"))
        self.assertEqual((status, headers["Content-Type"], body),
                         (200, "image/png", b"PNG-WORKTREE"))

    def test_a_link_inside_the_worktree_follows_policy(self):
        (self.worktree / "reports").mkdir()
        (self.worktree / "reports" / "real.html").write_text("INTERNAL TARGET")
        (self.worktree / "shared" / "internal.html").symlink_to(
            self.worktree / "reports" / "real.html")
        (self.worktree / "shared" / "key.png").symlink_to(self.worktree / "secret.txt")
        (self.worktree / "secret.txt").write_text(CANARY)
        self.assertEqual(self.get(self.file("shared/internal.html"))[:3:2],
                         (200, b"INTERNAL TARGET"))
        # judged by its target, as for an absolute link
        self.assert_refused(self.get(self.file("shared/key.png")))

    def test_links_out_of_the_worktree_are_refused(self):
        shared = self.worktree / "shared"
        (shared / "linked.html").symlink_to(self.sibling / "shared" / "report.html")
        (shared / "sibling dir").symlink_to(self.sibling / "shared")
        (shared / "project.html").symlink_to(self.project / "both.html")
        (shared / "out.html").symlink_to(self.outside / "leak.html")
        for relative in ("shared/linked.html", "shared/sibling dir/report.html",
                         "shared/project.html", "shared/out.html"):
            with self.subTest(relative=relative):
                self.assert_refused(self.get(self.file(relative)))
        # The foreign chat's own route is already a 404 for this user.
        self.assertEqual(self.get(self.file("shared/report.html", self.FOREIGN))[0], 404)
        # Absolute links keep their project-wide gate, unchanged.
        status, _, body = self.get(
            "/api/local-file" + quote(str(self.sibling / "shared" / "report.html")))
        self.assertEqual((status, body), (200, b"FOREIGN REPORT"))

    def test_a_chat_in_the_project_root_does_not_reach_other_checkouts(self):
        """A project-root chat's relative links stay out of `.sc-worktrees/`:
        by that name (refused before resolution), through any alias, and
        after the container itself is relocated and left behind as a
        symlink. Its own files and valid internal links still open."""
        def opens(relative, body):
            self.assertEqual(self.get(self.file(relative, self.ROOT_CHAT))[:3:2], (200, body))

        def refused(relative):
            status, _, body = self.get(self.file(relative, self.ROOT_CHAT))
            self.assertIn(status, (403, 404))
            self.assertNotIn(b"FOREIGN", body)
            self.assertNotIn(str(self.root).encode(), body)

        (self.root / "docs").mkdir()
        (self.root / "docs" / "internal.html").symlink_to(self.project / "root only.html")
        (self.project / "linked.html").symlink_to(self.sibling / "shared" / "report.html")
        (self.root / "alias").symlink_to(self.root / ".sc-worktrees")
        opens("shared/root only.html", b"PROJECT ONLY")
        opens("docs/internal.html", b"PROJECT ONLY")
        cases = (".sc-worktrees/other/shared/report.html", "shared/linked.html",
                 "alias/other/shared/report.html")
        for relative in cases:
            with self.subTest(relative=relative, container="real"):
                refused(relative)
        (self.root / ".sc-worktrees").rename(self.root / "moved")
        (self.root / ".sc-worktrees").symlink_to(self.root / "moved")
        for relative in (*cases, "moved/other/shared/report.html"):
            with self.subTest(relative=relative, container="relocated"):
                refused(relative)
        opens("shared/root only.html", b"PROJECT ONLY")
        # Absolute links keep their project-wide reach (#499).
        self.assertEqual(self.get("/api/local-file" + quote(
            str(self.root / "moved" / "other" / "shared" / "report.html")))[:3:2],
            (200, b"FOREIGN REPORT"))

    def test_a_directory_replaced_by_a_link_after_resolution_is_refused(self):
        """The race: the path resolves inside the worktree, then a directory
        on it is replaced by a symlink to a sibling checkout before the read.
        Resolution sees the pre-swap tree; the open meets the link."""
        (self.worktree / "shared" / "swapped").symlink_to(self.sibling / "shared")
        real = os.path.realpath
        pre_swap = str(self.worktree / "shared" / "swapped" / "report.html")

        def stale(p):
            return pre_swap if os.fspath(p) == pre_swap else real(p)

        with mock.patch.object(server.os.path, "realpath", side_effect=stale):
            data, reason = server._read_local_file(pre_swap, str(self.worktree))
        self.assertIsNone(data)
        self.assertEqual(reason, server._LOCAL_FILE_OUTSIDE_WORKTREE)

    def swap_on_first_walk(self, target: Path, replacement: Path):
        """A scheduling hook: the first `os.open` of the descriptor walk (the
        filesystem root) happens after validation, so replacing `target`
        with a symlink to `replacement` there is the race, made exact."""
        real = os.open
        state = {"swapped": False}

        def hook(path, *args, **kwargs):
            if path == os.sep and not state["swapped"]:
                state["swapped"] = True
                target.rename(target.with_name(target.name + "-saved"))
                target.symlink_to(replacement, target_is_directory=True)
            return real(path, *args, **kwargs)

        def restore():
            if state["swapped"]:
                target.unlink()
                target.with_name(target.name + "-saved").rename(target)
                state["swapped"] = False

        return mock.patch.object(server.os, "open", side_effect=hook), restore

    def test_the_worktree_replaced_during_a_request_is_refused_without_an_offer(self):
        """Over the real route: validated against the real worktree, then the
        worktree becomes a link to another checkout before the read. Neither
        an existing nor a missing `shared/` file reads foreign bytes or gets
        a project-copy offer; a real miss afterwards still gets its offer."""
        foreign = self.root / "foreign-checkout"
        (foreign / "shared").mkdir(parents=True)
        (foreign / "shared" / "both.html").write_text("FOREIGN COPY")
        for relative in ("shared/both.html", "shared/root only.html"):
            with self.subTest(relative=relative):
                patch, restore = self.swap_on_first_walk(self.worktree, foreign)
                with patch:
                    response = self.get(self.file(relative))
                restore()
                self.assert_refused(response)
                self.assertEqual(response[2], b"outside this chat's worktree")
        status, headers, _ = self.get(self.file("shared/root only.html"))
        self.assertEqual((status, headers["Content-Type"]), (404, "text/html; charset=utf-8"))



    def test_a_replaced_worktree_or_parent_fails_closed(self):
        """The worktree recorded at creation stays the authority. Replace it,
        or the directory above it, with a symlink to another checkout: its
        pages and media are refused, nothing of the other checkout is sent,
        no project copy is offered, and no path is named. Restored, it works
        again."""
        checkouts = self.root / ".sc-worktrees"
        foreign = self.root / "foreign-checkouts" / "dev" / "shared"
        (foreign / "Team Review").mkdir(parents=True)
        (foreign / "Team Review" / "Team Review.html").write_text("FOREIGN PAGE")
        (foreign / "Team Review" / "shot one.png").write_bytes(b"FOREIGN PNG")
        (foreign / "both.html").write_text("FOREIGN COPY")
        requests = ("shared/Team Review/Team Review.html", "shared/Team Review/shot one.png",
                    "shared/both.html", "shared/root only.html")

        def refused():
            for relative in requests:
                with self.subTest(relative=relative):
                    response = self.get(self.file(relative))
                    self.assert_refused(response, b"FOREIGN")
                    self.assertEqual(response[2], b"outside this chat's worktree")

        self.worktree.rename(checkouts / "dev-saved")
        self.worktree.symlink_to(foreign.parent, target_is_directory=True)
        refused()
        self.worktree.unlink()
        (checkouts / "dev-saved").rename(self.worktree)
        checkouts.rename(self.root / "checkouts-saved")
        checkouts.symlink_to(foreign.parent.parent, target_is_directory=True)
        refused()
        checkouts.unlink()
        (self.root / "checkouts-saved").rename(checkouts)
        self.assertEqual(self.get(self.file("shared/both.html"))[:3:2],
                         (200, b"WORKTREE COPY"))

    def test_a_semicolon_is_part_of_the_file_name_on_both_routes(self):
        """`asset;v2.png` is one file name. `urlparse` would cut the last
        segment at `;` and serve `asset` — here `pic.png`, a real file with
        other bytes. Literal and `%3B` forms give the right bytes on the
        relative and the absolute route; a query is split off; a `%253B`
        is decoded once, so it names no file."""
        folder = self.worktree / "shared" / "params"
        folder.mkdir()
        (folder / "pic.png").write_bytes(b"PREFIX FILE")
        (folder / "pic.png;v2.png").write_bytes(b"PNG-V2")
        # Names whose `;`-cut stem is a review API suffix reach the file, not
        # the review dispatcher; the review API paths still reach it.
        review = mock.patch.object(server.review_routes, "handle", return_value=(
            299, [("Content-Type", "text/plain")], b"REVIEW API"))
        with review:
            for name in ("review-targets", "review-observations"):
                (folder / f"{name};v2.png").write_bytes(b"PNG-V2")
                for form in (f"{name};v2.png", f"{name}%3Bv2.png"):
                    with self.subTest(review=form):
                        self.assertEqual(self.get(
                            f"/api/conversations/{self.OWN}/file/shared/params/{form}")[:3:2],
                            (200, b"PNG-V2"))
                with self.subTest(review_api=name):
                    self.assertEqual(self.get(f"/api/conversations/{self.OWN}/{name}")[:3:2],
                                     (299, b"REVIEW API"))
        relative = f"/api/conversations/{self.OWN}/file/shared/params/"
        absolute = "/api/local-file" + quote(str(folder)) + "/"
        for base in (relative, absolute):
            for name in ("pic.png;v2.png", "pic.png%3Bv2.png", "pic.png;v2.png?cache=1"):
                with self.subTest(route=base[:20], name=name):
                    status, headers, body = self.get(base + name)
                    self.assertEqual((status, body), (200, b"PNG-V2"))
                    self.assertEqual(headers["Content-Type"], "image/png")
                    self.assertIn("script-src 'none'", headers["Content-Security-Policy"])
            with self.subTest(route=base[:20], name="double-encoded"):
                status, _, body = self.get(base + "pic.png%253Bv2.png")
                self.assertEqual(status, 404)
                self.assertNotIn(b"PNG-V2", body)
                self.assertNotIn(b"PREFIX", body)
            # the prefix itself is still its own file
            self.assertEqual(self.get(base + "pic.png")[:3:2], (200, b"PREFIX FILE"))

    def test_the_worktree_copy_wins_over_the_project_copy(self):
        self.assertEqual(self.get(self.file("shared/both.html"))[:3:2],
                         (200, b"WORKTREE COPY"))

    def test_a_true_miss_names_a_valid_project_copy_without_serving_it(self):
        status, headers, body = self.get(self.file("shared/root only.html"))
        self.assertEqual(status, 404)
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.assertIn("script-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        page = body.decode()
        self.assertIn("Not in this chat's worktree", page)
        self.assertIn("No such file in this chat's worktree: <code>shared/root only.html</code>",
                      page)
        self.assertNotIn(str(self.worktree), page)
        self.assertNotIn("PROJECT ONLY", page)
        alternate = "/api/local-file" + quote(str(self.project / "root only.html"))
        self.assertIn(f'href="{alternate}"', page)
        self.assertEqual(self.get(alternate)[:3:2], (200, b"PROJECT ONLY"))

    def test_only_a_genuine_miss_offers_the_project_copy(self):
        """`shared/both.html` has a project duplicate. Unreadable (a
        simulated permission error, so it holds under root too, and a real
        chmod when not root), not a regular file, or failing to read once
        opened: a plain 404 with a path-free reason and no offer, on the
        relative and the absolute route. Only a name that is not there — the
        file or a directory above it — earns the offer."""
        target = self.worktree / "shared" / "both.html"
        unavailable = server._LOCAL_FILE_UNAVAILABLE.encode()
        relative = self.file("shared/both.html")
        absolute = "/api/local-file" + quote(str(target))
        real_open, real_fdopen = os.open, os.fdopen

        def denied(path, *args, **kwargs):
            if path == "both.html":
                raise PermissionError(errno.EACCES, "Permission denied", str(target))
            return real_open(path, *args, **kwargs)

        class FailingRead:
            def __init__(self, f):
                self.f = f

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.f.close()

            def read(self, *args):
                raise OSError(errno.EIO, "Input/output error", str(target))

        def failing(fd, *args, **kwargs):
            return FailingRead(real_fdopen(fd, *args, **kwargs))

        def plain(url):
            status, headers, body = self.get(url)
            self.assertEqual((status, body), (404, unavailable))
            self.assertTrue(headers["Content-Type"].startswith("text/plain"))
            for leak in (str(self.root).encode(), b"Errno", b"Permission denied",
                         b"Input/output", b"PROJECT"):
                self.assertNotIn(leak, body)

        cases = {
            "permission": lambda: mock.patch.object(server.os, "open", side_effect=denied),
            "read error": lambda: mock.patch.object(server.os, "fdopen", side_effect=failing),
        }
        for label, patch in cases.items():
            for url in (relative, absolute):
                with self.subTest(case=label, url=url[:24]), patch():
                    plain(url)
        if os.geteuid() != 0:
            target.chmod(0)
            try:
                for url in (relative, absolute):
                    with self.subTest(case="chmod 000", url=url[:24]):
                        plain(url)
            finally:
                target.chmod(0o644)
        target.unlink()
        target.mkdir()
        for url in (relative, absolute):
            with self.subTest(case="directory", url=url[:24]):
                plain(url)
        target.rmdir()
        os.mkfifo(target)
        for url in (relative, absolute):
            with self.subTest(case="fifo", url=url[:24]):
                plain(url)
        target.unlink()
        # The control: a genuine miss, of the file or of a directory above it.
        (self.project / "gone dir").mkdir()
        (self.project / "gone dir" / "x.html").write_text("PROJECT X")
        for missing in ("shared/both.html", "shared/gone dir/x.html"):
            with self.subTest(case="missing", relative=missing):
                status, headers, body = self.get(self.file(missing))
                self.assertEqual((status, headers["Content-Type"]),
                                 (404, "text/html; charset=utf-8"))
                self.assertIn(b'id="project-shared"', body)
        status, _, body = self.get(absolute)
        self.assertEqual((status, body), (404, server._LOCAL_FILE_MISSING.encode()))

    def test_a_descriptor_that_fails_after_opening_is_unavailable(self):
        page = self.worktree / "shared" / "both.html"
        real = os.fstat

        def broken(fd):
            if isinstance(fd, int) and stat.S_ISREG(real(fd).st_mode):
                raise OSError(errno.EIO, "Input/output error")
            return real(fd)

        with mock.patch.object(server.os, "fstat", side_effect=broken):
            got = server._read_local_file(str(page), str(self.worktree))
        self.assertEqual(got, (None, server._LOCAL_FILE_UNAVAILABLE))

    def test_the_name_is_escaped_on_the_miss_page(self):
        name = '<img src=x onerror="a">.html'
        (self.project / name).write_text("PROJECT")
        status, _, body = self.get(self.file("shared/" + name))
        self.assertEqual(status, 404)
        self.assertNotIn(b"<img", body)
        self.assertIn(b"&lt;img src=x onerror=&quot;a&quot;&gt;.html", body)

    def test_no_offer_without_a_valid_project_copy(self):
        (self.project / "sibling.html").symlink_to(self.sibling / "shared" / "report.html")
        (self.project / "out.html").symlink_to(self.outside / "leak.html")
        (self.project / "dir.html").mkdir()
        (self.project / "key.txt").write_text(CANARY)
        (self.worktree / "shared" / "away.html").symlink_to(self.outside / "missing.html")
        (self.worktree / "out").mkdir()
        cases = {
            "no project copy": "shared/nowhere.html",
            "project copy links into a sibling worktree": "shared/sibling.html",
            "project copy links outside": "shared/out.html",
            "project copy is a directory": "shared/dir.html",
            "not a served type": "shared/key.txt",
            "not under shared/": "out/root only.html",
            "worktree entry is a dangling link out": "shared/away.html",
        }
        for label, relative in cases.items():
            with self.subTest(case=label):
                self.assert_refused(self.get(self.file(relative)))
        # A project `shared/` that is itself a link elsewhere offers nothing.
        moved = self.root / "shared-real"
        self.project.rename(moved)
        self.project.symlink_to(self.sibling / "shared")
        try:
            self.assert_refused(self.get(self.file("shared/report.html")))
        finally:
            self.project.unlink()
            moved.rename(self.project)

    def test_the_absolute_route_ignores_a_shared_marker(self):
        url = ("/api/local-file" + quote(str(self.worktree / "shared" / "root only.html"))
               + "?shared=root%20only.html")
        self.assert_refused(self.get(url))

    def test_nobody_else_is_served_and_no_refusal_names_a_path(self):
        page = "shared/Team Review/Team Review.html"
        cases = {
            "foreign chat": (self.file("shared/report.html", self.FOREIGN), {}),
            "missing chat": (self.file(page, "cv_" + "9" * 32), {}),
            "signed out": (self.file(page), {"Cookie": ""}),
            "bearer": (self.file(page), {"Authorization": "Bearer shell-token"}),
            "cross-site": (self.file(page), {"Sec-Fetch-Site": "cross-site"}),
            "encoded traversal": (self.file("%2E%2E/other/shared/report.html"), {}),
            "encoded absolute": (f"/api/conversations/{self.OWN}/file/"
                                 + quote(str(self.outside / "leak.html"), safe=""), {}),
        }
        for label, (path, headers) in cases.items():
            with self.subTest(case=label):
                status, response_headers, body = self.get(path, headers=headers)
                self.assertGreaterEqual(status, 400)
                self.assertNotIn("Location", response_headers)
                self.assertNotIn(str(self.root).encode(), body)
                self.assertNotIn(b"Team", body)
                self.assertNotIn(b"FOREIGN", body)
                self.assertNotIn(b"CANARY", body)
        _, _, foreign = self.get(self.file("shared/report.html", self.FOREIGN))
        _, _, missing = self.get(self.file("shared/report.html", "cv_" + "9" * 32))
        self.assertEqual(json.loads(foreign), json.loads(missing))


class AncestorSwapTest(unittest.TestCase):
    """The descriptor walk starts at the filesystem root, so a directory ABOVE
    the project replaced by a link to another checkout between validation
    and the read is refused — for relative (scoped) and absolute reads —
    as a containment failure, with no descriptor left open."""

    def test_an_ancestor_replaced_after_validation_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "Repos" / "project"
            other = base / "OtherRepos" / "project"
            for checkout, body in ((root, b"EXPECTED"), (other, b"OTHER")):
                (checkout / "chat").mkdir(parents=True)
                (checkout / "chat" / "a.html").write_bytes(body)
            real = os.open

            def hook(path, *args, **kwargs):
                if path == os.sep and not (base / "Repos-saved").exists():
                    (base / "Repos").rename(base / "Repos-saved")
                    (base / "Repos").symlink_to(base / "OtherRepos")
                return real(path, *args, **kwargs)

            def restore():
                (base / "Repos").unlink()
                (base / "Repos-saved").rename(base / "Repos")

            fds = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
            with mock.patch.object(server, "REPO_ROOT", root):
                self.assertEqual(server._read_local_file(str(root / "chat" / "a.html"),
                                                         str(root / "chat")),
                                 (b"EXPECTED", "text/html; charset=utf-8"))
                for within, reason in ((str(root / "chat"), server._LOCAL_FILE_OUTSIDE_WORKTREE),
                                       (None, "outside the Subfloor directory")):
                    with self.subTest(within=within):
                        with mock.patch.object(server.os, "open", side_effect=hook):
                            got = server._read_local_file(str(root / "chat" / "a.html"), within)
                        restore()
                        self.assertEqual(got, (None, reason))
            if fds is not None:
                self.assertEqual(len(os.listdir("/proc/self/fd")), fds)
