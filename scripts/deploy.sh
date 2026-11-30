#!/usr/bin/env bash
# Update and restart the deployed server (systemd unit web-gis):
# git pull, sync the server venv, build web/dist, restart, wait until the API answers.
#   scripts/deploy.sh            # full update
#   scripts/deploy.sh --no-pull  # build + restart the current checkout
# Stops at the first failing step; the running service is only restarted after a good build.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# non-interactive ssh shells miss the user's PATH additions (uv, uvx)
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

PULL=1
[ "${1:-}" = "--no-pull" ] && PULL=0

step() { printf '\n== %s\n' "$*"; }

cd "$ROOT"
if [ "$PULL" = 1 ]; then
    step "git pull"
    git pull --ff-only
fi
git log --oneline -1

step "server venv"
(cd server && uv sync --all-extras --quiet)

step "frontend build"
marker=$(mktemp)
scripts/build.sh
[ web/dist/index.html -nt "$marker" ] || { echo "build did not write web/dist/index.html" >&2; rm -f "$marker"; exit 1; }
rm -f "$marker"

step "restart"
sudo systemctl restart web-gis

# PORT: environment, else server/.env, else the app default
PORT="${PORT:-$(sed -n 's/^PORT=//p' server/.env 2>/dev/null | tail -1)}"
PORT="${PORT:-8955}"
URL="http://127.0.0.1:${PORT}/locations"
step "waiting for $URL"
for _ in $(seq 1 60); do
    code=$(curl -s -o /dev/null -w '%{http_code}' "$URL" || true)
    if [ "$code" = 200 ]; then
        echo "up (200)"
        exit 0
    fi
    sleep 2
done
echo "not up after 120 s (last status: ${code:-none})" >&2
sudo journalctl -u web-gis -n 30 --no-pager >&2 || true
exit 1
