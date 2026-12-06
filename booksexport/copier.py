"""Making one copy of one database: consistent, secrets blanked, checked.

How a copy is made, and why
---------------------------
* The source folders are mounted READ-ONLY, so nothing here can change them.
  The source is opened with ``mode=ro`` and copied with SQLite's backup API
  in ONE step, which holds one read lock for the whole copy: the copy is the
  database as it stood at one moment, never half of one write and half of the
  next. Calibre-Web's writer waits a few milliseconds while that happens.
* Calibre-Web 0.6.27 never switches either database to WAL, and both were in
  rollback-journal mode where this was first installed. A WAL database is still handled:
  while a writer has it open its ``-shm`` file exists and ``mode=ro`` reads it
  correctly; with no writer there is no ``-shm`` and a read-only folder cannot
  get one, so the file is read as ``immutable`` and the copy is kept only if the
  source did not change while it was read (checked before and after).
* The copy is made in the container's own scratch space (/tmp), and only the
  COPY is changed: secrets are blanked, the file is rebuilt (VACUUM, with
  secure_delete on) so nothing blanked survives in free pages, and it is set
  to rollback-journal mode so it opens read-only anywhere.
* Before it is served the copy must pass ``quick_check`` and a sweep of every
  column whose name looks like a secret. A column the sweep finds holding a
  value stops the copy from being served at all (fail closed): a future
  Calibre-Web that adds, say, a new key column cannot leak it unnoticed.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone

# Read-only WAL support arrived in SQLite 3.22.0.
MIN_SQLITE = (3, 22, 0)

# ---------------------------------------------------------------- app.db ---
# Tables that hold nothing but sign-in material: emptied in the copy.
#   remote_auth_token  the Kobo's sync token (and any "remote login" tokens)
#   user_session       live web sign-in sessions
#   flask_settings     the key that signs Calibre-Web's cookies
#   flask_dance_oauth  tokens from signing in with GitHub or Google
#   oauthProvider      the client id and secret for that sign-in
EMPTIED_TABLES = (
    "remote_auth_token",
    "user_session",
    "flask_settings",
    "flask_dance_oauth",
    "oauthProvider",
)

# Calibre-Web's settings are one row with about a hundred columns, among them
# the mail password, LDAP password, Goodreads and Google Books keys, the Gmail
# token and the reverse-proxy secret. Only these columns are kept; every other
# one is cleared, so a column a later version adds is cleared too.
SETTINGS_KEPT = (
    "id",
    "config_calibre_dir",
    "config_calibre_uuid",
    "config_calibre_web_title",
    "config_read_column",      # 0 = read marks are in book_read_link (app.db)
    "config_kobo_sync",
    "config_kobo_proxy",
    "config_port",
    "config_external_port",
    "config_uploading",
)

# Single columns blanked in place (set to '').
BLANKED_COLUMNS = (("user", "password"),)

# --------------------------------------------------------------- the sweep ---
# Any column whose name matches this must be empty in a copy that is served.
SECRET_NAME = re.compile(
    r"pass|secret|token|credential|oauth|session|cookie|(^|_)key($|_)", re.I
)
# Names that match but are not secrets.
NOT_SECRET = {
    ("bookmark", "bookmark_key"),   # the web reader's place in a book
    ("preferences", "key"),         # metadata.db: the NAME of a Calibre preference
}

# ----------------------------------------------------------------- counts ---
# Reported in /status, to compare with Calibre-Web's own pages (/stats, the
# Read Books list, the shelf). A table that does not exist counts as None.
COUNTS = {
    "metadata.db": {
        "books": "SELECT count(*) FROM books",
        "authors": "SELECT count(*) FROM authors",
        "series": "SELECT count(*) FROM series",
        "tags": "SELECT count(*) FROM tags",
    },
    "app.db": {
        "users": "SELECT count(*) FROM user",
        "read": "SELECT count(*) FROM book_read_link WHERE read_status = 1",
        "in_progress": "SELECT count(*) FROM book_read_link WHERE read_status = 2",
        "archived": "SELECT count(*) FROM archived_book WHERE is_archived = 1",
        "shelves": "SELECT count(*) FROM shelf",
        "books_on_shelves": "SELECT count(*) FROM book_shelf_link",
        "kobo_synced_books": "SELECT count(*) FROM kobo_synced_books",
        "kobo_reading_state": "SELECT count(*) FROM kobo_reading_state",
        "kobo_bookmark": "SELECT count(*) FROM kobo_bookmark",
        "kobo_statistics": "SELECT count(*) FROM kobo_statistics",
    },
}

IMMUTABLE_TRIES = 3


class CopyError(Exception):
    """A copy could not be made, or failed its checks. Nothing is served from it."""


def utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sqlite_ok() -> bool:
    return sqlite3.sqlite_version_info >= MIN_SQLITE


def journal_mode_of(path: str) -> str:
    """'wal' or 'rollback', read from the file's own header (bytes 18 and 19)."""
    with open(path, "rb") as f:
        head = f.read(100)
    if len(head) < 100 or not head.startswith(b"SQLite format 3\x00"):
        raise CopyError(f"{path} is not a SQLite database")
    return "wal" if head[18] == 2 or head[19] == 2 else "rollback"


