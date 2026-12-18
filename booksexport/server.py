"""The HTTP side: five addresses, a token, and nothing that can name a file.

    GET /            plain text: what this is (no token needed)
    GET /healthz     {"ok": true, "books": N, ...}, 200 or 503 (no token needed)
    GET /status      each copy's time, size, SHA-256, counts and what was blanked
    GET /app.db      Calibre-Web's app.db, secrets blanked
    GET /metadata.db the Calibre library's metadata.db
    GET /cover/<id>  one book's cover.jpg, by its number in metadata.db

All but the first two need ``Authorization: Bearer <token>``, the token the
owner made and placed in two places (EXPORT_TOKEN in the compose text, and
wherever the reading machine keeps its secrets). No text from a request is ever
used as a file path. The only thing a request chooses is a book's number,
digits only; the book's folder is then read from the copy of metadata.db, and
only the file called cover.jpg inside the library is served (covers.py says
how links, ``..`` and anything else are refused).
"""

from __future__ import annotations

import hmac
import json
import os
import re
import shutil
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, copier, covers
from .exporter import Exporter, NoCopy

MIN_TOKEN_LENGTH = 20
POLL_ADVICE_SECONDS = 900
FILES = ("app.db", "metadata.db")
# Digits only, and few enough to be a SQLite integer.
COVER_PATH = re.compile(r"/cover/([0-9]{1,18})", re.ASCII)
NO_COVER = {"error": "no cover"}


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()) + "Z " + msg, flush=True)


def token_problem(token: str | None) -> str | None:
    if not token:
        return "EXPORT_TOKEN is not set in the compose text"
    if len(token) < MIN_TOKEN_LENGTH:
        return f"EXPORT_TOKEN is shorter than {MIN_TOKEN_LENGTH} characters"
    if any(c.isspace() for c in token) or token.startswith("PASTE"):
        return "EXPORT_TOKEN still holds the placeholder or a space"
    return None


class App:
    def __init__(self, exporter: Exporter, token: str | None):
        self.exporter = exporter
        self.log = exporter.log
        self.token = (token or "").strip()
        self.token_problem = token_problem(self.token)
        self._refused = 0
        self._refused_logged_at = 0.0
        self._covers_refused: set[int] = set()
        self._lock = threading.Lock()

    def note_refused(self, why: str) -> None:
        # One line at most every ten minutes, so the log stays small.
        with self._lock:
            self._refused += 1
            if time.time() - self._refused_logged_at > 600:
                self.log(f"refused {self._refused} request(s) without the right token (latest: {why})")
                self._refused, self._refused_logged_at = 0, time.time()

    def note_cover_refused(self, book_id: int, why: str) -> None:
        # Once per book, so a reader that asks every 15 minutes does not fill the log.
        with self._lock:
            if book_id in self._covers_refused:
                return
            self._covers_refused.add(book_id)
        self.log(f"cover of book {book_id}: {why}")


