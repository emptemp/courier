#!/usr/bin/env bash
# Update Courier on the vserver: pull the latest code, rebuild the container and check that it works.
#
# Usage (on the vserver, from any folder):
#   ./deploy_update.sh          # or: bash deploy_update.sh
#
# It stops with an error if the pull is not a plain fast-forward, if the container
# does not become healthy, or if the API does not answer. The saved parcel list is in
# the parcel-data volume and is not touched.
set -euo pipefail

cd "$(dirname "$0")"

echo "==> Pulling the latest code"
git pull --ff-only

echo "==> Rebuilding and starting the container"
# --remove-orphans also removes the old parcel-tracker container, if it is still there.
docker compose up -d --build --remove-orphans

echo "==> Waiting for the container to become healthy"
cid="$(docker compose ps -q courier)"
if [ -z "$cid" ]; then
  echo "The courier container was not created. See: docker compose logs" >&2
  exit 1
fi
healthy=no
for _ in $(seq 1 30); do
  status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid")"
  if [ "$status" = healthy ]; then healthy=yes; break; fi
  sleep 2
done
if [ "$healthy" != yes ]; then
  echo "The container did not become healthy (last status: $status). Recent logs:" >&2
  docker compose logs --tail 40 courier >&2
  exit 1
fi

echo "==> Checking the API on 127.0.0.1:8765"
if ! curl -fsS --max-time 10 http://127.0.0.1:8765/api/carriers >/dev/null; then
  echo "The API did not answer. Recent logs:" >&2
  docker compose logs --tail 40 courier >&2
  exit 1
fi

docker compose ps courier
echo "==> Courier is updated and running."
