# Chocolatey publisher control

This public control repository accepts one fixed eight-field source-release
dispatch on protected `main`, at the exact commit the source dispatched. It
independently verifies the source repository, release, dispatching workflow
commit, signed source tag, publication contract, and Chocolatey package before
claiming an idempotency record. The community feed API key is exposed only to
the final protected, no-checkout push job.

A `PREPARING` claim left by an interrupted run is resumed only by a retry that
carries the identical request identity (including `request_uuid`); a claim for
any different request or package fails closed and needs manual reconciliation.
A completed identical claim skips publication. A daily job, which can also
be run by hand, closes each `SUBMITTED` claim once the community feed shows
its version as `Approved`; claims in any other state stay open. Public
configuration policy is declared without operator IDs, fingerprints,
credentials, or provisioning evidence.

Publisher CI exercises the final PowerShell boundary with a mock Chocolatey
CLI. Real package submission is never used as a test path.
