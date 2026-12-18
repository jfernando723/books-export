"""Made-up Calibre-Web databases for the tests, with planted secrets.

Nothing here comes from anyone's library. The tables and columns are Calibre-Web
0.6.27's own (cps/ub.py, cps/config_sql.py) and Calibre's (metadata.db), cut
down to what matters; every value is invented. Each planted secret is a string
that appears nowhere else, so a test can search a copy's raw bytes for it.

Books 1 and 3 have a cover (``has_cover`` 1 and a ``cover.jpg`` in the book's
folder, as Calibre keeps them); book 2 has none. The covers are a few hundred
made-up bytes that start and end like a JPEG.

Also run as a script by the workflow's container check:
    python tests/fixtures.py <config-dir> <library-dir>
"""

from __future__ import annotations

import os
import sqlite3
import sys

PLANTED = {
    "password_hash": "pbkdf2:sha256:600000$PLANTEDsalt01$PLANTEDpasswordHASH0001",
    "guest_hash": "pbkdf2:sha256:600000$PLANTEDsalt02$PLANTEDpasswordHASH0002",
    "kobo_token": "PLANTEDkoboTOKEN00112233445566778899aabb",
    "session_key": "PLANTEDsessionKEY0123456789",
    "flask_key": b"PLANTEDflaskSECRETkey0123456789",
    "oauth_secret": "PLANTEDoauthCLIENTsecret0001",
    "oauth_token": '{"access_token": "PLANTEDoauthACCESStoken0001"}',
    "mail_password": "PLANTEDmailPASSWORD0001",
    "mail_password_e": "PLANTEDmailPASSWORDencrypted0001",
    "mail_gmail_token": '{"token": "PLANTEDgmailTOKEN0001"}',
    "ldap_password": "PLANTEDldapPASSWORD0001",
    "goodreads_secret": "PLANTEDgoodreadsSECRET0001",
    "goodreads_key": "PLANTEDgoodreadsKEY0001",
    "googlebooks_key": "PLANTEDgooglebooksKEY0001",
    "proxy_secret": "PLANTEDproxyHEADERsecret0001",
    "limiter_uri": "redis://:PLANTEDlimiterPASSWORD@cache:6379",
}

