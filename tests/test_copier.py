"""The copies: consistent, secrets gone (down to the bytes), source untouched.

Run as an ordinary user, not root: root ignores the read-only permissions these
tests put on the source folders, and on the NAS the mounts are read-only for real.
"""

import hashlib
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from booksexport import copier  # noqa: E402
import fixtures  # noqa: E402

IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


# The library holds book folders (with covers), so these walk the whole tree.
def make_read_only(*dirs):
    for d in dirs:
        for folder, subdirs, files in os.walk(d, topdown=False):
            for f in files:
                os.chmod(os.path.join(folder, f), 0o444)
            os.chmod(folder, 0o555)


def make_writable(*dirs):
    for d in dirs:
        for folder, subdirs, files in os.walk(d):
            os.chmod(folder, 0o755)
            for sub in subdirs:
                os.chmod(os.path.join(folder, sub), 0o755)
            for f in files:
                os.chmod(os.path.join(folder, f), 0o644)


def digest_folder(d):
    out = {}
    for folder, subdirs, files in os.walk(d):
        subdirs.sort()
        for f in sorted(files):
            with open(os.path.join(folder, f), "rb") as fh:
                out[os.path.relpath(os.path.join(folder, f), d)] = hashlib.sha256(fh.read()).hexdigest()
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = os.path.join(self.tmp.name, "config")
        self.library = os.path.join(self.tmp.name, "library")
        self.work = os.path.join(self.tmp.name, "work")
        os.makedirs(self.work)
        self.writers = []

    def tearDown(self):
        for w in self.writers:
            try:
                w.close()
            except Exception:
                pass
        for d in (self.config, self.library):
            if os.path.isdir(d):
                make_writable(d)
        self.tmp.cleanup()

    def pair(self, mode="delete", extra=None, keep_writers=False):
        a, m = fixtures.make_pair(self.config, self.library, mode, extra)
        if keep_writers:
            self.writers += [a, m]
        else:
            a.close()
            m.close()

    def copy_app(self):
        return copier.make_copy("app.db", os.path.join(self.config, "app.db"),
                                os.path.join(self.work, "app.db.1"), blank=True)

    def copy_meta(self):
        return copier.make_copy("metadata.db", os.path.join(self.library, "metadata.db"),
                                os.path.join(self.work, "metadata.db.1"), blank=False)


class TestSecrets(Base):
    def test_every_planted_secret_is_gone_from_the_bytes(self):
        self.pair()
        c = self.copy_app()
        with open(c.path, "rb") as f:
            raw = f.read()
        for name, value in fixtures.PLANTED.items():
            needle = value if isinstance(value, bytes) else value.encode()
            # The distinctive part of each planted value, which nothing else contains.
            marker = needle[needle.index(b"PLANTED"):needle.index(b"PLANTED") + 20]
            self.assertNotIn(marker, raw, f"{name} survived in the copy's bytes")

    def test_what_is_blanked_and_what_is_kept(self):
        self.pair()
        c = self.copy_app()
        db = sqlite3.connect(f"file:{c.path}?mode=ro", uri=True)
        for t in copier.EMPTIED_TABLES:
            self.assertEqual(db.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0], 0, t)
        self.assertEqual({r[0] for r in db.execute("SELECT password FROM user")}, {""})
        # Settings: the row stays, with only the harmless columns.
        row = dict(zip([d[0] for d in db.execute("SELECT * FROM settings").description],
                       db.execute("SELECT * FROM settings").fetchone()))
        self.assertEqual(row["config_read_column"], 0)
        self.assertEqual(row["config_kobo_sync"], 1)
        self.assertEqual(row["config_calibre_uuid"], "lib-uuid-1")
        for col in ("mail_password", "mail_password_e", "mail_login", "mail_server", "config_limiter_uri",
                    "config_googlebooks_api_key", "config_password_min_length"):
            self.assertIsNone(row[col], col)
        # The reading record is all there.
        self.assertEqual(c.counts["read"], 1)
        self.assertEqual(c.counts["in_progress"], 1)
        self.assertEqual(c.counts["archived"], 1)
        self.assertEqual(c.counts["kobo_statistics"], 1)
        self.assertEqual(db.execute("SELECT spent_reading_minutes FROM kobo_statistics").fetchone()[0], 321)
        self.assertEqual(db.execute("SELECT name, email FROM user WHERE id = 3").fetchone(),
                         ("reader", "reader@example.invalid"))
        self.assertEqual(db.execute("SELECT bookmark_key FROM bookmark").fetchone()[0], "epubcfi(/6/4)")
        self.assertTrue(any("remote_auth_token" in b for b in c.blanked))

    def test_an_unknown_secret_column_stops_the_copy(self):
        self.pair(extra="otp_secret")
        with self.assertRaises(copier.CopyError) as e:
            self.copy_app()
        self.assertIn("user.otp_secret", str(e.exception))

    def test_metadata_is_copied_as_it_is(self):
        self.pair()
        c = self.copy_meta()
        self.assertEqual(c.counts["books"], 3)
        self.assertEqual(c.blanked, [])
        db = sqlite3.connect(f"file:{c.path}?mode=ro", uri=True)
        self.assertEqual(db.execute("SELECT key FROM preferences").fetchone()[0], "saved_searches")

    def test_the_copy_opens_read_only_anywhere(self):
        self.pair()
        for c in (self.copy_app(), self.copy_meta()):
            self.assertEqual(copier.journal_mode_of(c.path), "rollback")
            os.chmod(c.path, 0o444)
            db = sqlite3.connect(f"file:{c.path}?mode=ro", uri=True)
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
            db.close()
            for suffix in ("-journal", "-wal", "-shm"):
                self.assertFalse(os.path.exists(c.path + suffix))

    def test_sha_and_size_describe_the_file(self):
        self.pair()
        c = self.copy_app()
        self.assertEqual(c.size, os.path.getsize(c.path))
        with open(c.path, "rb") as f:
            self.assertEqual(c.sha256, hashlib.sha256(f.read()).hexdigest())
        d = c.describe()
        self.assertEqual(d["source"]["journal_mode"], "rollback")
        self.assertTrue(d["made_at"].endswith("Z"))


