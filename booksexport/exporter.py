"""Keeping the current copy of each database, and making a new one when needed.

A new copy is made only when the source has changed (its size, time or inode,
or those of its journal files) since the last copy, so a poll every 15 minutes
of an unchanged library costs one stat() per file. A copy that fails keeps the
last good one in service, and the status says so.
"""

from __future__ import annotations

import itertools
import os
import sqlite3
import threading
import time

from . import copier, covers

# After a failed attempt, wait this long before trying again, so a fault that
# persists (a hot journal, say) is not retried on every request.
RETRY_AFTER_FAILURE = 30.0


class NoCopy(Exception):
    """There is no copy of metadata.db yet to look a book up in (503)."""


class Source:
    def __init__(self, name: str, path: str, blank: bool):
        self.name = name
        self.path = path
        self.blank = blank
        self.lock = threading.Lock()
        self.current: copier.Copy | None = None
        self.current_fingerprint = None
        self.last_error: str | None = None
        self.last_error_at: float | None = None
        self.last_attempt_at: float = 0.0


class Exporter:
    def __init__(self, config_dir: str, library_dir: str, work_dir: str, log=print):
        self.work_dir = work_dir
        self.log = log
        self.covers = covers.Covers(library_dir)
        os.makedirs(work_dir, exist_ok=True)
        self._serial = itertools.count(1)
        self.sources = {
            "app.db": Source("app.db", os.path.join(config_dir, "app.db"), blank=True),
            "metadata.db": Source("metadata.db", os.path.join(library_dir, "metadata.db"), blank=False),
        }

    # ------------------------------------------------------------------
    def refresh(self, name: str) -> copier.Copy | None:
        """The current good copy, made afresh first if the source changed."""
        s = self.sources[name]
        with s.lock:
            try:
                fp = copier.fingerprint(s.path)
            except OSError:
                fp = None
            unchanged = s.current is not None and fp == s.current_fingerprint
            waiting = s.last_error is not None and time.time() - s.last_attempt_at < RETRY_AFTER_FAILURE
            if unchanged or waiting:
                return s.current
            s.last_attempt_at = time.time()
            partial = os.path.join(self.work_dir, f"{name}.{next(self._serial)}")
            try:
                new = copier.make_copy(name, s.path, partial, s.blank)
            except copier.CopyError as e:
                self._remove(partial)
                if s.last_error != str(e):
                    self.log(f"ERROR {e}")
                s.last_error, s.last_error_at = str(e), time.time()
                return s.current
            old = s.current
            s.current, s.current_fingerprint = new, fp
            if s.last_error:
                self.log(f"{name}: copying works again")
            s.last_error = s.last_error_at = None
            if old is not None:
                self._remove(old.path)   # a reader that has it open keeps its data
            self.log(f"{name}: new copy, {new.size:,} bytes, sha256 {new.sha256[:12]}, {_short(new.counts)}")
            return s.current

    def get(self, name: str) -> tuple[copier.Copy | None, object]:
        """The current copy and an open file of it, taken together under the lock,
        so the file served is always the one the headers describe."""
        self.refresh(name)
        s = self.sources[name]
        with s.lock:
            if s.current is None:
                return None, None
            return s.current, open(s.current.path, "rb")

    def cover(self, book_id: int) -> covers.Cover:
        """Book ``book_id``'s cover.jpg, opened. The book is looked up in the
        current COPY of metadata.db, never the live file. Raises NoCopy when
        there is no copy yet, covers.NoCover when there is nothing to serve."""
        self.refresh("metadata.db")
        s = self.sources["metadata.db"]
        with s.lock:       # the copy cannot be replaced while it is read
            if s.current is None:
                raise NoCopy(s.last_error or "no copy of metadata.db yet")
            db = sqlite3.connect(copier._uri(s.current.path), uri=True)
            try:
                row = db.execute("SELECT path, has_cover FROM books WHERE id = ?", (book_id,)).fetchone()
            finally:
                db.close()
        if row is None:
            raise covers.NoCover(f"no book {book_id}")
        if not row[1]:
            raise covers.NoCover(f"book {book_id} has no cover (has_cover is 0)")
        return self.covers.open(row[0])

    def status(self) -> dict:
        files = {}
        for name, s in self.sources.items():
            self.refresh(name)
            with s.lock:
                entry = s.current.describe() if s.current else {"made_at": None}
                entry["stale"] = s.last_error is not None
                entry["last_error"] = s.last_error
                entry["last_error_at"] = copier.utc_iso(s.last_error_at) if s.last_error_at else None
                files[name] = entry
        return files

    def health(self) -> tuple[bool, dict]:
        """Healthy only if both databases were copied and checked, and the last
        attempt at each succeeded. Proves content, not just that the process runs."""
        out = {}
        ok = True
        for name, s in self.sources.items():
            self.refresh(name)
            with s.lock:
                if s.current is None or s.last_error:
                    ok = False
                    out[name] = s.last_error or "no copy yet"
                else:
                    out[name] = "ok"
        books = None
        meta = self.sources["metadata.db"].current
        if meta is not None:
            books = meta.counts.get("books")
        if books is None:
            ok = False
        return ok, {"copies": out, "books": books}

    @staticmethod
    def _remove(path: str) -> None:
        for p in (path, path + "-journal", path + "-wal", path + "-shm"):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass


def _short(counts: dict) -> str:
    return ", ".join(f"{k} {v}" for k, v in counts.items() if v is not None)
