#!/usr/bin/env bash
# Keep credentials out of shell traces, command arguments and migration children.
set +x
set -euo pipefail
umask 077
: "${PROOFMESH_DATABASE_URL:?PROOFMESH_DATABASE_URL is required}"
unset PROOFMESH_RUST_HOST_TOKEN PROOFMESH_TOKEN
exec python /opt/proofmesh/host/start.py
