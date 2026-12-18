#!/usr/bin/env bash
# =============================================================================
#  Start the built image the way the NAS will, on made-up databases, and check it.
#  Run by the build workflow (needs Docker, sudo, python3, curl).
#
#      bash scripts/container-check.sh <image>
#
#  The made-up folders are owned by 1031:100 with no access for anyone else, as
#  on the NAS, and mounted read-only: so this proves the service reads them as
#  Calibre-Web's user and cannot write to them.
# =============================================================================
set -euo pipefail
image="$1"
here="$(cd "$(dirname "$0")/.." && pwd)"
work="$(mktemp -d)"
token="ci-$(openssl rand -hex 16)"
base=http://127.0.0.1:8084

python3 "$here/tests/fixtures.py" "$work/config" "$work/library"
sudo chown -R 1031:100 "$work/config" "$work/library"
sudo chmod 750 "$work/config" "$work/library"
sudo chmod 640 "$work/config/app.db" "$work/library/metadata.db"

docker run -d --name books-export --user 1031:100 --read-only --tmpfs /tmp \
  --cap-drop ALL --security-opt no-new-privileges --memory 128m --pids-limit 64 \
  --health-interval 3s \
  -e EXPORT_TOKEN="$token" \
  -v "$work/config:/source/config:ro" -v "$work/library:/source/library:ro" \
  -p 127.0.0.1:8084:8084 "$image"
for i in $(seq 1 40); do
  [[ "$(docker inspect -f '{{.State.Health.Status}}' books-export)" == "healthy" ]] && break; sleep 2
done
docker logs books-export
docker inspect -f '{{.State.Health.Status}}' books-export | grep -qx healthy

echo "== not root, its own filesystem read-only, no capabilities, no new privileges"
test "$(docker exec books-export id -u)" = "1031"
test "$(docker exec books-export id -g)" = "100"
! docker exec books-export sh -c 'touch /app/probe' 2>/dev/null
docker exec books-export sh -c 'grep -q "^CapEff:.0000000000000000$" /proc/1/status'
docker exec books-export sh -c 'grep -q "^NoNewPrivs:.1$" /proc/1/status'

echo "== exactly two mounts from the host, both read-only, and it cannot write to them"
docker inspect -f '{{range .Mounts}}{{.Type}} {{.Destination}} {{.RW}}{{"\n"}}{{end}}' books-export | grep -v '^$' | sort | tee mounts.txt
test "$(cat mounts.txt)" = "$(printf 'bind /source/config false\nbind /source/library false')"
! docker exec books-export sh -c 'touch /source/config/probe' 2>/dev/null
! docker exec books-export sh -c 'echo x >> /source/config/app.db' 2>/dev/null

echo "== health needs no token and proves content"
curl -fsS $base/healthz | tee health.json
python3 -c 'import json; d=json.load(open("health.json")); assert d["ok"] and d["books"] == 3, d'

echo "== everything else needs the token"
for p in /status /app.db /metadata.db; do
  test "$(curl -s -o /dev/null -w '%{http_code}' $base$p)" = "401"
  test "$(curl -s -o /dev/null -w '%{http_code}' -H 'Authorization: Bearer wrong-wrong-wrong-wrong-wrong' $base$p)" = "401"
done
test "$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $token" $base/.key)" = "404"

echo "== the copies: whole, read-only-openable, secrets blank, hashes as stated"
auth=(-H "Authorization: Bearer $token")
curl -fsS "${auth[@]}" $base/status > status.json
curl -fsS "${auth[@]}" -D app.headers -o app.db $base/app.db
curl -fsS "${auth[@]}" -D meta.headers -o metadata.db $base/metadata.db
python3 - <<'EOF'
import hashlib, json, sqlite3
st = json.load(open("status.json"))
for name, hdr in (("app.db", "app.headers"), ("metadata.db", "meta.headers")):
    data = open(name, "rb").read()
    sha = hashlib.sha256(data).hexdigest()
    headers = {l.split(":", 1)[0].lower(): l.split(":", 1)[1].strip() for l in open(hdr) if ":" in l}
    assert sha == headers["x-content-sha256"] == st["files"][name]["sha256"], name
    assert b"PLANTED" not in data, f"{name} holds a planted secret"
    db = sqlite3.connect(f"file:{name}?mode=ro", uri=True)
    assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    print(name, len(data), "bytes", sha[:12], st["files"][name]["counts"])
db = sqlite3.connect("file:app.db?mode=ro", uri=True)
assert db.execute("SELECT count(*) FROM remote_auth_token").fetchone()[0] == 0
assert {r[0] for r in db.execute("SELECT password FROM user")} == {""}
assert db.execute("SELECT spent_reading_minutes FROM kobo_statistics").fetchone()[0] == 321
assert st["files"]["metadata.db"]["counts"]["books"] == 3
EOF

echo "== a cover: the library's own file with its hash, 304 with its ETag, 404 without one, 401 without the token"
curl -fsS "${auth[@]}" $base/status | python3 -c 'import json,sys; assert json.load(sys.stdin)["covers"] is True'
test "$(curl -s -o /dev/null -w '%{http_code}' $base/cover/1)" = "401"
curl -fsS "${auth[@]}" -D cover.headers -o cover.jpg $base/cover/1
python3 - "$here/tests" <<'EOF'
import hashlib, sys
sys.path.insert(0, sys.argv[1])
import fixtures
data = open("cover.jpg", "rb").read()
headers = {l.split(":", 1)[0].lower(): l.split(":", 1)[1].strip() for l in open("cover.headers") if ":" in l}
assert data == fixtures.cover_bytes(1), "cover 1 is not the file in the library"
sha = hashlib.sha256(data).hexdigest()
assert headers["content-type"] == "image/jpeg", headers
assert headers["x-content-sha256"] == sha and headers["etag"] == f'"{sha}"', headers
assert headers["content-length"] == str(len(data)), headers
print("cover 1:", len(data), "bytes", sha[:12], "modified", headers["x-source-modified-at"])
EOF
etag="$(sed -n 's/^[Ee][Tt][Aa][Gg]: *//p' cover.headers | tr -d '\r')"
test "$(curl -s -o /dev/null -w '%{http_code}' "${auth[@]}" -H "If-None-Match: $etag" $base/cover/1)" = "304"
for p in /cover/2 /cover/99 /cover/abc /cover/..%2F..%2Fconfig; do
  test "$(curl -s -o /dev/null -w '%{http_code}' "${auth[@]}" $base$p)" = "404"
done

echo "== a change on the NAS side reaches the next copy"
sudo python3 - "$work/library/metadata.db" "$here/tests" <<'EOF'
import sqlite3, sys
sys.path.insert(0, sys.argv[2])
import fixtures
c = sqlite3.connect(sys.argv[1], isolation_level=None)
fixtures.add_book(c, 4)
c.close()
EOF
curl -fsS "${auth[@]}" $base/status | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["files"]["metadata.db"]["counts"]["books"] == 4, d'

echo "== the token never reaches the log; memory stays small"
! docker logs books-export 2>&1 | grep -qF "$token"
docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' books-export

docker rm -f books-export
sudo rm -rf "$work"
echo "container check passed"
