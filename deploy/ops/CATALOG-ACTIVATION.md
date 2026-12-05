# One coordinated Editor activation

This ops-only branch uses the ordinary Main deployment coordinator. It does
not contain or deploy application changes. It requires a later, explicit Root
GO and an approved plan; the committed preparation plan cannot execute.

The backend source is exactly Main `6e0651760d02d2bef44d9098fb5625aee0a82509`.
Its tree equals the fully tested feature run `47491199372`. Main repeat run
`47508014274` also passed its tests, real sandboxes and four-helper gate, then
failed only because the owned recovery hold was retained. Its deployment job
`145652762793` has an empty maintenance-origin variable. Re-running that job
would use the publicly gated URL and fail its external route probe. No CI
cancellation or permanent variable change is part of this activation.

The activation guard re-reads the Main ref, both immutable commit trees, the
exact successful feature CI and all required jobs. It verifies that the hold
handoff plan has the same Root proof and target. Only then may the existing
handoff implementation remove the exact approved hold under `deploy.lock`.
The workflow checks out the exact Main into a separate directory, runs the
normal optional-frontend verification and Problems stage, then calls the
unchanged Main `deploy/deploy-main.sh`. Normal finish/rollback steps are kept.
Only that invocation receives the documented maintenance gateway origin
`http://10.10.10.118:8090`; the public all-method maintenance gate stays active.

The old writer containers are already stopped before this transaction. The
normal coordinator does not mark a nonexistent running old worker as drained,
so its recovery does not resume that old worker. The original API containers
are not automatically started by that recovery path. The exact stopped
preimage is verified by the handoff before release. A deployment failure still
requires Root reconciliation; this workflow does not recreate a hold or start
an old generation itself.

Backend activation uses the legitimate `editor-backend` production runner and
`editor-backend-production` concurrency group. A later frontend activation
must use its own legitimate `editor-frontend` runner and production concurrency
while preserving the same maintenance origin and normal frontend delegate.
Frontend Main promotion and activation are permitted only after the backend
is healthy and Root has supplied the corresponding explicit authorization.
