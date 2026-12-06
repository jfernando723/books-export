"""The HTTP side: the token, the four addresses, the headers a reader relies on."""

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

from booksexport import __version__, exporter, server  # noqa: E402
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


class TestWithoutToken(ServerCase):
    token = ""

    def test_nothing_is_served_and_health_says_why(self):
        for path in ("/status", "/app.db", "/metadata.db"):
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
