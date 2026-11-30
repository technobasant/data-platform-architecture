# CDC and migration slice: pass criteria, set before the first run

Written 2026-11-30, before any code in this folder ran. A result that misses a threshold is
reported as a miss; the threshold is not moved afterwards. The design under test is
[0002](../decisions/0002-cdc-from-the-product-database.md) (capture),
[0007](../decisions/0007-history-for-attributes-facts-read-against.md) (history),
[0013](../decisions/0013-contracts-at-the-producer.md) (contracts),
[0014](../decisions/0014-quality-gates.md) (reconciliation) and
[8. Migration](../docs/08-migration.md) (cutover and rollback).

The lab stands in for the managed CDC service with a capture process that reads the same
logical-replication stream (`pgoutput`, a publication with a column list) and writes every
change, with its log position, to an append-only raw layer. What it measures is the
platform's side of the contract: what arrives, how deletes and schema changes are handled,
how the two sides are reconciled, and how long the way forward and the way back take. It
does not measure a vendor's throughput.

| # | What | Pass |
|---|---|---|
| C1 | Lag, commit on the primary to the change in `raw`, at the brief's event rate | p95 within the contract's 15 minutes; reported with p50, p95 and max |
| C2 | Crash of the capture process mid-batch, restart from the slot's confirmed position | 0 changes lost; duplicates removed by log position; 0 left in `staging` |
| C3 | Column list: `users.last_seen_at` | absent from every change record |
| C4 | The product's 90-day purge of `events` | arrives as deletes in `raw`; per-day event counts in `staging`, for days already purged, never fall (the check in 0002) |
| C5 | A user deleted, an account deleted, an account changing plan | the Type 2 row is closed in every case, with the change's commit time; personal columns are left to the erasure job, not blanked by the CDC delete |
| C6 | An additive schema change (a nullable column added) | reaches `raw`; the contract check reports it as non-breaking; `staging` keeps running |
| C7 | A breaking schema change (`users.email` renamed, as in the contract fixture) | the contract check reports it as breaking before `staging` reads it; `users` stops in quarantine, the other tables keep running; 0 rows loaded under the wrong mapping |
| C8 | Reconciliation, both sides | rows per table equal once lag has drained; events per day equal for the last 90 days; invoice totals per month equal to the cent; time the whole suite takes |
| C9 | Cutover of one reader: drain, final reconciliation, switch | 15 minutes or less from the decision to switch to the reader answering from the new side, with every check green |
| C10 | Rollback of the same reader | 5 minutes or less to answer from the replica again, with the same answers as before the cutover |
| C11 | The slot lost: drop it, recreate it, re-snapshot, resume | no change lost between the snapshot and the resumed stream; the time is measured, and sets the target that [13. Quality attributes](../docs/13-quality-attributes.md) lists as not measured |
| C12 | The capture process stopped while the product keeps writing | WAL retained by the slot, per minute, measured; the time to reach the 20%-of-free-storage alert at the brief's disk is derived from it |

A reader's switch in the lab is a configuration change in a small report runner, so C9 and
C10 time the work around the switch (draining, reconciling, verifying), which is what takes
the time in production too. The waves' calendar estimates in [8. Migration](../docs/08-migration.md)
are not tested here.
