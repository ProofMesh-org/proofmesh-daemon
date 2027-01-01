#!/usr/bin/env bash
set -euo pipefail

readonly revision=97289e40be681a65684522691770319feed0cd66
readonly script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly daemon_root="$(cd -- "$script_dir/.." && pwd)"
source_repo=${1:-${PMEV_SOURCE:-"$daemon_root/../ProofMesh-Edge-Verifier"}}
image="proofmesh-daemon:pmev-server-$revision"
platform=linux/amd64

if ! git -C "$source_repo" cat-file -e "${revision}^{commit}" 2>/dev/null; then
    echo "The local verifier checkout does not contain required commit $revision: $source_repo" >&2
    exit 1
fi

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
git -C "$source_repo" archive --format=tar "$revision" | tar -xf - -C "$stage"
printf '%s\n' "$revision" > "$stage/UPSTREAM_REVISION"

docker buildx build \
    --pull \
    --platform "$platform" \
    --load \
    --tag "$image" \
    --build-arg "PMEV_REVISION=$revision" \
    --build-context "daemon=$daemon_root" \
    --file "$script_dir/Dockerfile" \
    "$stage"

printf 'Built %s from ProofMesh-Edge-Verifier %s (%s)\n' "$image" "$revision" "$platform"