APP_SCHEMA = """
CREATE TABLE user (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, name VARCHAR(64), email VARCHAR(120),
  role SMALLINT, password VARCHAR, kindle_mail VARCHAR(120), locale VARCHAR(2), sidebar_view INTEGER,
  default_language VARCHAR(3), denied_tags VARCHAR, allowed_tags VARCHAR, denied_column_value VARCHAR,
  allowed_column_value VARCHAR, view_settings JSON, kobo_only_shelves_sync INTEGER, UNIQUE (name), UNIQUE (email));
CREATE TABLE "oauthProvider" (id INTEGER NOT NULL, provider_name VARCHAR, oauth_client_id VARCHAR,
  oauth_client_secret VARCHAR, active BOOLEAN, PRIMARY KEY (id));
CREATE TABLE registration (id INTEGER NOT NULL, domain VARCHAR, allow INTEGER, PRIMARY KEY (id));
CREATE TABLE flask_dance_oauth (id INTEGER NOT NULL, provider VARCHAR(50) NOT NULL, created_at DATETIME NOT NULL,
  token JSON NOT NULL, provider_user_id VARCHAR(256), user_id INTEGER, PRIMARY KEY (id));
CREATE TABLE user_session (id INTEGER NOT NULL, user_id INTEGER, session_key VARCHAR, 'random' String,
  'expiry' Integer, PRIMARY KEY (id));
CREATE TABLE shelf (id INTEGER NOT NULL, uuid VARCHAR, name VARCHAR, is_public INTEGER, user_id INTEGER,
  kobo_sync BOOLEAN, created DATETIME, last_modified DATETIME, PRIMARY KEY (id));
CREATE TABLE book_read_link (id INTEGER NOT NULL, book_id INTEGER, user_id INTEGER, read_status INTEGER NOT NULL,
  last_modified DATETIME, last_time_started_reading DATETIME, times_started_reading INTEGER NOT NULL, PRIMARY KEY (id));
CREATE TABLE bookmark (id INTEGER NOT NULL, user_id INTEGER, book_id INTEGER, format VARCHAR COLLATE "NOCASE",
  bookmark_key VARCHAR, PRIMARY KEY (id));
CREATE TABLE archived_book (id INTEGER NOT NULL, user_id INTEGER, book_id INTEGER, is_archived BOOLEAN,
  last_modified DATETIME, PRIMARY KEY (id));
CREATE TABLE kobo_synced_books (id INTEGER NOT NULL, user_id INTEGER, book_id INTEGER, PRIMARY KEY (id));
CREATE TABLE kobo_reading_state (id INTEGER NOT NULL, user_id INTEGER, book_id INTEGER, last_modified DATETIME,
  priority_timestamp DATETIME, PRIMARY KEY (id));
CREATE TABLE remote_auth_token (id INTEGER NOT NULL, auth_token VARCHAR, user_id INTEGER, verified BOOLEAN,
  expiration DATETIME, token_type INTEGER, PRIMARY KEY (id), UNIQUE (auth_token));
CREATE TABLE book_shelf_link (id INTEGER NOT NULL, book_id INTEGER, "order" INTEGER, shelf INTEGER,
  date_added DATETIME, PRIMARY KEY (id));
CREATE TABLE kobo_bookmark (id INTEGER NOT NULL, kobo_reading_state_id INTEGER, last_modified DATETIME,
  location_source VARCHAR, location_type VARCHAR, location_value VARCHAR, progress_percent FLOAT,
  content_source_progress_percent FLOAT, PRIMARY KEY (id));
CREATE TABLE kobo_statistics (id INTEGER NOT NULL, kobo_reading_state_id INTEGER, last_modified DATETIME,
  remaining_time_minutes INTEGER, spent_reading_minutes INTEGER, PRIMARY KEY (id));
CREATE TABLE flask_settings (id INTEGER NOT NULL, flask_session_key BLOB, PRIMARY KEY (id));
CREATE TABLE settings (id INTEGER NOT NULL, mail_server VARCHAR, mail_port INTEGER, mail_login VARCHAR,
  mail_password_e VARCHAR, mail_password VARCHAR, mail_from VARCHAR, mail_gmail_token JSON,
  config_calibre_dir VARCHAR, config_calibre_uuid VARCHAR, config_port INTEGER, config_external_port INTEGER,
  config_calibre_web_title VARCHAR, config_read_column INTEGER, config_uploading SMALLINT,
  config_kobo_sync BOOLEAN, config_kobo_proxy BOOLEAN, config_goodreads_api_key VARCHAR,
  config_goodreads_api_secret_e VARCHAR, config_goodreads_api_secret VARCHAR, config_googlebooks_api_key VARCHAR,
  config_ldap_serv_password_e VARCHAR, config_ldap_serv_password VARCHAR,
  config_reverse_proxy_login_header_secret_e VARCHAR, config_limiter_uri VARCHAR,
  config_password_min_length INTEGER, PRIMARY KEY (id));
"""

COVERED = (1, 3)


def book_path(i: int) -> str:
    """books.path: the book's folder, relative to the library, as Calibre names it."""
    return f"A. Writer/Book {i} ({i})"


def cover_bytes(i: int) -> bytes:
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + f"made-up cover of book {i} ".encode() * 20 + b"\xff\xd9"


def write_cover(library_dir: str, i: int, data: bytes | None = None) -> str:
    folder = os.path.join(library_dir, book_path(i))
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "cover.jpg")
    with open(path, "wb") as f:
        f.write(cover_bytes(i) if data is None else data)
    return path


