#!/usr/bin/env bash
# Restore drill (round 6, M6): restore one backup into a throw-away, isolated
# container and prove it can serve. Never touches the running service, its
# data directory or its ports.
#
#   deploy/restore-drill.sh --db BACKUP.db --env ENV_FILE [--image IMAGE] [--port 18000]
#                           [--offline] [--keep]
#
#   --db       a database backup (e.g. made by `python -m app.cli ops backup`, or
#              data/search.db from the daily backup)
#   --env      the backed-up .env (token secret, MCP_SECRETS_KEY, provider keys)
#   --image    image to run (default personal-research-mcp:local, the one compose builds)
#   --port     loopback port for the drill container (default 18000; 127.0.0.1 only)
#   --offline  --network none: no upstream reachable; the tool call must then fail cleanly
#   --keep     keep the container and the work directory for inspection
#
# Steps: copy backup -> work dir; start container (127.0.0.1:PORT only, no LAN
# bind, admin port not published); wait for /healthz; `ops check-restore`
# (integrity, schema, tokens, stored keys decryptable); issue a drill token IN
# THE RESTORED COPY ONLY; `ops drill-call`: no token -> 401, with token ->
# initialize + list tools + one read-only tool (github_get_repo octocat/Hello-World,
# one GitHub REST call). Exit 0 = every step passed.
set -euo pipefail

DB="" ENV_FILE="" IMAGE="personal-research-mcp:local" PORT=18000 OFFLINE=0 KEEP=0
while [ $# -gt 0 ]; do
  case "$1" in
    --db) DB="$2"; shift 2 ;;
    --env) ENV_FILE="$2"; shift 2 ;;
    --image) IMAGE="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --offline) OFFLINE=1; shift ;;
    --keep) KEEP=1; shift ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
[ -f "$DB" ] || { echo "--db: no such file: $DB" >&2; exit 2; }
[ -f "$ENV_FILE" ] || { echo "--env: no such file: $ENV_FILE" >&2; exit 2; }

NAME="prm-restore-drill-$$"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/prm-restore-drill.XXXXXX")"
step() { printf '\n== %s  %s\n' "$(date -u +%H:%M:%S)" "$*"; }
cleanup() {
  if [ "$KEEP" = 1 ]; then
    echo "kept: container $NAME, work dir $WORK"
  else
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    rm -rf "$WORK"
  fi
}
trap cleanup EXIT

step "backup"
echo "file:   $DB"
echo "sha256: $(sha256sum "$DB" | cut -d' ' -f1)"
echo "bytes:  $(stat -c %s "$DB")"
mkdir -p "$WORK/data" "$WORK/logs"
cp "$DB" "$WORK/data/search.db"
# The container runs as uid 10001 (Dockerfile).
chown -R 10001:10001 "$WORK/data" "$WORK/logs" 2>/dev/null || chmod -R a+rwX "$WORK/data" "$WORK/logs"

# Drill env: the backed-up .env minus anything that would bind or route like production.
grep -vE '^(LAN_BIND_IP|MCP_HOST|MCP_PORT|DATA_DIR|DATABASE_PATH|LOG_DIR|MCP_ALLOWED_HOSTS|MAINTENANCE_INTERVAL)=' \
  "$ENV_FILE" > "$WORK/drill.env" || true
cat >> "$WORK/drill.env" <<EOF
MCP_ALLOWED_HOSTS=127.0.0.1:*,localhost:*
MAINTENANCE_INTERVAL=0
EOF
chmod 600 "$WORK/drill.env"

step "start isolated container ($IMAGE)"
NET_ARGS=(-p "127.0.0.1:${PORT}:8000")
[ "$OFFLINE" = 1 ] && NET_ARGS=(--network none)
docker run -d --name "$NAME" "${NET_ARGS[@]}" \
  --env-file "$WORK/drill.env" -e DATA_DIR=/srv/data -e LOG_DIR=/srv/logs -e MCP_HOST=0.0.0.0 -e MCP_PORT=8000 \
  -v "$WORK/data:/srv/data" -v "$WORK/logs:/srv/logs" "$IMAGE" >/dev/null
echo "container: $NAME ($([ "$OFFLINE" = 1 ] && echo 'network none' || echo "127.0.0.1:${PORT} only"))"

step "healthz"
HEALTH=""
for _ in $(seq 1 60); do
  if HEALTH="$(docker exec "$NAME" python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=3).read().decode())" 2>/dev/null)"; then
    break
  fi
  sleep 1
done
[ -n "$HEALTH" ] || { echo "healthz never answered"; docker logs --tail 50 "$NAME"; exit 1; }
echo "$HEALTH"

step "check-restore (integrity, schema, tokens, stored keys)"
docker exec "$NAME" python -m app.cli ops check-restore

step "drill token (restored copy only; deleted with the work dir)"
TOKEN="$(docker exec "$NAME" python -m app.cli client add "restore-drill-$(date -u +%Y%m%d%H%M%S)" \
  --owner restore-drill --device "restore drill" 2>/dev/null | tail -n 1)"
[ -n "$TOKEN" ] || { echo "could not issue a drill token"; exit 1; }
echo "issued (not shown)"

step "MCP: no token -> 401; with token -> initialize, list tools, one read-only tool"
DRILL_ARGS=(--url http://127.0.0.1:8000/mcp --token "$TOKEN")
[ "$OFFLINE" = 1 ] && DRILL_ARGS+=(--expect-tool-error)
docker exec "$NAME" python -m app.cli ops drill-call "${DRILL_ARGS[@]}"

step "PASS: backup restored and served"