def fingerprint(path: str) -> tuple:
    """What a change to the database would change: the file and its journals."""
    out = []
    for suffix in ("", "-journal", "-wal"):
        try:
            st = os.stat(path + suffix)
            out.append((suffix, st.st_ino, st.st_size, st.st_mtime_ns))
        except FileNotFoundError:
            out.append((suffix, None))
    return tuple(out)


def _uri(path: str, *params: str) -> str:
    return "file:" + urllib.parse.quote(os.path.abspath(path)) + "?" + "&".join(("mode=ro",) + params)


def _backup(uri: str, dst_path: str) -> None:
    src = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        dst = sqlite3.connect(dst_path)
        try:
            # pages=-1 (the default): every page in one step, under one lock.
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _copy_consistent(src_path: str, dst_path: str) -> str:
    """Copy src to dst. Returns how it was done."""
    mode = journal_mode_of(src_path)
    if mode == "rollback" or os.path.exists(src_path + "-shm"):
        _backup(_uri(src_path), dst_path)
        return "backup-api" if mode == "rollback" else "backup-api (wal, writer open)"
    # WAL with no writer: the folder is read-only, so no -shm can be made.
    for _ in range(IMMUTABLE_TRIES):
        before = fingerprint(src_path)
        if os.path.exists(src_path + "-wal") or os.path.exists(src_path + "-shm"):
            time.sleep(0.2)
            continue
        if os.path.exists(dst_path):
            os.unlink(dst_path)
        _backup(_uri(src_path, "immutable=1"), dst_path)
        if fingerprint(src_path) == before and not os.path.exists(src_path + "-shm"):
            return "backup-api (wal, no writer, unchanged while read)"
        time.sleep(0.2)
    raise CopyError(f"{os.path.basename(src_path)} kept changing while it was read (WAL, no -shm)")


def _table_names(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    # Virtual tables (full-text search) are skipped: their data lives in
    # ordinary "shadow" tables, which are swept like any other.
    return [n for n, sql in rows if not (sql or "").upper().startswith("CREATE VIRTUAL")]


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]


def _clear_column(conn: sqlite3.Connection, table: str, col: str) -> None:
    """NULL if the column allows it, otherwise '' or 0. Never left as it was."""
    for value in (None, "", 0):
        try:
            conn.execute(f'UPDATE "{table}" SET "{col}" = ?', (value,))
            return
        except sqlite3.IntegrityError:
            continue
    raise CopyError(f"could not clear {table}.{col}")


def blank_app_db(conn: sqlite3.Connection) -> list[str]:
    """Blank every secret in a COPY of Calibre-Web's app.db. Returns what was done."""
    done = []
    tables = set(_table_names(conn))
    for t in EMPTIED_TABLES:
        if t in tables:
            n = conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
            conn.execute(f'DELETE FROM "{t}"')
            done.append(f"{t}: all {n} rows removed")
    if "settings" in tables:
        cleared = [c for c in _columns(conn, "settings") if c not in SETTINGS_KEPT]
        for c in cleared:
            _clear_column(conn, "settings", c)
        done.append(f"settings: {len(cleared)} columns cleared, kept {', '.join(c for c in SETTINGS_KEPT if c != 'id')}")
    for t, c in BLANKED_COLUMNS:
        if t in tables and c in _columns(conn, t):
            n = conn.execute(f'UPDATE "{t}" SET "{c}" = \'\'').rowcount
            done.append(f"{t}.{c}: blanked in {n} rows")
    return done


