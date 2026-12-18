"""Finding one book's cover.jpg in the library, and refusing anything else.

This is the only place a request leads to a file other than the two copies.
Only a book's number comes from the request; it is looked up in the current
COPY of metadata.db (``Exporter.cover``), never in the live file, and the
folder found there (``books.path``, relative to the library) is opened here:

* one folder at a time, from the library folder down, with no empty part,
  no ``.`` or ``..``, and no absolute path;
* refusing a link at every level (``O_NOFOLLOW``), so whatever is opened is
  inside the library folder, whatever any link points to;
* the file name is exactly ``cover.jpg``, it must be a regular file (a pipe
  or a device is refused, and opening never waits), and at most ``MAX_BYTES``.

What is served is what was read: the SHA-256 in the headers is always of the
bytes sent. A file's hash is remembered by its inode, size and time, so a
304 or a HEAD for an unchanged cover reads nothing.
"""

from __future__ import annotations

import hashlib
import os
import stat
import threading

NAME = "cover.jpg"
MAX_BYTES = 20 * 1024 * 1024          # a cover is ~0.05-2 MB; nothing larger is streamed
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC
_REMEMBERED = 20000                   # hashes kept; far more than one library's covers


class NoCover(Exception):
    """No cover to serve (404). ``refused`` is set when the folder or file was
    refused (a link, ``..``, not a regular file), not merely missing."""

    def __init__(self, why: str, refused: bool = False):
        super().__init__(why)
        self.refused = refused


class Cover:
    """One opened cover.jpg. Use as a context manager: it holds the file open."""

    def __init__(self, covers: "Covers", fd: int, st: os.stat_result):
        self._covers = covers
        self._file = os.fdopen(fd, "rb")
        self.size = st.st_size
        self.modified_at = st.st_mtime
        self._key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)

    def known_sha256(self) -> str | None:
        """The hash remembered for this very file, if it has not changed since."""
        return self._covers._known(self._key)

    def read(self) -> tuple[bytes, str]:
        """The whole file and the SHA-256 of exactly those bytes."""
        data = self._file.read(self._covers.max_bytes + 1)
        if len(data) > self._covers.max_bytes:
            raise NoCover(f"{NAME} grew past {self._covers.max_bytes:,} bytes")
        sha = hashlib.sha256(data).hexdigest()
        if len(data) == self.size:
            self._covers._remember(self._key, sha)
        return data, sha

    def close(self) -> None:
        self._file.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class Covers:
    def __init__(self, library_dir: str, max_bytes: int = MAX_BYTES):
        self.library_dir = library_dir
        self.max_bytes = max_bytes
        self._sums: dict = {}
        self._lock = threading.Lock()

    def open(self, rel_path) -> Cover:
        """The cover.jpg in the library folder ``rel_path`` (books.path), opened.
        Raises NoCover for anything that is not exactly that."""
        if not isinstance(rel_path, str) or not rel_path:
            raise NoCover("the book names no folder")
        parts = rel_path.split("/")
        if "\0" in rel_path or any(p in ("", ".", "..") for p in parts):
            raise NoCover(f"refused the folder {rel_path!r}: not a plain folder inside the library", refused=True)
        try:
            fd = os.open(self.library_dir, os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC)
        except OSError as e:
            raise NoCover(f"the library folder cannot be opened: {e.strerror}") from None
        try:
            for part in parts:
                fd = _step(fd, part, rel_path)
            try:
                f = os.open(NAME, _FILE, dir_fd=fd)
            except FileNotFoundError:
                raise NoCover(f"{rel_path}/{NAME} does not exist") from None
            except OSError as e:
                raise NoCover(f"refused {rel_path}/{NAME}: {e.strerror}", refused=True) from None
        finally:
            os.close(fd)
        try:
            st = os.fstat(f)
            if not stat.S_ISREG(st.st_mode):
                raise NoCover(f"refused {rel_path}/{NAME}: not a regular file", refused=True)
            if st.st_size > self.max_bytes:
                raise NoCover(f"{rel_path}/{NAME} is {st.st_size:,} bytes, over {self.max_bytes:,}")
            return Cover(self, f, st)
        except BaseException:
            os.close(f)
            raise

    def _known(self, key) -> str | None:
        with self._lock:
            return self._sums.get(key)

    def _remember(self, key, sha: str) -> None:
        with self._lock:
            if len(self._sums) >= _REMEMBERED:
                self._sums.clear()
            self._sums[key] = sha


def _step(fd: int, part: str, rel_path: str) -> int:
    """Open the folder ``part`` inside the open folder ``fd``, never through a
    link. On success ``fd`` is closed and the new one returned; on failure
    ``fd`` is left open for the caller to close."""
    try:
        nxt = os.open(part, _DIR, dir_fd=fd)
    except FileNotFoundError:
        raise NoCover(f"the folder {rel_path!r} does not exist") from None
    except OSError as e:   # a link (ELOOP), a file (ENOTDIR), no permission
        raise NoCover(f"refused the folder {rel_path!r}: {e.strerror}", refused=True) from None
    os.close(fd)
    return nxt