class Handler(BaseHTTPRequestHandler):
    server_version = f"books-export/{__version__}"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):  # quiet: the log stays small on purpose
        pass

    def do_GET(self):
        self._route(head=False)

    def do_HEAD(self):
        self._route(head=True)

    # ------------------------------------------------------------------
    def _route(self, head: bool) -> None:
        path = self.path.split("?", 1)[0]
        try:
            if path == "/":
                return self._text(200, _index(), head)
            if path == "/healthz":
                return self._health(head)
            if path in ("/status", "/app.db", "/metadata.db") or path.startswith("/cover/"):
                if not self._authorised():
                    return
                if path == "/status":
                    return self._status(head)
                if path.startswith("/cover/"):
                    return self._cover(path, head)
                return self._file(path[1:], head)
            return self._json(404, {"error": "not found"}, head)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # never let one request take the service down
            self.app.log(f"ERROR {path}: {type(e).__name__}: {e}")
            try:
                self._json(500, {"error": "internal error"}, head)
            except Exception:
                pass

    def _authorised(self) -> bool:
        app = self.app
        if app.token_problem:
            self._json(503, {"error": app.token_problem}, False)
            return False
        given = self.headers.get("Authorization", "")
        if given.startswith("Bearer ") and hmac.compare_digest(
            given[7:].strip().encode(), app.token.encode()
        ):
            return True
        app.note_refused("no token" if not given else "wrong token")
        self.send_response(401)
        body = b'{"error": "token needed: Authorization: Bearer <token>"}\n'
        self.send_header("WWW-Authenticate", 'Bearer realm="books-export"')
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def _health(self, head: bool) -> None:
        ok, detail = self.app.exporter.health()
        if self.app.token_problem:
            ok = False
            detail["token"] = self.app.token_problem
        body = {"ok": ok, "service": "books-export", "version": __version__, **detail}
        self._json(200 if ok else 503, body, head)

    def _status(self, head: bool) -> None:
        body = {
            "service": "books-export",
            "version": __version__,
            "now": copier.utc_iso(time.time()),
            "poll_every_seconds": POLL_ADVICE_SECONDS,
            "covers": True,
            "files": self.app.exporter.status(),
        }
        self._json(200, body, head)

    def _file(self, name: str, head: bool) -> None:
        copy, f = self.app.exporter.get(name)
        if copy is None:
            err = self.app.exporter.sources[name].last_error or "no copy yet"
            return self._json(503, {"error": err}, head)
        try:
            etag = f'"{copy.sha256}"'
            stale = self.app.exporter.sources[name].last_error is not None
            if self.headers.get("If-None-Match", "").strip() == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.sqlite3")
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(copy.size))
            self.send_header("ETag", etag)
            self.send_header("X-Content-SHA256", copy.sha256)
            self.send_header("X-Copy-Made-At", copier.utc_iso(copy.made_at))
            self.send_header("X-Source-Modified-At", copier.utc_iso(copy.source_modified_at))
            self.send_header("X-Copy-Stale", "yes" if stale else "no")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if not head:
                shutil.copyfileobj(f, self.wfile, 1 << 16)
        finally:
            f.close()

    def _cover(self, path: str, head: bool) -> None:
        m = COVER_PATH.fullmatch(path)
        if not m:
            return self._json(404, {"error": "not found"}, head)
        book_id = int(m.group(1))
        try:
            cover = self.app.exporter.cover(book_id)
        except NoCopy as e:
            return self._json(503, {"error": str(e)}, head)
        except covers.NoCover as e:
            if e.refused:
                self.app.note_cover_refused(book_id, str(e))
            return self._json(404, NO_COVER, head)
        with cover:
            wanted = self.headers.get("If-None-Match", "").strip()
            sha, data = cover.known_sha256(), None
            # Read only what must be: a 304 or a HEAD for an unchanged cover reads nothing.
            if sha is None or (not head and wanted != f'"{sha}"'):
                try:
                    data, sha = cover.read()
                except covers.NoCover:
                    return self._json(404, NO_COVER, head)
            etag = f'"{sha}"'
            if wanted == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data) if data is not None else cover.size))
            self.send_header("ETag", etag)
            self.send_header("X-Content-SHA256", sha)
            self.send_header("X-Source-Modified-At", copier.utc_iso(cover.modified_at))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if not head:
                self.wfile.write(data)

    def _json(self, code: int, obj: dict, head: bool) -> None:
        body = (json.dumps(obj, indent=2) + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _text(self, code: int, text: str, head: bool) -> None:
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)


def _index() -> str:
    return (
        f"books-export {__version__}\n"
        "Read-only copies of Calibre-Web's databases, secrets blanked, and the books' covers.\n\n"
        "  /healthz       is it working (no token needed)\n"
        "  /status        each copy's time, size and SHA-256 (token needed)\n"
        "  /app.db        Calibre-Web's settings database (token needed)\n"
        "  /metadata.db   the Calibre library's database (token needed)\n"
        "  /cover/<id>    a book's cover.jpg, by its id in metadata.db (token needed)\n"
    )


def make_server(app: App, host: str, port: int) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    httpd.app = app  # type: ignore[attr-defined]
    return httpd


def main() -> int:
    port = int(os.environ.get("EXPORT_PORT", "8084"))
    config_dir = os.environ.get("EXPORT_CONFIG_DIR", "/source/config")
    library_dir = os.environ.get("EXPORT_LIBRARY_DIR", "/source/library")
    work_dir = os.environ.get("EXPORT_WORK_DIR", "/tmp/books-export")

    exporter = Exporter(config_dir, library_dir, work_dir, log=log)
    app = App(exporter, os.environ.get("EXPORT_TOKEN"))
    log(
        f"books-export {__version__} starting on port {port}, as user {os.getuid()}:{os.getgid()}, "
        f"SQLite {copier.sqlite3.sqlite_version}"
    )
    log(f"reading {exporter.sources['app.db'].path} and {exporter.sources['metadata.db'].path}")
    if app.token_problem:
        log(f"ERROR {app.token_problem}; /status and the files are refused until it is fixed")
    else:
        log(f"token set ({len(app.token)} characters)")
    for name in FILES:
        exporter.refresh(name)

    httpd = make_server(app, "0.0.0.0", port)

    def stop(signum, frame):  # PID 1 ignores SIGTERM unless told otherwise
        log("stopping")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    httpd.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