def sweep(conn: sqlite3.Connection) -> list[str]:
    """Every column that looks like a secret and still holds a value."""
    found = []
    for t in _table_names(conn):
        for c in _columns(conn, t):
            if (t, c) in NOT_SECRET or not SECRET_NAME.search(c):
                continue
            n = conn.execute(
                f'SELECT count(*) FROM "{t}" WHERE "{c}" IS NOT NULL AND length("{c}") > 0'
            ).fetchone()[0]
            if n:
                found.append(f"{t}.{c} ({n} rows)")
    return found


def counts(conn: sqlite3.Connection, name: str) -> dict:
    out = {}
    for key, sql in COUNTS.get(name, {}).items():
        try:
            out[key] = conn.execute(sql).fetchone()[0]
        except sqlite3.OperationalError:
            out[key] = None
    return out


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class Copy:
    name: str
    path: str                     # the finished copy, in the work folder
    made_at: float
    size: int
    sha256: str
    method: str
    source_path: str
    source_modified_at: float
    source_size: int
    source_journal_mode: str
    blanked: list = field(default_factory=list)
    counts: dict = field(default_factory=dict)

    def describe(self) -> dict:
        return {
            "made_at": utc_iso(self.made_at),
            "size": self.size,
            "sha256": self.sha256,
            "method": self.method,
            "journal_mode": "delete",
            "blanked": self.blanked,
            "counts": self.counts,
            "source": {
                "path": self.source_path,
                "modified_at": utc_iso(self.source_modified_at),
                "size": self.source_size,
                "journal_mode": self.source_journal_mode,
            },
        }


def make_copy(name: str, src_path: str, dst_path: str, blank: bool) -> Copy:
    """Make, blank and check one copy at dst_path. Raises CopyError on any fault."""
    if not sqlite_ok():
        raise CopyError(f"SQLite {sqlite3.sqlite_version} is older than 3.22.0")
    if not os.path.exists(src_path):
        raise CopyError(f"{src_path} does not exist (is the folder mounted?)")
    try:
        st = os.stat(src_path)
        source_mode = journal_mode_of(src_path)
        for leftover in (dst_path, dst_path + "-journal", dst_path + "-wal", dst_path + "-shm"):
            if os.path.exists(leftover):
                os.unlink(leftover)
        method = _copy_consistent(src_path, dst_path)
        made_at = time.time()

        conn = sqlite3.connect(dst_path, isolation_level=None)
        try:
            conn.execute("PRAGMA secure_delete = ON")
            conn.execute("PRAGMA journal_mode = DELETE")
            done = []
            if blank:
                conn.execute("BEGIN")
                done = blank_app_db(conn)
                conn.execute("COMMIT")
                conn.execute("VACUUM")
            check = conn.execute("PRAGMA quick_check").fetchone()[0]
            if check != "ok":
                raise CopyError(f"{name}: quick_check says {check!r}")
            left = sweep(conn)
            if left:
                raise CopyError(f"{name}: refused, secret-looking columns still hold values: {', '.join(left)}")
            numbers = counts(conn, name)
        finally:
            conn.close()
        for leftover in (dst_path + "-journal", dst_path + "-wal", dst_path + "-shm"):
            if os.path.exists(leftover):
                raise CopyError(f"{name}: the copy left {os.path.basename(leftover)} behind")
        return Copy(
            name=name,
            path=dst_path,
            made_at=made_at,
            size=os.path.getsize(dst_path),
            sha256=sha256_of(dst_path),
            method=method,
            source_path=src_path,
            source_modified_at=st.st_mtime,
            source_size=st.st_size,
            source_journal_mode=source_mode,
            blanked=done,
            counts=numbers,
        )
    except CopyError:
        raise
    except (sqlite3.Error, OSError) as e:
        raise CopyError(f"{name}: {type(e).__name__}: {e}") from e
