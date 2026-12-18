# Security

**Assume this software is not secure.** It is a personal project; the code was written
by an AI and has never been reviewed by anyone able to judge it. It is unlikely to be
updated, so problems found later, in it or in the software it is built on, will most
likely stay unfixed. The author does not recommend that anyone use it.

What follows describes what it was meant to do. None of it is a promise.

## What books-export is built to withstand, and what it is not

It was made for one household: a NAS at home, read by one other machine over the home
network or a private VPN. Read this before putting it anywhere else.

| | |
|---|---|
| **Do not expose it to the internet.** | It speaks plain http. The token and both databases cross the network unencrypted. Use your own network, or a private VPN. |
| **The token is the only lock.** | Behind Docker on a NAS every caller appears to come from the same address, so the service cannot tell one machine from another; only the token can. Anyone who has it can read your library and your reading history. Make it long (at least 20 characters are required) and keep it out of chats, screenshots and repositories. |
| **It cannot change anything on the NAS.** | Calibre-Web's two folders are mounted read-only, the image's own filesystem is read-only, and it runs as Calibre-Web's own unprivileged user with every capability dropped. |
| **A request chooses a book, never a file.** | No text from a request is used as a path. The only thing a request chooses is a book's number (`/cover/<id>`, digits only). The book's folder is then read from the copy of `metadata.db` and opened one folder at a time from the library down, refusing an absolute path, `.`, `..` and a link at any level; only a regular file named `cover.jpg`, at most 20 MB, is served. So a `metadata.db` with a strange path in it still cannot lead outside the library. |
| **Secrets are removed from the copy, not hidden.** | In the `app.db` copy, the tables that hold the Kobo sync token, sessions, the Flask secret key and OAuth logins are emptied; `user.password` is blanked; only a short list of harmless settings columns is kept; and the file is rebuilt with `secure_delete` so nothing removed survives in free pages. A column whose name looks like a secret and still holds a value stops the copy from being served at all. A newer Calibre-Web that hides a secret under an innocent name would still get through: read `booksexport/copier.py` before upgrading Calibre-Web. |
| **What it does serve is private.** | Book titles, authors, shelves, read marks, reading progress, bookmarks and user names and email addresses all stay in the copies, and the books' covers are served. That is the point of it. |
| **`metadata.db` is served as it is.** | Calibre keeps no secrets in it. |

What has been done about the rest is in the tests: every planted secret is searched for
in the raw bytes of the copy; the copy opens read-only anywhere; a copy that fails is
never served and the last good one stays; the token never reaches the log; a cover is
refused through `..`, an absolute path, a link to a folder or a file, a folder or a pipe
named `cover.jpg`, and over its size cap.

## Reporting a problem

There is no support and no promise that a report will be read or acted on. If you have
found something that puts other people's libraries at risk, please do not post the
details in a public issue: use **Security → Report a vulnerability** on this repository
if it is offered. If it matters to you that the problem is fixed, fix it in your own
copy; the licence lets you.
