#!/usr/bin/env bash
# One-time cutover, sourced after a healthy release under the deployment lock.
# Precondition: administrator has copied and verified the immutable files on
# the second SSD. Never delete source files or switch if anything has changed.
set -Eeuo pipefail
pending="$root/config/workspace.pending"
uuid=$(cat "$pending")
[[ $uuid =~ ^[a-f0-9-]{36}$ && ! -e "$workspace" && "$archive" = zoj-editor-archive ]]
[[ $uuid = "$(docker exec zoj-editor-preparation-tools-1 printenv EDITOR_TASKFS_POOL_UUID)" ]]
shared=("${compose[@]}" -f "$script_dir/compose.workspace.yaml")
"${shared[@]}" config --quiet
[[ $("${shared[@]}" run --rm --no-deps "$api" cat /data/.workspace-uuid) = "$uuid" ]]
# Reject stale copies before draining and again after stopping writes.
check_copy() {
    docker run --rm -i --network none --read-only --cap-drop ALL --entrypoint python \
        --mount "type=bind,src=$root/data,dst=/original,readonly" \
        --mount "type=volume,src=zoj-taskfs-pool-2bf54ee20e54af47bd7f7a47,dst=/copy,volume-subpath=editor-data,volume-nocopy,readonly" \
        "$EDITOR_API_IMAGE" -B - "$uuid" < "$script_dir/verify-workspace.py"
}
check_copy
restore_before_switch() {
    trap - ERR
    if [[ ! -f "$workspace" ]]; then
        "${compose[@]}" up -d --no-deps --no-build --wait "$api" "$new_worker"
        "${compose[@]}" kill -s SIGUSR2 "$new_worker"
        reload_gateways
    else
        echo 'Workspace is authoritative. Retain this mount during recovery.' >&2
    fi
    exit 1
}
trap restore_before_switch ERR
drain_worker "$new_worker"
"${compose[@]}" stop -t 60 "$new_worker" "$api"
check_copy
"${shared[@]}" up -d --no-deps --no-build --force-recreate --wait --wait-timeout 120 "$new_worker"
"${shared[@]}" exec -T "$new_worker" test -f /tmp/editor-worker-drained
mv "$pending" "$workspace"
"${shared[@]}" up -d --no-deps --no-build --force-recreate --wait --wait-timeout 120 "$api"
compose=("${shared[@]}")
reload_gateways
"${compose[@]}" kill -s SIGUSR2 "$new_worker"
wait_worker_active "$new_worker"
probe_routes "$backend_sha" "$frontend_sha"
trap - ERR
echo 'Editor workspace activated on the shared SSD.'