META_SCHEMA = """
CREATE TABLE books (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL DEFAULT 'Unknown' COLLATE NOCASE,
  sort TEXT COLLATE NOCASE, timestamp TIMESTAMP, pubdate TIMESTAMP, series_index REAL NOT NULL DEFAULT 1.0,
  author_sort TEXT COLLATE NOCASE, isbn TEXT DEFAULT '' COLLATE NOCASE, lccn TEXT DEFAULT '' COLLATE NOCASE,
  path TEXT NOT NULL DEFAULT '', flags INTEGER NOT NULL DEFAULT 1, uuid TEXT, has_cover BOOL DEFAULT 0,
  last_modified TIMESTAMP NOT NULL DEFAULT '2000-01-01 00:00:00+00:00');
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE, sort TEXT COLLATE NOCASE,
  link TEXT NOT NULL DEFAULT '', UNIQUE(name));
CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, author INTEGER NOT NULL,
  UNIQUE(book, author));
CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE, sort TEXT COLLATE NOCASE,
  link TEXT NOT NULL DEFAULT '', UNIQUE (name));
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE, link TEXT NOT NULL DEFAULT '',
  UNIQUE (name));
CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
  uncompressed_size INTEGER NOT NULL, name TEXT NOT NULL, UNIQUE(book, format));
CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, type TEXT NOT NULL DEFAULT 'isbn' COLLATE NOCASE,
  val TEXT NOT NULL COLLATE NOCASE, UNIQUE(book, type));
CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT NOT NULL, val TEXT NOT NULL, UNIQUE(key));
CREATE TABLE library_id (id INTEGER PRIMARY KEY, uuid TEXT NOT NULL, UNIQUE(uuid));
CREATE INDEX books_idx ON books (sort COLLATE NOCASE);
-- Calibre's own triggers call functions only Calibre defines. A copy must be
-- made without ever needing them.
CREATE TRIGGER books_update_trg AFTER UPDATE ON books BEGIN
  UPDATE books SET sort = title_sort(NEW.title) WHERE id = NEW.id AND OLD.title <> NEW.title; END;
"""


def make_app_db(path: str, journal_mode: str = "delete", extra: str | None = None) -> sqlite3.Connection:
    """An app.db with two users, read marks, a shelf, Kobo progress and every
    kind of secret. Returns the open connection (a writer, for tests that need one)."""
    c = sqlite3.connect(path, isolation_level=None)
    c.execute(f"PRAGMA journal_mode = {journal_mode}")
    c.executescript(APP_SCHEMA)
    p = PLANTED
    c.execute("BEGIN")
    c.execute("INSERT INTO user (id, name, email, role, password, kindle_mail, kobo_only_shelves_sync) "
              "VALUES (3, 'reader', 'reader@example.invalid', 1, ?, '', 1)", (p["password_hash"],))
    c.execute("INSERT INTO user (id, name, email, role, password) VALUES (4, 'Guest', 'no@example.invalid', 32, ?)",
              (p["guest_hash"],))
    c.execute("INSERT INTO remote_auth_token VALUES (1, ?, 3, 1, '9999-12-31 00:00:00', 1)", (p["kobo_token"],))
    c.execute("INSERT INTO user_session VALUES (1, 3, ?, 'r', 0)", (p["session_key"],))
    c.execute("INSERT INTO flask_settings VALUES (1, ?)", (p["flask_key"],))
    c.execute("INSERT INTO oauthProvider VALUES (1, 'github', 'client-id-1', ?, 0)", (p["oauth_secret"],))
    c.execute("INSERT INTO flask_dance_oauth VALUES (1, 'github', '2024-01-01', ?, 'gh1', 3)", (p["oauth_token"],))
    c.execute("INSERT INTO registration VALUES (1, '%.%', 1)")
    c.execute(
        "INSERT INTO settings VALUES (1, 'smtp.example.invalid', 587, 'mailer', ?, ?, 'from@example.invalid', ?, "
        "'/books', 'lib-uuid-1', 8083, 8083, 'Calibre-Web', 0, 1, 1, 1, ?, 'x', ?, ?, 'x', ?, ?, ?, 8)",
        (p["mail_password_e"], p["mail_password"], p["mail_gmail_token"], p["goodreads_key"],
         p["goodreads_secret"], p["googlebooks_key"], p["ldap_password"], p["proxy_secret"], p["limiter_uri"]),
    )
    c.execute("INSERT INTO shelf VALUES (2, 'shelf-uuid', 'Test shelf', 0, 3, 1, '2024-01-01', '2024-01-01')")
    for b in (1, 2):
        c.execute("INSERT INTO book_shelf_link (book_id, \"order\", shelf, date_added) VALUES (?, ?, 2, '2024-01-01')", (b, b))
        c.execute("INSERT INTO kobo_synced_books (user_id, book_id) VALUES (3, ?)", (b,))
    c.execute("INSERT INTO book_read_link VALUES (1, 1, 3, 1, '2024-02-01', '2024-01-01', 1)")
    c.execute("INSERT INTO book_read_link VALUES (2, 2, 3, 2, '2024-02-02', '2024-01-05', 1)")
    c.execute("INSERT INTO archived_book VALUES (1, 3, 3, 1, '2024-01-01')")
    c.execute("INSERT INTO bookmark VALUES (1, 3, 1, 'EPUB', 'epubcfi(/6/4)')")
    c.execute("INSERT INTO kobo_reading_state VALUES (1, 3, 1, '2024-02-01', '2024-02-01')")
    c.execute("INSERT INTO kobo_bookmark VALUES (1, 1, '2024-02-01', 'src', 'KoboSpan', 'kobo.1.1', 100.0, 100.0)")
    c.execute("INSERT INTO kobo_statistics VALUES (1, 1, '2024-02-01', 0, 321)")
    if extra:
        # A column a future Calibre-Web might add, holding a value.
        c.execute(f"ALTER TABLE user ADD COLUMN {extra} VARCHAR")
        c.execute(f"UPDATE user SET {extra} = 'PLANTEDfutureSECRET0001'")
    c.execute("COMMIT")
    return c


