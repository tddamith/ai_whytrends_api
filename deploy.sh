#!/usr/bin/env bash
#
# Deploy the API.
#   On your computer (with .env.deploy): checks the settings, copies the code and settings to $API_DIR on $API_SERVER,
#   then runs this script there.
#   On the server (no .env.deploy): rebuilds the image and replaces the container, using .env.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

NAME=ai_whytrends_api
PORT=5003
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
setting() { sed -n "s/^$1=//p" .env.deploy | tail -1 | tr -d '\r'; }

if [[ -f .env.deploy ]]; then
  python3 scripts/check_env.py .env.deploy || fail "Fix the problems above, then deploy again. Nothing was uploaded."
  API_SERVER="${API_SERVER:-$(setting API_SERVER)}"
  API_DIR="${API_DIR:-$(setting API_DIR)}"

  echo "==> Uploading to $API_SERVER:$API_DIR"
  ssh "$API_SERVER" "mkdir -p '$API_DIR' && cd '$API_DIR' && { [ ! -f .env ] || cp -p .env .env.bak; }"
  rsync -az --no-owner --no-group --delete --exclude='__pycache__' app scripts "$API_SERVER:$API_DIR/"
  rsync -az --no-owner --no-group Dockerfile requirements.txt deploy.sh "$API_SERVER:$API_DIR/"
  rsync -az --no-owner --no-group --chmod=F600 .env.deploy "$API_SERVER:$API_DIR/.env"

  echo "==> Building and restarting on the server"
  ssh -t "$API_SERVER" "cd '$API_DIR' && rm -f .env.deploy && ./deploy.sh"
  exit 0
fi

[[ -f .env ]] || fail "No .env here."
DOCKER="docker"
[[ "$(id -u)" -eq 0 ]] || DOCKER="sudo docker"

$DOCKER build -t "$NAME" .          # build first: a failed build leaves the old container running
# the settings are only read when a container is created, so the old one is removed, not restarted
OLD="$({ $DOCKER ps -aq --filter "publish=$PORT"; $DOCKER ps -aq --filter "name=^/${NAME}\$"; } | sort -u)"
[[ -z "$OLD" ]] || $DOCKER rm -f $OLD
$DOCKER run --detach --name "$NAME" -p "$PORT:8000" --env-file .env \
  --env VIRTUAL_HOST=api.getbuzzwhy.com \
  --restart unless-stopped \
  "$NAME"

for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
  curl -s -o /dev/null "http://127.0.0.1:$PORT/api/public/v1/categories" -H 'Host: api.getbuzzwhy.com' && { echo "API is answering."; exit 0; }
  sleep 2
done
echo "The API did not answer. Recent logs:" >&2
$DOCKER logs --tail 30 "$NAME" >&2
exit 1
