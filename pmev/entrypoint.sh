#!/bin/sh
set -eu
umask 077
fail() { echo "$1" >&2; exit 1; }

# Credentials are data. Never source shell code or import dispatch/bind settings.
case "${1:-}" in
    server) set -- pmev-server ;;
    shadow) set -- pmev-shadow serve ;;
    *) fail "expected server or shadow" ;;
esac
file=/etc/pmev/${1#pmev-}.env
[ -f "$file" ] && [ -r "$file" ] || fail "missing $file"
while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|\#*) continue ;; *=*) key=${line%%=*} ;; *) fail "expected NAME=VALUE" ;; esac
    case "$1:$key" in
        pmev-server:PM_VERIFY_ENVIRONMENT|pmev-server:PM_VERIFY_SUBMIT_TOKEN|\
        pmev-server:PM_VERIFY_RECEIPT_KEY|pmev-server:PM_VERIFY_HOST_URL|\
        pmev-server:PM_VERIFY_HOST_CALLBACK_TOKEN|pmev-server:PM_VERIFY_EDGE_CENTRAL_MEMBERS|\
        pmev-shadow:PM_SHADOW_L1_PRIMARY_URL|pmev-shadow:PM_SHADOW_L1_SUBMIT_TOKEN|\
        pmev-shadow:PM_SHADOW_L1_PRIMARY_RECEIPT_KEYS|pmev-shadow:PM_SHADOW_L1_CANDIDATE_TOKEN|\
        pmev-shadow:PM_SHADOW_L1_CANDIDATE_RECEIPT_KEYS) export "$line" ;;
        *) fail "unexpected setting in $file" ;;
    esac
done < "$file"

if [ "$1" = pmev-server ]; then
    # Match the pinned worker's delegation. Never mount the host cgroup tree.
    [ "$(cat /proc/self/attr/current)" = "pmev-worker (enforce)" ] || fail "AppArmor policy required"
    cg=/sys/fs/cgroup
    [ "$(cat /proc/self/cgroup)" = "0::/" ] && [ -w "$cg/cgroup.subtree_control" ] ||
        fail "writable private cgroup v2 required"
    [ "$(cat "$cg/memory.max")" != max ] && [ "$(cat "$cg/memory.swap.max")" = 0 ] ||
        fail "finite memory limit without swap required"
    mkdir "$cg/server"
    echo "$$" > "$cg/server/cgroup.procs"
    echo '+memory +pids' > "$cg/cgroup.subtree_control"
    # With umask 077 and no DAC override, transfer the directory last.
    chown 1000:1000 "$cg/server/cgroup.procs" "$cg/server/cgroup.threads" "$cg/server/cgroup.subtree_control" "$cg/server"
fi
exec setpriv --reuid=1000 --regid=1000 --clear-groups --no-new-privs -- "$@"
