#!/usr/bin/env bash
# Build both candidates from one pinned Edge tree. Only server uses Daemon files.
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
daemon_root=$(cd -- "$script_dir/.." && pwd)
source_repo=${1:-${PMEV_SOURCE:-"$daemon_root/../ProofMesh-Edge-Verifier"}}
revision=$(python3 -B "$script_dir/pin.py")
if [[ ${PMEV_REVISION-$revision} != "$revision" || $(git -C "$source_repo" cat-file -t "$revision") != commit ]]; then
    echo "Expected the pinned Edge commit from pmev/edge.sha" >&2
    exit 1
fi

suffix=
if [[ ${GITHUB_ACTIONS:-} == true || -n ${GITHUB_RUN_ID:-} || -n ${GITHUB_RUN_ATTEMPT:-} ]]; then
    if [[ ! ${GITHUB_RUN_ID:-} =~ ^[1-9][0-9]{0,18}$ || ! ${GITHUB_RUN_ATTEMPT:-} =~ ^[1-9][0-9]{0,18}$ ]]; then
        echo "Invalid GitHub run identity" >&2
        exit 1
    fi
    suffix="-r$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
fi
server_tag="proofmesh-daemon:pmev-server-$revision$suffix"
worker_tag="proofmesh-local/pmev-worker:$revision$suffix"

stage=$(mktemp -d)
server=$server_tag
worker=$worker_tag
if [[ -z $suffix ]]; then
    # A failed manual rebuild must not leave a new server with an old worker.
    server+="-${stage##*/}"
    worker+="-${stage##*/}"
fi
cleanup() {
    if [[ -z $suffix ]]; then
        docker image rm "$server" "$worker" >/dev/null 2>&1 || true
    fi
    rm -rf -- "$stage"
}
trap cleanup EXIT
git -C "$source_repo" archive --format=tar "$revision" | tar -xf - -C "$stage"
printf '%s\n' "$revision" > "$stage/UPSTREAM_REVISION"

image_id() {
    local metadata id
    metadata=$(docker image inspect --format \
        '{{.Id}} {{.Os}}/{{.Architecture}} {{index .Config.Labels "org.opencontainers.image.revision"}}' "$1") || return 1
    id=${metadata%% *}
    if [[ ! $id =~ ^sha256:[0-9a-f]{64}$ || $metadata != "$id linux/amd64 $revision" ]]; then
        echo "Unexpected image ID, platform or revision for $1" >&2
        return 1
    fi
    printf '%s\n' "$id"
}

build=(docker buildx build --pull --platform linux/amd64 --load --provenance=false
    --label "org.opencontainers.image.revision=$revision")
"${build[@]}" --tag "$server" --build-arg "PMEV_REVISION=$revision" \
    --build-context "daemon=$daemon_root" --file "$script_dir/Dockerfile" "$stage"
server_id=$(image_id "$server")
"${build[@]}" --tag "$worker" --file "$stage/deploy/docker/Dockerfile" "$stage"
worker_id=$(image_id "$worker")
if [[ $server_id == "$worker_id" ]]; then
    echo "Server and worker image IDs must differ" >&2
    exit 1
fi

# Publish the complete pair only after both loaded images have passed inspection.
if [[ -z $suffix ]]; then
    docker image tag "$server" "$server_tag"
    docker image tag "$worker" "$worker_tag"
fi
settings=("PMEV_REVISION=$revision" "PMEV_SERVER_IMAGE=$server_tag" "PMEV_WORKER_IMAGE=$worker_tag"
    "PMEV_SERVER_ID=$server_id" "PMEV_WORKER_ID=$worker_id")
printf 'export %s\n' "${settings[@]}"
if [[ -n ${GITHUB_ENV:-} ]]; then
    printf '%s\n' "${settings[@]}" >> "$GITHUB_ENV"
fi