@unittest.skipIf(IS_ROOT, "root ignores read-only permissions; run as an ordinary user")
class TestReadOnlySource(Base):
    def test_rollback_journal_on_a_read_only_folder(self):
        self.pair()
        before = digest_folder(self.config), digest_folder(self.library)
        make_read_only(self.config, self.library)
        self.assertEqual(self.copy_app().counts["users"], 2)
        self.assertEqual(self.copy_meta().counts["books"], 3)
        self.assertEqual((digest_folder(self.config), digest_folder(self.library)), before)
        self.assertEqual(sorted(os.listdir(self.config)), ["app.db"])

    def test_wal_with_a_writer_open_sees_the_latest_commit(self):
        self.pair(mode="wal", keep_writers=True)
        meta_writer = self.writers[1]
        fixtures.add_book(meta_writer, 4)       # committed, but only in the -wal file so far
        self.assertTrue(os.path.exists(os.path.join(self.library, "metadata.db-shm")))
        make_read_only(self.config, self.library)
        c = self.copy_meta()
        self.assertEqual(c.counts["books"], 4)
        self.assertEqual(c.source_journal_mode, "wal")
        self.assertIn("writer open", c.method)
        self.assertEqual(copier.journal_mode_of(c.path), "rollback")

    def test_wal_with_no_writer(self):
        self.pair(mode="wal")
        self.assertFalse(os.path.exists(os.path.join(self.library, "metadata.db-shm")))
        make_read_only(self.config, self.library)
        c = self.copy_meta()
        self.assertEqual(c.counts["books"], 3)
        self.assertIn("no writer", c.method)
        a = self.copy_app()
        self.assertTrue(any("remote_auth_token" in r for r in a.blanked))
        self.assertIn("no writer", a.method)


class TestConsistency(Base):
    def test_copies_taken_during_writes_are_whole(self):
        """A writer adds books (three rows each, one transaction) as fast as it
        can while copies are taken. Every copy must hold whole books only."""
        self.pair()
        src = os.path.join(self.library, "metadata.db")
        stop = threading.Event()

        def write():
            w = sqlite3.connect(src, isolation_level=None, timeout=30)
            i = 100
            while not stop.is_set():
                fixtures.add_book(w, i)
                i += 1
            w.close()

        t = threading.Thread(target=write)
        t.start()
        try:
            seen = set()
            for n in range(25):
                c = copier.make_copy("metadata.db", src, os.path.join(self.work, f"m{n}"), blank=False)
                db = sqlite3.connect(f"file:{c.path}?mode=ro", uri=True)
                books, links, data = (db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                                      for t in ("books", "books_authors_link", "data"))
                db.close()
                self.assertEqual(books, links)
                self.assertEqual(books, data)
                seen.add(books)
                time.sleep(0.01)
        finally:
            stop.set()
            t.join()
        self.assertGreater(len(seen), 1, "the writer never got a turn; the test proved nothing")


class TestFaults(Base):
    def test_missing_source(self):
        with self.assertRaises(copier.CopyError):
            self.copy_app()

    def test_not_a_database(self):
        os.makedirs(self.config)
        with open(os.path.join(self.config, "app.db"), "w") as f:
            f.write("hello")
        with self.assertRaises(copier.CopyError):
            self.copy_app()

    def test_sqlite_is_new_enough(self):
        self.assertTrue(copier.sqlite_ok(), sqlite3.sqlite_version)


if __name__ == "__main__":
    unittest.main()
