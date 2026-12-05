# Editor catalog quiescence — source preparation only

The plan defaults to **inspect** with mutations disabled. No source push,
workflow dispatch, Docker operation, signal, stop, or production change has
been performed by this preparation. Existing catalog-readiness files are
unchanged. The approved private readiness topology is represented only by its
SHA256; private container IDs are not committed.

The workflow runs only on the dedicated ops branch, on the existing backend
production runner and its production concurrency group. It also holds the
same existing `/srv/zoj-editor/config/deploy.lock` as normal deployments and
backups. It never invokes deploy-main, Compose up/down, builds, migrations,
record normalization, rejudging, restore, or writer resume.

## Explicit phases

1. `inspect-only-no-signals-no-stop`: fresh exact container preimage, PG READ
   ONLY counts, config hashes and backup capacity. No server backup/hold is
   created. Root reviews the encrypted report.
2. To authorize `quiesce`, Root must separately review/update the plan's phase,
   mutation approval, operation nonce, verified active ingress nonce/proof SHA,
   and explicit GO reference. A changed runtime topology requires a new
   approved readiness preimage, not a guessed replacement.
3. `private-preimage-backed-up`: exclusive persistent0700 directory under
   `backups/catalog-quiesce-<nonce>`, config copies/full container preimages
   mode0600. The currently resolved settings are CAS checked throughout.
4. Stable PG zero precedes a durable, exclusive **recovery-required** marker.
   The worker receives USR1; a fresh ready marker and drained marker prove its
   job/export/mail threads are idle. PG jobs/exports and local outbox work must
   still be zero. Terminal partial exports and externally queued mail are
   preserved, never cancelled or rewritten.
5. Stop only the approved old `api`, `api-blue`, `api-green` full container IDs.
   Then repeat PG zero and worker idle checks, and stop the one approved worker.
   `docker stop --time -1` avoids forced SIGKILL. The controller has a bounded
   deadline; on timeout only its Docker CLI is terminated, never the target
   application. An uncertain stop retains the hold and requires Root review.
6. `backup-original-history-intent`: after all six possible old writer services
   are stopped, repeat direct PG zero and no-other-client checks. The running
   `db` container stays unchanged. One exported REPEATABLE READ / READ ONLY PG
   snapshot is shared by `pg_dump --format=custom` and the original-column row
   hashes for `revisions`, `jobs`, `folder_package_exports`. Revision identity
   is the original `(problem_id, number)` composite key. The custom dump keeps
   owner/ACL metadata and must pass `pg_restore --list`. Row hashes are computed
   by PostgreSQL SHA256 over its UTF8 row JSON with fixed UTC/ISO settings.
   Original columns/keys are recorded for later subset verification; new rows
   or additive columns must not be mistaken for rewriting original evidence.
7. `quiesced-awaiting-explicit-root-handoff`: final stopped/zero/no-client checks
   pass. Server dump/history/config backups persist under0700/0600. The report
   contains their paths/hashes/counts, not plaintext source rows or credentials.

On success **and** on failure the exact owned recovery-required marker stays.
A process crash also leaves its durable phase. Nothing automatically starts
old writers or sends USR2. Before the separately approved normal main backend
coordinator runs, Root must reconcile the matched Core/API/runtime generation,
all remaining readiness/backup gates and any queued deployment jobs, then
remove only this exact owned marker under deploy.lock using its reported nonce
and SHA. The normal coordinator's existing recovery behavior is not modified.

This is Editor-only quiescence. Core waiting/running/live leases and late-writer
checks for Contest/Problems/private relays remain separate required steps.
In-flight ingress accepted before the gate may arrive late; a nonzero post-stop
count is a failure requiring matching old-generation completion, not automatic
cancellation/requeue or migration. No blob file tree is scanned or modified.
The ops code only reads the database/config and controls the approved writers;
it does not run any future application migration.

## Privacy and validation limits

Only CMS ciphertext is uploaded. Runner temporary plaintext is removed, while
server backups/journal/hold remain for recovery. Errors expose only type/static
codes in the encrypted report; Docker/PG stderr is private. Existing deployment
files, credentials, data mounts, frontends, gateway, DB and execution images
are not changed.

Pure tests cover topology CAS, unknown/active work, stable-zero ordering,
USR1→idle→API stop→worker stop, post-stop connections, failure hold retention,
no automatic resume, private exclusive files, streaming snapshot framing,
explicit original composite keys, and inspect-only default workflow behavior.
They do not claim a production stop, live PG snapshot/dump, disk capacity or
backup restoration has run. Root must validate the initial encrypted inspect
phase before authorizing the operational phase.
