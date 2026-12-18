"""The HTTP side: the token, the five addresses, the headers a reader relies on."""

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from booksexport import __version__, copier, covers, exporter, server  # noqa: E402
import fixtures  # noqa: E402

TOKEN = "test-token-abcdefghijklmnop-0123"


class ServerCase(unittest.TestCase):
    token = TOKEN

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = os.path.join(self.tmp.name, "config")
        self.library = os.path.join(self.tmp.name, "library")
        a, m = fixtures.make_pair(self.config, self.library)
        a.close()
        m.close()
        self.logged = []
        self.exp = exporter.Exporter(self.config, self.library, os.path.join(self.tmp.name, "work"),
                                     log=self.logged.append)
        self.app = server.App(self.exp, self.token)
        self.httpd = server.make_server(self.app, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def get(self, path, token=None, headers=None, method="GET"):
        req = urllib.request.Request(self.base + path, method=method, headers=dict(headers or {}))
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()


class TestWithToken(ServerCase):
    def test_index_and_health_need_no_token(self):
        code, _, body = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn(f"books-export {__version__}", body.decode())
        code, _, body = self.get("/healthz")
        self.assertEqual(code, 200, body)
        h = json.loads(body)
        self.assertTrue(h["ok"])
        self.assertEqual(h["books"], 3)
        self.assertNotIn("sha256", body.decode())

    def test_everything_else_needs_the_token(self):
        for path in ("/status", "/app.db", "/metadata.db"):
            for token in (None, "wrong-token-wrong-token-wrong", TOKEN + "x", TOKEN[:-1]):
                code, headers, body = self.get(path, token)
                self.assertEqual(code, 401, (path, token))
                self.assertIn("Bearer", headers.get("WWW-Authenticate", ""))
                self.assertNotIn(b"SQLite format", body)

    def test_unknown_paths_and_traversal(self):
        for path in ("/.key", "/config/app.db", "/../config/app.db", "/app.db/../.key", "/client_secrets.json",
                     "/gdrive.db", "/metadata.db.bak"):
            code, _, body = self.get(path, TOKEN)
            self.assertEqual(code, 404, path)
            self.assertNotIn(b"SQLite format", body)

    def test_status_describes_the_files_served(self):
        code, _, body = self.get("/status", TOKEN)
        self.assertEqual(code, 200)
        st = json.loads(body)
        self.assertEqual(st["version"], __version__)
        self.assertEqual(st["poll_every_seconds"], 900)
        for name in ("app.db", "metadata.db"):
            f = st["files"][name]
            self.assertFalse(f["stale"])
            code, headers, data = self.get("/" + name, TOKEN)
            self.assertEqual(code, 200)
            self.assertEqual(headers["Content-Type"], "application/vnd.sqlite3")
            sha = hashlib.sha256(data).hexdigest()
            self.assertEqual(sha, f["sha256"])
            self.assertEqual(sha, headers["X-Content-SHA256"])
            self.assertEqual(headers["ETag"], f'"{sha}"')
            self.assertEqual(len(data), f["size"])
            self.assertEqual(headers["X-Copy-Made-At"], f["made_at"])
            self.assertEqual(headers["X-Copy-Stale"], "no")
            self.assertTrue(data.startswith(b"SQLite format 3\x00"))
        self.assertEqual(st["files"]["metadata.db"]["counts"]["books"], 3)
        self.assertEqual(st["files"]["app.db"]["counts"]["read"], 1)
        self.assertTrue(st["files"]["app.db"]["blanked"])

    def test_served_app_db_has_no_secrets(self):
        _, _, data = self.get("/app.db", TOKEN)
        for value in fixtures.PLANTED.values():
            v = value if isinstance(value, bytes) else value.encode()
            self.assertNotIn(v[v.index(b"PLANTED"):v.index(b"PLANTED") + 20], data)
        path = os.path.join(self.tmp.name, "served.db")
        with open(path, "wb") as f:
            f.write(data)
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self.assertEqual(db.execute("SELECT count(*) FROM remote_auth_token").fetchone()[0], 0)
        self.assertEqual({r[0] for r in db.execute("SELECT password FROM user")}, {""})

    def test_if_none_match_and_head(self):
        _, headers, _ = self.get("/metadata.db", TOKEN)
        code, _, body = self.get("/metadata.db", TOKEN, {"If-None-Match": headers["ETag"]})
        self.assertEqual(code, 304)
        self.assertEqual(body, b"")
        code, h2, body = self.get("/metadata.db", TOKEN, method="HEAD")
        self.assertEqual(code, 200)
        self.assertEqual(body, b"")
        self.assertEqual(h2["X-Content-SHA256"], headers["X-Content-SHA256"])

    def test_a_change_makes_a_new_copy_and_no_change_does_not(self):
        _, h1, _ = self.get("/metadata.db", TOKEN)
        _, h2, _ = self.get("/metadata.db", TOKEN)
        self.assertEqual(h1["X-Content-SHA256"], h2["X-Content-SHA256"])
        self.assertEqual(h1["X-Copy-Made-At"], h2["X-Copy-Made-At"])
        time.sleep(0.05)
        w = sqlite3.connect(os.path.join(self.library, "metadata.db"), isolation_level=None)
        fixtures.add_book(w, 9)
        w.close()
        _, h3, data = self.get("/metadata.db", TOKEN)
        self.assertNotEqual(h1["X-Content-SHA256"], h3["X-Content-SHA256"])
        code, _, body = self.get("/status", TOKEN)
        self.assertEqual(json.loads(body)["files"]["metadata.db"]["counts"]["books"], 4)
        self.assertEqual(hashlib.sha256(data).hexdigest(), h3["X-Content-SHA256"])

    def test_a_failed_copy_keeps_the_last_good_one_and_says_so(self):
        self.get("/app.db", TOKEN)
        # Corrupt the source's header: the next copy fails.
        p = os.path.join(self.config, "app.db")
        with open(p, "r+b") as f:
            f.write(b"NOT A DATABASE!!")
        code, headers, data = self.get("/app.db", TOKEN)
        self.assertEqual(code, 200)
        self.assertEqual(headers["X-Copy-Stale"], "yes")
        self.assertTrue(data.startswith(b"SQLite format 3"))
        st = json.loads(self.get("/status", TOKEN)[2])
        self.assertTrue(st["files"]["app.db"]["stale"])
        self.assertIn("not a SQLite database", st["files"]["app.db"]["last_error"])
        code, _, body = self.get("/healthz")
        self.assertEqual(code, 503)
        self.assertFalse(json.loads(body)["ok"])
        self.assertTrue(any("ERROR" in line for line in self.logged))

    def test_the_log_never_holds_the_token(self):
        self.get("/status", "wrong-token-wrong-token-wrong")
        self.get("/status", TOKEN)
        for line in self.logged:
            self.assertNotIn(TOKEN, line)
            self.assertNotIn("wrong-token", line)


class TestCovers(ServerCase):
    """GET /cover/<id>: a book's cover.jpg, found through the copy of metadata.db."""

    def cover_file(self, i):
        return os.path.join(self.library, fixtures.book_path(i), "cover.jpg")

    def add_books(self, *rows):
        """Add (id, path, has_cover) rows to the live metadata.db; the next
        request makes a new copy."""
        time.sleep(0.05)
        w = sqlite3.connect(os.path.join(self.library, "metadata.db"), isolation_level=None)
        w.executemany("INSERT INTO books (id, title, path, uuid, has_cover) VALUES (?, 'x', ?, 'u' || ?, ?)",
                      [(i, path, i, has) for i, path, has in rows])
        w.close()

    def assert_no_cover(self, path, why):
        code, headers, body = self.get(path, TOKEN)
        self.assertEqual(code, 404, why)
        self.assertEqual(json.loads(body), {"error": "no cover"}, why)
        self.assertEqual(headers["Content-Type"], "application/json", why)

    def test_a_cover_with_every_header(self):
        code, headers, body = self.get("/cover/1", TOKEN)
        self.assertEqual(code, 200, body)
        with open(self.cover_file(1), "rb") as f:
            self.assertEqual(body, f.read())
        self.assertTrue(body.startswith(b"\xff\xd8\xff"))
        sha = hashlib.sha256(body).hexdigest()
        self.assertEqual(headers["Content-Type"], "image/jpeg")
        self.assertEqual(headers["Content-Length"], str(len(body)))
        self.assertEqual(headers["ETag"], f'"{sha}"')
        self.assertEqual(headers["X-Content-SHA256"], sha)
        self.assertEqual(headers["X-Source-Modified-At"], copier.utc_iso(os.stat(self.cover_file(1)).st_mtime))
        self.assertRegex(headers["X-Source-Modified-At"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(headers["Cache-Control"], "no-store")
        code, _, body3 = self.get("/cover/3", TOKEN)
        self.assertEqual(code, 200)
        self.assertEqual(body3, fixtures.cover_bytes(3))

    def test_304_with_the_etag_and_200_without_it(self):
        _, headers, _ = self.get("/cover/1", TOKEN)
        code, h2, body = self.get("/cover/1", TOKEN, {"If-None-Match": headers["ETag"]})
        self.assertEqual(code, 304)
        self.assertEqual(body, b"")
        self.assertEqual(h2["ETag"], headers["ETag"])
        code, _, body = self.get("/cover/1", TOKEN, {"If-None-Match": '"' + "0" * 64 + '"'})
        self.assertEqual(code, 200)
        self.assertEqual(body, fixtures.cover_bytes(1))
        # Asked first with an ETag, before this cover was ever read: still 304.
        etag3 = '"' + hashlib.sha256(fixtures.cover_bytes(3)).hexdigest() + '"'
        self.assertEqual(self.get("/cover/3", TOKEN, {"If-None-Match": etag3})[0], 304)

    def test_a_changed_cover_gets_a_new_etag(self):
        _, h1, _ = self.get("/cover/1", TOKEN)
        time.sleep(0.05)
        fixtures.write_cover(self.library, 1, b"\xff\xd8\xff a different, longer cover \xff\xd9")
        code, h2, body = self.get("/cover/1", TOKEN, {"If-None-Match": h1["ETag"]})
        self.assertEqual(code, 200)
        self.assertNotEqual(h2["ETag"], h1["ETag"])
        self.assertEqual(h2["X-Content-SHA256"], hashlib.sha256(body).hexdigest())

    def test_head(self):
        _, headers, body = self.get("/cover/1", TOKEN)
        for _ in range(2):  # before and after the hash is remembered
            code, h2, empty = self.get("/cover/1", TOKEN, method="HEAD")
            self.assertEqual(code, 200)
            self.assertEqual(empty, b"")
            for k in ("Content-Type", "Content-Length", "ETag", "X-Content-SHA256", "X-Source-Modified-At"):
                self.assertEqual(h2[k], headers[k], k)
        code, _, empty = self.get("/cover/2", TOKEN, method="HEAD")
        self.assertEqual((code, empty), (404, b""))

    def test_404_for_each_reason(self):
        self.assert_no_cover("/cover/99", "unknown id")
        self.assert_no_cover("/cover/2", "has_cover is 0")
        os.remove(self.cover_file(3))
        self.assert_no_cover("/cover/3", "has_cover 1 but the file is missing")
        self.add_books((10, "A. Writer/Book 10 (10)", 1), (11, "", 1))
        self.assert_no_cover("/cover/10", "has_cover 1 but the folder is missing")
        self.assert_no_cover("/cover/11", "an empty path")

    def test_404_over_the_size_cap(self):
        self.exp.covers.max_bytes = len(fixtures.cover_bytes(1)) - 1
        self.assert_no_cover("/cover/1", "one byte over the cap")
        self.exp.covers.max_bytes = len(fixtures.cover_bytes(1))
        self.assertEqual(self.get("/cover/1", TOKEN)[0], 200)
        self.assertEqual(covers.MAX_BYTES, 20 * 1024 * 1024)

    def test_nothing_outside_the_library_and_no_links(self):
        # A cover.jpg the service must never serve, beside the library.
        outside = os.path.join(self.tmp.name, "outside")
        os.makedirs(outside)
        secret = b"\xff\xd8\xff OUTSIDE THE LIBRARY \xff\xd9"
        for d in (outside, self.config, self.tmp.name):
            with open(os.path.join(d, "cover.jpg"), "wb") as f:
                f.write(secret)
        lib = self.library
        os.symlink(outside, os.path.join(lib, "A. Writer", "Linked folder (20)"))
        os.symlink(outside, os.path.join(lib, "Linked author"))
        os.makedirs(os.path.join(lib, "A. Writer", "Linked file (22)"))
        os.symlink(os.path.join(outside, "cover.jpg"), os.path.join(lib, "A. Writer", "Linked file (22)", "cover.jpg"))
        os.makedirs(os.path.join(lib, "A. Writer", "Inner link (23)"))
        os.symlink(self.cover_file(1), os.path.join(lib, "A. Writer", "Inner link (23)", "cover.jpg"))
        os.makedirs(os.path.join(lib, "A. Writer", "Folder cover (24)", "cover.jpg"))
        os.makedirs(os.path.join(lib, "A. Writer", "Pipe (25)"))
        os.mkfifo(os.path.join(lib, "A. Writer", "Pipe (25)", "cover.jpg"))
        self.add_books(
            (12, "..", 1),
            (13, "../config", 1),
            (14, "A. Writer/../../config", 1),
            (15, os.path.join(self.config), 1),          # absolute
            (16, "/" + os.path.relpath(self.config, "/"), 1),
            (17, "./A. Writer/Book 1 (1)", 1),
            (18, "A. Writer//Book 1 (1)", 1),
            (19, "A. Writer/Book 1 (1)/", 1),
            (20, "A. Writer/Linked folder (20)", 1),      # a folder that is a link out
            (21, "Linked author", 1),
            (22, "A. Writer/Linked file (22)", 1),        # cover.jpg is a link out
            (23, "A. Writer/Inner link (23)", 1),         # cover.jpg is a link, even to a cover inside
            (24, "A. Writer/Folder cover (24)", 1),       # cover.jpg is a folder
            (25, "A. Writer/Pipe (25)", 1),               # cover.jpg is a pipe: refused, never waited on
            (26, "A. Writer/Book 1 (1)/cover.jpg", 1),    # a file where a folder should be
            (27, "A. Writer/Book 1 (1)\0", 1),
        )
        for i in range(12, 28):
            code, _, body = self.get(f"/cover/{i}", TOKEN)
            self.assertEqual(code, 404, (i, body))
            self.assertNotIn(b"OUTSIDE", body)
        refusals = [line for line in self.logged if line.startswith("cover of book")]
        self.assertTrue(any("cover of book 13: refused" in line for line in refusals), refusals)
        self.assertTrue(any("cover of book 20: refused" in line for line in refusals), refusals)
        # Logged once per book, however often it is asked for.
        self.get("/cover/20", TOKEN)
        self.assertEqual(len([line for line in self.logged if line.startswith("cover of book 20:")]), 1)
        self.assertEqual(self.get("/cover/1", TOKEN)[0], 200)   # the real one still works

    def test_the_book_is_looked_up_in_the_copy_not_the_live_file(self):
        self.assertEqual(self.get("/cover/1", TOKEN)[0], 200)
        # The live file becomes unreadable: no new copy can be made, and the
        # last good copy stays in service. Covers are still found through it.
        with open(os.path.join(self.library, "metadata.db"), "r+b") as f:
            f.write(b"NOT A DATABASE!!")
        code, _, body = self.get("/cover/1", TOKEN)
        self.assertEqual(code, 200)
        self.assertEqual(body, fixtures.cover_bytes(1))
        self.assertTrue(json.loads(self.get("/status", TOKEN)[2])["files"]["metadata.db"]["stale"])
        self.assert_no_cover("/cover/2", "has_cover 0, read from the copy")

    def test_ids_that_are_not_digits(self):
        for path in ("/cover/abc", "/cover/1a", "/cover/-1", "/cover/+1", "/cover/", "/cover/1/2", "/cover/1/",
                     "/cover/%31", "/cover/1.0", "/cover/0x1", "/cover/%EF%BC%91", "/cover/1%00",
                     "/cover/1%2F..%2F..%2Fconfig", "/cover/" + "9" * 19, "/cover/" + "1" * 300, "/cover",
                     "/covers/1"):
            code, _, body = self.get(path, TOKEN)
            self.assertEqual(code, 404, path)
            self.assertNotIn(b"\xff\xd8", body)
        self.assertEqual(self.get("/cover/001", TOKEN)[0], 200)    # digits, so book 1
        self.assertEqual(self.get("/cover/1?x=2", TOKEN)[0], 200)  # a query is ignored, as elsewhere
        self.assertEqual(self.get("/cover/" + "9" * 18, TOKEN)[0], 404)

    def test_the_token_is_needed(self):
        for path in ("/cover/1", "/cover/2", "/cover/99", "/cover/abc"):
            for token in (None, "wrong-token-wrong-token-wrong", TOKEN[:-1]):
                for method in ("GET", "HEAD"):
                    code, headers, body = self.get(path, token, method=method)
                    self.assertEqual(code, 401, (path, token, method))
                    self.assertNotIn(b"\xff\xd8", body)

    def test_503_when_there_is_no_copy_of_metadata_db_yet(self):
        os.remove(os.path.join(self.library, "metadata.db"))
        code, _, body = self.get("/cover/1", TOKEN)
        self.assertEqual(code, 503)
        self.assertIn("metadata.db", json.loads(body)["error"])

    def test_status_says_covers_are_served_and_the_index_lists_them(self):
        st = json.loads(self.get("/status", TOKEN)[2])
        self.assertIs(st["covers"], True)
        self.assertIn("/cover/<id>", self.get("/")[2].decode())
        h = json.loads(self.get("/healthz")[2])
        self.assertNotIn("covers", h)


class TestWithoutToken(ServerCase):
    token = ""

    def test_nothing_is_served_and_health_says_why(self):
        for path in ("/status", "/app.db", "/metadata.db", "/cover/1"):
            code, _, body = self.get(path, "anything-anything-anything")
            self.assertEqual(code, 503)
            self.assertIn("EXPORT_TOKEN", body.decode())
        code, _, body = self.get("/healthz")
        self.assertEqual(code, 503)
        self.assertIn("EXPORT_TOKEN", json.loads(body)["token"])


class TestTokenRules(unittest.TestCase):
    def test_rules(self):
        self.assertIsNotNone(server.token_problem(""))
        self.assertIsNotNone(server.token_problem("short"))
        self.assertIsNotNone(server.token_problem("PASTE-THE-TOKEN-HERE-PLEASE"))
        self.assertIsNotNone(server.token_problem("has a space in it somewhere ok"))
        self.assertIsNone(server.token_problem("xkcd7-Hjqpw2-vbnmz4-Lp0o9"))


if __name__ == "__main__":
    unittest.main()
