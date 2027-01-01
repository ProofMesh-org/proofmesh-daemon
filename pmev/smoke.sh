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
{"slots":1,"lean_threads":1,"max_memory_mb":2048,"cache_max_gb":1,"disk_reserve_gb":3,"server_url":"http://127.0.0.1:19792","toolchains":{"leanprover/lean4:v4.36.0":"/tools/lean-4.36.0"}}
JSON
mv "$sample/fixture" "$PMEV_DIR/config"
sed -i "s|$sample/fixture/|/etc/pmev/config/|g" "$PMEV_DIR/config/central.json"
jq '."env-v1".resources += {workers:1, replay_workers:1, compiler_parallel:1, kernel_threads:1,
    kernel_memory_mb:768, compiler_memory_mb:768}' "$PMEV_DIR/config/central.json" > "$sample/central.json"
mv "$sample/central.json" "$PMEV_DIR/config/central.json"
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
sed 's/^# include:.*/include: [{path: [compose.pmev.yml, compose.pmev.small.yml]}]/' compose.yml > "$sample/compose.yml"
cp compose.pmev.yml compose.pmev.small.yml "$sample/"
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
# Check an actual exported theorem with the mounted official replay binary.
"${dc[@]}" exec -T -u 1000:1000 pmev-server sh -ec '
    cd /etc/pmev/config
    PATH=$PWD/lean/bin:$PATH LEAN_PATH=$PWD/lean/lib/lean LEAN_ABORT_ON_PANIC=1 exec ./kproof-replay/kproof-replay Init
' <<'JSON' | jq -se '.[0].ready and .[1].outcome == "accepted" and .[1].axioms == []'
{"id":"small","kproof":"/etc/pmev/config/Tiny.kproof","roots":["tiny"]}
JSON
"${dc[@]}" run --rm --no-deps primary verify
"${dc[@]}" build operator-local
"${dc[@]}" run --rm --no-deps operator-local

# Capture live process RSS separately from aggregate cgroup usage and file cache.
measure() {
    local id=$1 mib=$2
    docker top "$id" -eo pid,comm,rss
    docker exec "$id" sh -ec '
        cd /sys/fs/cgroup
        for f in memory.max memory.swap.max memory.current memory.peak memory.events; do
            echo "$f"; cat "$f"
        done
        test "$(cat memory.max)" = "$1"
        test "$(cat memory.swap.max)" = 0
        grep -qx "oom_kill 0" memory.events
    ' sh "$((mib*1024*1024))"
}
measure "$("${dc[@]}" ps -q pmev-server)" 2048
measure "$("${dc[@]}" ps -q pmev-shadow)" 256
"${dc[@]}" stop primary pmev-shadow pmev-server

# Exercise the real start gate separately, with no network or live credentials.
cat > "$sample/worker.yml" <<'YAML'
services:
  operator-local:
    network_mode: none
    depends_on: !reset {}
    mem_limit: ${TEST_RAM}
    memswap_limit: ${TEST_RAM}
YAML
worker=(docker compose --env-file /dev/null -p "pmev-test-$$" -f compose.pmev.yml -f "$sample/worker.yml")
export TEST_RAM=1024m
if timeout 45 "${worker[@]}" run --rm --no-deps operator-local >"$sample/refusal" 2>&1; then exit 1; fi
grep -F 'need at least 7168 MiB' "$sample/refusal"
export TEST_RAM=7168m
"${worker[@]}" up -d --no-build --no-deps operator-local
id=$("${worker[@]}" ps -q operator-local)
sleep 8
docker logs "$id" 2>&1 | grep -F 'low-memory T1: 7168 MiB'
measure "$id" 7168
"${worker[@]}" stop operator-local
test "$(docker wait "$id")" = 0
