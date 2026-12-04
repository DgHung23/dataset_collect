#!/usr/bin/env bash
# Pull the latest code and (re)build / restart the service. Run on the server
# inside /data/arl-project/fruit_collect. Only touches this project.
set -euo pipefail
cd "$(dirname "$0")"
git pull --ff-only
[ -f .env ] || { echo "missing .env (copy .env.example)"; exit 1; }
mkdir -p data
docker compose up -d --build
docker image prune -f --filter "label=com.docker.compose.project=$(basename "$PWD")" >/dev/null 2>&1 || true
sleep 5
docker compose ps
curl -fsS "http://127.0.0.1:${PORT:-8500}/api/health" && echo
