#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077
[[ $# == 1 && -d "$1" && ! -L "$1" ]] || { echo 'Expected one artifact directory' >&2; exit 1; }
artifact_dir=$1

# Check the push and the downloaded package before preparing any credentials.
python3 -B - "$artifact_dir" <<'PY'
import os
import sys
from pathlib import Path

from pmev.pin import read_pin
from pmev.staging.package import verify

env = os.environ
required = {
    "GITHUB_REPOSITORY": "ProofMesh-org/proofmesh-daemon",
    "GITHUB_EVENT_NAME": "push",
    "GITHUB_REF": "refs/heads/dev",
    "GITHUB_RUN_ATTEMPT": "1",
}
if any(env.get(key) != value for key, value in required.items()):
    sys.exit("Ineligible PMEV staging workflow")
try:
    sha = env["GITHUB_SHA"]
    manifest = verify(Path(sys.argv[1]))
    expected = {
        "source": "dev-push",
        "daemon_commit": sha,
        "tested_checkout": sha,
        "upstream_commit": read_pin(),
        "run_id": env["GITHUB_RUN_ID"],
        "run_number": env["GITHUB_RUN_NUMBER"],
        "run_attempt": env["GITHUB_RUN_ATTEMPT"],
    }
    if any(manifest[key] != value for key, value in expected.items()):
        sys.exit("PMEV artifact does not match this push")
except Exception:
    sys.exit("Cannot verify PMEV staging context or artifact")
PY

tmp=$(mktemp -d -- "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/pmev-send.XXXXXXXXXX")
readonly tmp
trap 'rm -rf -- "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
archive="$tmp/payload.tar"
limit=$((512 * 1024 * 1024))

# Include tar headers and padding in the limit. One extra byte detects overflow
# even when tar finishes before head closes the pipe.
unset TAR_OPTIONS
if ! tar --format=ustar --blocking-factor=1 --no-recursion --owner=0 --group=0 --mtime=@0 \
    -cf - -C "$artifact_dir" -- manifest.json SHA256SUMS pmev-images.tar.gz \
    | head -c "$((limit + 1))" > "$archive"; then
    echo "Cannot create bounded PMEV archive" >&2
    exit 1
fi
size=$(stat -c %s -- "$archive")
if (( size <= 0 || size > limit )); then
    echo "Invalid PMEV archive size" >&2
    exit 1
fi
digest=$(sha256sum < "$archive")
digest=${digest%% *}
[[ $digest =~ ^[0-9a-f]{64}$ ]] || exit 1
remote_command="pmev-docker-v1 $GITHUB_SHA $GITHUB_RUN_ID $GITHUB_RUN_NUMBER $GITHUB_RUN_ATTEMPT $size $digest"

export LC_ALL=C
host=${PMEV_DOCKER_STAGING_HOST:?}
user=${PMEV_DOCKER_STAGING_USER:?}
port=${PMEV_DOCKER_STAGING_PORT:?}
label='[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?'
[[ ${#host} -le 253 && $host =~ ^$label(\.$label)*$ ]]
if [[ $host =~ ^[0-9.]+$ ]]; then
    octet='(0|[1-9][0-9]?|1[0-9][0-9]|2[0-4][0-9]|25[0-5])'
    [[ $host =~ ^$octet(\.$octet){3}$ ]]
fi
[[ $user != root && $user =~ ^[a-zA-Z_][a-zA-Z0-9_-]{0,31}$ ]]
[[ $port =~ ^[1-9][0-9]{0,4}$ ]]
(( 10#$port <= 65535 ))

# The archive's private temporary directory is removed by the EXIT trap.
[[ ${PMEV_DOCKER_STAGING_SSH_KEY:?} =~ [^[:space:]] ]]
[[ ${PMEV_DOCKER_STAGING_SSH_KNOWN_HOSTS:?} =~ [^[:space:]] ]]
printf '%s\n' "${PMEV_DOCKER_STAGING_SSH_KEY//$'\r'/}" > "$tmp/key"
printf '%s\n' "${PMEV_DOCKER_STAGING_SSH_KNOWN_HOSTS//$'\r'/}" > "$tmp/known_hosts"
unset PMEV_DOCKER_STAGING_SSH_KEY PMEV_DOCKER_STAGING_SSH_KNOWN_HOSTS

# Recheck after approval and packaging. Do not print transport diagnostics.
[[ -n ${GH_TOKEN:?} ]]
head=$(timeout 30s gh api "repos/$GITHUB_REPOSITORY/git/ref/heads/dev" --jq .object.sha 2>/dev/null)
unset GH_TOKEN GITHUB_TOKEN
[[ $head == "$GITHUB_SHA" ]]
status=0
timeout --kill-after=30s 70m ssh -T -F /dev/null -i "$tmp/key" -p "$port" \
    -o BatchMode=yes -o IdentitiesOnly=yes -o IdentityAgent=none \
    -o StrictHostKeyChecking=yes -o UpdateHostKeys=no \
    -o GlobalKnownHostsFile=/dev/null -o UserKnownHostsFile="$tmp/known_hosts" \
    -o ClearAllForwardings=yes -o ForwardAgent=no -o ForwardX11=no \
    -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 \
    "$user@$host" "$remote_command" < "$archive" 2>/dev/null \
    | head -c 128 > "$tmp/receipt" || status=$?

if (( status == 0 )) && ! printf 'Docker staging verified %s\n' "$digest" | cmp -s - "$tmp/receipt"; then
    status=30
fi

case "$status" in
    0) echo 'PMEV staging verified' ;;
    10) echo 'PMEV staging refused the release' >&2 ;;
    20) echo 'PMEV staging reverted and verified the prior version' >&2 ;;
    *) echo 'PMEV staging result unknown. Check the host transaction before retrying.' >&2 ;;
esac
exit "$status"
