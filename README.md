# books-export

## Read this before anything else

**This is a personal project, and the code is AI slop.**

Every line here was written by an AI. I am not a programmer, and I am too ignorant of
programming to find the errors in AI slop code. Nobody who could find them has looked.

| | |
|---|---|
| **Should you use it?** | **No. I do not recommend that anyone use this code.** |
| **If you use it anyway** | It is entirely at your own risk. It reads your Calibre-Web databases, which hold password hashes, a Kobo sync token and session keys, and serves copies of them over plain http. Nothing here is promised to work, to be safe, or to remove every secret. |
| **Updates** | Unlikely. Assume this is the last version there will ever be. |
| **Support** | None. Zero. Issues and pull requests will most likely never be read. |

It is public for one reason: so that my own NAS can download it without my carrying a
file to it. That is all.

## What it is

[Calibre-Web](https://github.com/janeczku/calibre-web) keeps two SQLite databases: its own
`app.db` (users, shelves, read marks, Kobo reading progress, and settings full of secrets)
and the Calibre library's `metadata.db` (the books). books-export lets **one other machine
on the home network read copies of both**, without ever being able to change either, and
with every password, token, session key and mail login removed from the copy first. It
also serves each book's cover (`cover.jpg` in the book's folder), so the other machine can
show them.

**It is built for one machine, beside one Calibre-Web, and every setting in it is that
machine's:**

| | |
|---|---|
| Machine | Synology DS920+ |
| Processor | Intel Celeron J4125, 4 cores, 2 GHz |
| Memory | 8 GB |
| System | DSM 7.4.1, with Container Manager |
| Beside | Calibre-Web 0.6.27 (the linuxserver.io image), run as PUID 1031, PGID 100, with its settings in `/volume1/docker/books/config` and its library in `/volume1/docker/books/library` |

No other machine and no other version of Calibre-Web has been considered.

## Install (Container Manager)

1. **Make a token**: a random string of at least 20 characters with no spaces, for
   example a strong password from a password manager. Keep it there.
2. **Container Manager → Project → Create.** Project name `books-export`. Path: a new
   folder, `docker/books-export`. Source: **Create docker-compose.yml**, and paste
   [`docker-compose.yml`](docker-compose.yml). In it, replace `PASTE-THE-TOKEN-HERE`
   with the token, keeping the quotes. If your Calibre-Web keeps its folders elsewhere,
   or runs as another user, change those lines. **Next**, **Next**, **Done**.
   Container Manager downloads `ghcr.io/jfernando723/books-export:0.2.0` by itself.
3. **Check:** the container's log says `starting on port 8084`, `token set`, and one
   `new copy` line for each database. `http://<the NAS>:8084/healthz` answers
   `"ok": true` with your number of books, and `/status` answers `token needed`.
4. Give the reading machine the same token. It sends it as `Authorization: Bearer <token>`.

For a NAS that cannot download it, each release has the same image attached as a file
(`books-export-<version>.tar`): Container Manager → Image → Add → Add From File, then
step 2.

## What it answers

| Address | Token | Answer |
|---|---|---|
| `GET /` | no | Plain text: name, version, the addresses |
| `GET /healthz` | no | `{"ok": true, "books": N, ...}`, or **503** with the reason |
| `GET /status` | yes | Each copy's time, size, SHA-256, counts, what was blanked, and the source's journal mode |
| `GET /app.db` | yes | Calibre-Web's `app.db`, secrets blanked |
| `GET /metadata.db` | yes | The library's `metadata.db`, as it is |
| `GET /cover/<id>` | yes | The book's `cover.jpg`, by its id in `metadata.db` (`books.id`, digits only): `image/jpeg`, or **404** `{"error": "no cover"}` when the book is unknown, has no cover, or its file is missing or over 20 MB. **503** before the first copy of `metadata.db` |

A wrong or missing token gets **401**; no token set in the compose text gets **503**.
`/status` says `"covers": true` when covers are served (from version 0.2.0).
File answers carry `X-Content-SHA256`, an `ETag` (send it back as `If-None-Match` and an
unchanged copy answers **304** with no body), `X-Copy-Made-At`, `X-Source-Modified-At` and
`X-Copy-Stale` (`yes` when the latest copy failed and this is the last good one). The
files are ordinary SQLite databases in rollback-journal mode: open them with
`sqlite3.connect("file:<path>?mode=ro", uri=True)`. Asking every 15 minutes is plenty.

A cover answer carries `X-Content-SHA256`, the same `ETag` and `If-None-Match` rule (304
when unchanged), and `X-Source-Modified-At` (the file's time). The book is looked up in
the current **copy** of `metadata.db`, never the live file. Its folder (`books.path`) is
opened one folder at a time from the library down: an absolute path, `.` or `..`, and a
link at any level are refused, so nothing outside the library can be reached; only a
regular file named exactly `cover.jpg` is served.

## How a copy is made

1. A copy is remade only when the source file changes (its size, time or journal).
2. The source is opened read-only and copied with SQLite's backup API in one step, under
   one read lock: the database as it stood at one moment. A WAL database is handled too.
3. **In the `app.db` copy only:** the tables holding the Kobo sync token, web sessions,
   the cookie-signing key and OAuth logins are emptied; `user.password` is blanked; in
   `settings` only nine harmless columns keep their values (`config_calibre_dir`,
   `config_calibre_uuid`, `config_calibre_web_title`, `config_read_column`,
   `config_kobo_sync`, `config_kobo_proxy`, `config_port`, `config_external_port`,
   `config_uploading`) and every other column is cleared, including any a later version
   adds. Email addresses are kept.
4. The copy is rebuilt (`VACUUM`, with `secure_delete` on) so nothing removed survives in
   its free pages.
5. Before it is served: `quick_check` must pass, and every column whose name looks like a
   secret must be empty. One that is not stops the copy from being served at all.
6. If a copy fails, the last good one stays in service and `/healthz` turns 503.

## The container

Calibre-Web's two folders are mounted **read-only**; covers are read from the library
folder that is already mounted, so they need no mount of their own. The image's own filesystem is
read-only, the copies are made in memory (`/tmp`), it runs as Calibre-Web's user with all
capabilities dropped and `no-new-privileges`, in 128 MB. It uses the Python standard
library and nothing else. See [`SECURITY.md`](SECURITY.md) before trusting any of that.

## Tests

```bash
python3 -m unittest discover -s tests
```

Made-up databases with planted secrets; each test searches the copy's raw bytes for them.
The image build runs the same tests as an ordinary user, so an image whose tests fail
cannot exist. `scripts/container-check.sh` then starts the built image the way the NAS
does and checks it end to end, and the workflow proves Docker 24 (Container Manager's
engine) loads and starts it.

## Licence

MIT. See [`LICENSE`](LICENSE).
