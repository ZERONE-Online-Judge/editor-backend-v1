# One owned Editor hold handoff — source preparation only

This independent operation does not change the inspect/quiesce plan or its
approval. It defaults to `inspect` with mutations and release disabled.
Inspection now runs every owned-hold, persistent backup/hash, old-stopped
topology, DB identity, original config and direct PG zero check under deploy.lock,
then retains the exact hold. It performs no unlink, writer start or DB write.
The plan pins actual terminal quiescence evidence and target backend main
`6e0651760d02d2bef44d9098fb5625aee0a82509`. The Root proof is explicitly an
inspection reference; qualified twelve-node readiness/current Core canary and
release approval are not inferred from it. Its workflow runs
only on `ops/catalog-handoff-20261205`, on the same production backend runner
and concurrency group. No push, workflow execution or hold release is part of
source preparation.

The handoff uses the same existing `config/deploy.lock`. Root must first
independently approve the coordinated Core, all twelve agents, migrations,
CI, backups and ingress gates and review queued normal deploy jobs. The plan
requires the Root proof SHA256, equal target_main_sha/target_backend_main_sha
SHA40 fields, operation nonce,
exact owned hold hash, exact terminal quiesced-journal hash and exact original
history-manifest hash. Separate plan pins cover dump bytes/hash, original config
hashes, table rowhash counts, stopped-topology hash and DB identity hash; no
private container IDs or environment values are included in the plan. These are explicit approved inputs. This controller
does not query GitHub or infer global rollout readiness from Editor alone.

Under that lock it validates all of the following before unlinking anything:

- The hold is an exclusive0600, current-UID regular file. Its exact JSON body
  identifies the approved quiescence nonce and private backup folder.
- The exclusive0700 backup folder and approved journal end in
  `quiesced-awaiting-explicit-root-handoff`. The final journal precedes the
  quiesce main function setting its report's `passed` flag. Its approved hash
  and terminal phase are used, while Root separately verifies final CMS PASS.
- The original custom PG dump, original history manifest and all three
  original-column rowhash files still have their approved hashes and sizes.
  Row counts, table scopes and original composite revision keys are checked.
  No blob tree, application data source or user source is read.
- Both live config files match their original hashes and private copies. The
  original running DB container and postmaster are unchanged. Every exact old
  API/worker container remains present and stopped, with identical images.
- Two direct READ ONLY PG observations show no active jobs/exports/local mail
  or other PG clients. No normal API queue endpoint is used.
- The hold's content and device/inode identity are rechecked immediately
  before its one `unlink`; its parent directory is then fsynced.

It starts no writer or deployment, changes no database, restores nothing,
removes no backup and does not replace an absent or changed hold. Existing
coordinator behavior is unchanged. Repeated handoff without a hold fails.
A later release requires approved_phase=handoff, mutations_approved=true and
release_approved=true plus a separate Root GO. After release Root must
separately launch only the approved normal main job.
Clearing the hold permits queued coordinators once the lock is released, so
Root's queued-job and target-main review is a required external gate.

Any uncertainty before unlink leaves the hold. An unlink/fsync/report failure
after the unlink is recorded as an uncertain release, with no automatic
marker recreation or writer resume; Root must reconcile the exact state before
any subsequent deployment. Plaintext reports remain0600 and only CMS is
uploaded. Runner temporary report files are removed, persistent server backups
remain.

Pure tests exercise real temporary backup files, content/inode/hash tampering,
changed DB/writer state, late PG work, replay refusal, approval validation and
lock exclusion. They do not claim a production hold release or live PG check.
