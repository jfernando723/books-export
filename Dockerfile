# syntax=docker/dockerfile:1
#
# books-export -- read-only copies of Calibre-Web's two databases, for another machine to read.
#
# The image holds the program and nothing else: no book, no database, no
# setting of anyone's. It reads Calibre-Web's folders through two READ-ONLY
# mounts (docker-compose.yml), makes its copies in /tmp, which is memory, and
# serves the books' cover.jpg files straight from the read-only library.
#
# Three stages: the base, the tests, the thing that runs. The runtime stage
# copies a file the test stage makes only when every test passes, so an image
# whose tests fail cannot exist. Only the Python standard library is used.

# ------------------------------------------------------------------- base ---
FROM python:3.12-alpine AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# ------------------------------------------------------------------- test ---
FROM base AS test

COPY . /src
# The tests run as an ordinary user: root ignores the read-only permissions
# they put on their made-up "NAS folders", and on the NAS the service is not root.
RUN adduser -D -u 1031 -G users tester && chown -R tester /src
USER tester
WORKDIR /src
RUN python -m unittest discover -s tests -v && touch /tmp/tests-passed

# ---------------------------------------------------------------- runtime ---
FROM base AS runtime

ARG IMAGE_SOURCE=""
LABEL org.opencontainers.image.title="books-export" \
      org.opencontainers.image.source="${IMAGE_SOURCE}" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.description="Read-only, secrets-blanked copies of Calibre-Web's app.db and metadata.db, and the books' covers, over HTTP with a token."

# 1031:100 is the DSM user Calibre-Web runs as on the NAS it was made for
# (group users), so this reads exactly what Calibre-Web reads. The mounts are
# read-only, so it can write nothing there whatever its user.
RUN adduser -D -H -u 1031 -G users -s /sbin/nologin books

COPY booksexport/ ./booksexport/
# Nothing reads this file. Copying it is what makes this stage wait for the
# tests: without it the build would skip them.
COPY --from=test /tmp/tests-passed /app/.tests-passed

USER 1031:100
EXPOSE 8084

# Deliberately NO `VOLUME` line: nothing here is kept between starts. The
# copies are remade from Calibre-Web's files whenever they change.

# Proves the content, not the process: both databases copied, checked
# (quick_check, no secret left) and the library's book count read.
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request,sys,json; \
d=json.load(urllib.request.urlopen('http://127.0.0.1:8084/healthz',timeout=8)); \
sys.exit(0 if d.get('ok') else 1)"

CMD ["python", "-m", "booksexport"]
