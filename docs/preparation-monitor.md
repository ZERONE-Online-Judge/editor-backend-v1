# Preparation service monitoring

The controller records its slot occupancy and up to 24 incidents in the
zoj-editor-preparation-status volume. The API mounts only this volume
read-only for monitoring. It has no access to the preparation RPC socket,
tool inputs, outputs, credentials or control files through this interface.
The internal Core admin bridge exposes the aggregate counters and the
oldest 64 queued and running Editor jobs. The Admin proxy requires
`judge.queue.view`.

Deploy the tested Editor image to the API and the separate tools stack.
Use the updated compose.preparation.yaml with the existing storage override,
pinned tool images, pool UUID and resource settings. Drain preparation requests
before replacement. Confirm the existing RPC health check succeeds and the
status file updates every three seconds. The controller uses a dedicated
persistent status volume. Keep it during rollbacks.

When workspace cleanup blocks admission, the controller waits for all tools
and requests to leave, then for six quiet seconds. The standard recovery
routine runs only if no workspace or unrecognised registry entry remains.
It retries up to three times with a thirty-second interval. It never tries
to remove unknown workspaces or terminate processes. A new RPC health
check must succeed to close an incident. The monitor does not resubmit
failed jobs or retry publication requests.

If the monitor reports a blocked workspace, inspect the existing workspace
registry, TaskFS helper logs and owner leases. Resolve ownership through
the standard cleanup workflow. Do not manually delete registry records.
A heartbeat older than twenty seconds is stale. Check the controller
process and status volume if the RPC probe succeeds but stats stay stale.
