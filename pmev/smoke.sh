#!/usr/bin/env bash
# Use a fresh fixture created by prepare-test.sh. No Daemon .env or live networks.
set -euo pipefail
umask 022  # Synthetic credentials only.
cd "$(dirname "$0")/.."
sample=$(realpath "${1:?expected a new prepared fixture}")
export PMEV_DIR="$sample/run"
mkdir "$PMEV_DIR" "$PMEV_DIR/operator"
mv "$sample/lean" "$PMEV_DIR/operator/lean-4.36.0"
echo offline-ci-placeholder > "$PMEV_DIR/operator/token"
cat > "$PMEV_DIR/operator/lean-4.36.0/config.json" <<'JSON'
{"server_url":"http://127.0.0.1:19792","toolchains":{"leanprover/lean4:v4.36.0":"/tools/lean-4.36.0"}}
JSON
mv "$sample/fixture" "$PMEV_DIR/config"
sed -i "s|$sample/fixture/|/etc/pmev/config/|g" "$PMEV_DIR/config/central.json"
cat > "$PMEV_DIR/server.env" <<'ENV'
PM_VERIFY_ENVIRONMENT=env-v1
PM_VERIFY_HOST_URL=http://127.0.0.1:8788
PM_VERIFY_HOST_CALLBACK_TOKEN=docker-test-callback-token-000000000
PM_VERIFY_SUBMIT_TOKEN=docker-relay-new-token-l1-2026-fixed
PM_VERIFY_RECEIPT_KEY=docker-relay-new-receipt-key-l1-2026
ENV
cat > "$PMEV_DIR/shadow.env" <<'ENV'
PM_SHADOW_L1_PRIMARY_URL=http://127.0.0.1:8791
PM_SHADOW_L1_SUBMIT_TOKEN=docker-relay-old-token-l1-2026-fixed
PM_SHADOW_L1_PRIMARY_RECEIPT_KEYS=docker-relay-old-receipt-key-l1-2026
PM_SHADOW_L1_CANDIDATE_TOKEN=docker-relay-new-token-l1-2026-fixed
PM_SHADOW_L1_CANDIDATE_RECEIPT_KEYS=docker-relay-new-receipt-key-l1-2026
ENV
export PROOFMESH_HOST_IMAGE=host:offline PROOFMESH_WEB_IMAGE=web:offline POSTGRES_PASSWORD=offline
sed 's/^# include:/include:/' compose.yml > "$sample/compose.yml"
cp compose.pmev.yml "$sample/"
cat > "$sample/offline.yml" <<'YAML'
networks:
  default: {internal: true}
services:
  primary:
    image: python:3.13-alpine@sha256:2dafa4c95926379dcc636436837cce19e084c7c42cf65f141e011529febca06e
    network_mode: service:pmev-server
    volumes: ["${PWD}/pmev/test_relay.py:/test.py:ro"]
    entrypoint: ["python", "/test.py"]
    command: ["primary"]
YAML
dc=(docker compose --env-file /dev/null -p "pmev-test-$$" -f "$sample/compose.yml" -f "$sample/offline.yml")
trap '"${dc[@]}" logs --no-color; "${dc[@]}" down -v' EXIT
"${dc[@]}" up -d --wait --wait-timeout 180 pmev-server primary pmev-shadow
for attempt in {1..90}; do
    if "${dc[@]}" logs --no-color pmev-server 2>&1 | grep -F "no central review;"; then exit 1; fi
    "${dc[@]}" logs --no-color pmev-server 2>&1 | grep -F "central review is ready" && break
    sleep 2
done
"${dc[@]}" logs --no-color pmev-server 2>&1 | grep -F "central review is ready"
"${dc[@]}" run --rm --no-deps primary verify
"${dc[@]}" build operator-local
"${dc[@]}" run --rm --no-deps operator-local benchmark