def make_metadata_db(path: str, journal_mode: str = "delete", books: int = 3) -> sqlite3.Connection:
    c = sqlite3.connect(path, isolation_level=None)
    c.execute(f"PRAGMA journal_mode = {journal_mode}")
    c.executescript(META_SCHEMA)
    c.execute("BEGIN")
    c.execute("INSERT INTO library_id VALUES (1, 'lib-uuid-1')")
    c.execute("INSERT INTO preferences VALUES (1, 'saved_searches', '{}')")
    c.execute("INSERT INTO authors VALUES (1, 'A. Writer', 'Writer, A.', '')")
    c.execute("INSERT INTO series VALUES (1, 'A Series', 'Series, A', '')")
    c.execute("INSERT INTO tags VALUES (1, 'Fiction', '')")
    for i in range(1, books + 1):
        add_book(c, i, in_transaction=True)
    c.execute("COMMIT")
    for i in COVERED:
        if i <= books:
            write_cover(os.path.dirname(path), i)
    return c


def add_book(c: sqlite3.Connection, i: int, in_transaction: bool = False) -> None:
    stmts = [
        ("INSERT INTO books (id, title, sort, author_sort, path, uuid, has_cover) "
         "VALUES (?, ?, ?, 'Writer, A.', ?, ?, ?)",
         (i, f"Book {i}", f"Book {i}", book_path(i), f"book-uuid-{i}", int(i in COVERED))),
        ("INSERT INTO books_authors_link (book, author) VALUES (?, 1)", (i,)),
        ("INSERT INTO data (book, format, uncompressed_size, name) VALUES (?, 'EPUB', 1000, ?)", (i, f"Book {i}")),
    ]
    if not in_transaction:
        c.execute("BEGIN")
    for sql, args in stmts:
        c.execute(sql, args)
    if not in_transaction:
        c.execute("COMMIT")


def make_pair(config_dir: str, library_dir: str, journal_mode: str = "delete", extra: str | None = None):
    os.makedirs(config_dir, exist_ok=True)
    os.makedirs(library_dir, exist_ok=True)
    a = make_app_db(os.path.join(config_dir, "app.db"), journal_mode, extra)
    m = make_metadata_db(os.path.join(library_dir, "metadata.db"), journal_mode)
    return a, m


if __name__ == "__main__":
    a, m = make_pair(sys.argv[1], sys.argv[2])
    a.close()
    m.close()
    print(f"made {sys.argv[1]}/app.db and {sys.argv[2]}/metadata.db")
