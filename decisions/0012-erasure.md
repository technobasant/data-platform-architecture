# 0012. Erasure: delete by key, then let every copy of the old version expire inside 30 days

- Status: Accepted
- Date: 2026-10-19
- Deciders: security and compliance lead, CTO; proposed by the architect
- Evidence: dpa_erasure_time_travel, dpa_erasure_after_retention, dpa_erasure_uniform, cdc_lastseen_resent, sf_erasure_time_travel

## Context

The data processing agreement commits to erasing a person's data within 30 days of a
request, everywhere it is held. A table format that can be restored to last week
([0015](0015-restore-points.md)) also still holds last week's rows: a delete is not an
erasure until every earlier version that contains the row is gone. On Snowflake, permanent
tables add 7 days of Fail-safe after Time Travel, which no customer can shorten.

## Decision drivers

- Q10: erased within 30 days, and provably.
- Q9: tables restorable for 7 days.
- Raw layers keep every delivery for audit ([0003](0003-files-immutable-loads-by-key.md)).

## Options

| | Inside 30 days | Restore still possible for 7 days | Provable |
|---|---|---|---|
| Delete rows, keep default retention | ◐ depends on the platform's defaults | ✔ | ✘ old versions not checked |
| Keep no history (no time travel) | ✔ | ✘ | ✔ |
| Pseudonymise at ingestion, erase the key map only | ✔ | ✔ | ◐ only if no direct identifier is ever stored |
| **Delete by person and account key in every layer, keep history windows short enough that old versions expire inside 30 days, then prove it** | ✔ | ✔ | ✔ |

## Decision

Accepted after the proof of concept measured the timeline on both platforms (criterion 4 of
[0005](0005-databricks-or-snowflake.md),
[11. Proof of concept](../docs/11-proof-of-concept.md#erasure-through-time-travel)). On
Snowflake, which 0005 chose, a request is beyond the customer's recovery within 14 days and
beyond anyone's within 21:

- Personal data is kept to staging and named marts, with identifiers in a small set of
  tables keyed by `user_id`.
- An erasure deletes by key in every layer, including raw, within 7 days of the request.
- Every table's history window is set so that a version containing a deleted row is
  unrecoverable by day 30. On Snowflake that is Time Travel at the 7 days
  [0015](0015-restore-points.md) needs, then Fail-safe's fixed 7: the erasure job runs
  weekly, and 7 + 7 + 7 is 21. Raw tables that can be reloaded from source may be transient,
  which drops the Fail-safe week; marts stay permanent.
- A proof query, run after day 30, searches every table and every reachable version for the
  person's identifiers and records the result.

## Consequences

- Restores are limited to the history window: 7 days is the floor set by Q9, and the
  ceiling is what erasure leaves.
- `raw` holds more copies of a person's e-mail and name than their real changes: every
  update to `users` re-sends the published columns, including the updates that only move
  `last_seen_at` ([0002](0002-cdc-from-the-product-database.md)). Deleting by key in `raw`
  covers them; the cost is the size of the rewrite, not a gap.
- A CDC delete closes the person's Type 2 row and leaves its columns as they were; only the
  erasure job blanks them, so a deleted user is not the same as an erased one. Deleting an
  account in the product leaves its events behind (nothing ties `events` to `accounts`), so
  an erasure keyed by account must reach `events` too.
- On Databricks, a `DELETE` alone erases nothing: with deletion vectors it rewrites no file,
  and every earlier version returns the rows. The weekly erasure job deletes and runs
  `REORG … APPLY (PURGE)`; `VACUUM` runs daily, on its own schedule, and once the table's
  retention has passed it removes the files a purge left behind, after which time travel to
  the earlier versions is refused. At the default 7-day retention, a request is
  unrecoverable within 15 days at the most: 7 days to the weekly job, 7 days of retention,
  and at most 1 day more for the daily `VACUUM` to run.
- On the format chosen in [0006](0006-open-format-in-the-clients-account.md), Delta with
  UniForm, deletion vectors are refused, so the `DELETE` itself rewrites the files and no
  purge is needed; time travel still returned every deleted row until the retention passed
  and `VACUUM` ran. The same 15 days hold, with one step fewer.
- On Snowflake, Time Travel returned every deleted row until the table's retention ended and
  refused afterwards; a permanent table then keeps 7 days of Fail-safe that only Snowflake
  can recover from. With the 7-day retention [0015](0015-restore-points.md) needs, a request
  is beyond the customer's recovery within 14 days and anyone's within 21. Transient tables
  have no Fail-safe; they suit raw layers that can be reloaded from source, not marts.
- Backups outside the platform (exports, the old S3 dumps of deleted events) are in scope,
  and the old dumps are deleted when the platform holds the history.

## Revisit when

A proof query after day 30 finds a person's identifiers; the restore window of 0015 grows
past 7 days; or tables move to Snowflake-managed Iceberg, the format
[0006](0006-open-format-in-the-clients-account.md) sets, whose erasure timeline was not
measured. Also when Fail-safe is first seen running out: that it ends after 7 days is
documented, not measured.

## Evidence

<!-- evidence:start -->
- **100 of 100** rows of an erased user still returned by time travel after DELETE and after REORG … APPLY (PURGE). Databricks SQL 2026.39 on Free Edition: a Delta table with deletion vectors; DELETE wrote 8 deletion vectors and rewrote 0 files; REORG APPLY (PURGE) rewrote 8 files; VERSION AS OF the version before the delete still returned every row, also after VACUUM at the default 7-day retention. Source: [data-platform-architecture/results/poc-databricks.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-databricks.json)
- **refused** time travel to the version before the delete, once the table's deleted-file retention had passed and VACUUM had run. The table's delta.deletedFileRetentionDuration set to 1 hour for the test, VACUUM run after it passed; Databricks answered DELTA_UNSUPPORTED_TIME_TRAVEL_BEYOND_DELETED_FILE_RETENTION_DURATION. VACUUM RETAIN 0 HOURS was refused (DELTA_VACUUM_RETENTION_PERIOD_TOO_SHORT). Source: [data-platform-architecture/results/poc-databricks.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-databricks.json)
- **8 files** rewritten by deleting one user's rows from a UniForm table, which refuses deletion vectors; time travel still returned all 100 rows until the retention passed. Databricks SQL 2026.39 on Free Edition: a Delta table with delta.enableIcebergCompatV2 and Iceberg as a universal format; creating it with deletion vectors failed with DELTA_ICEBERG_COMPAT_VIOLATION.DELETION_VECTORS_SHOULD_BE_DISABLED; DELETE removed 8 files and added 1; time travel refused only after a 1-hour retention and VACUUM. Source: [data-platform-architecture/results/poc-databricks.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-databricks.json)
- **3,060 of 3,060** updates that changed only users.last_seen_at that still arrived in raw, each carrying email and full_name; the column list keeps the column out, not the change. The publication lists users' columns without last_seen_at; 0 of 31,937,655 change records carried last_seen_at, but an update sends every published column whichever one changed. Staging opens a version only when a published column changes, so the copies stop at raw. Source: [data-platform-architecture/results/cdc-stage1.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/cdc-stage1.json)
- **100 of 100** rows of an erased user still returned by Snowflake Time Travel after DELETE; refused once the table's retention was set to 0, after which a permanent table keeps 7 days of Fail-safe. Snowflake Enterprise 10.42: a permanent and a transient table with 1-day retention, DELETE of one user's 100 rows, BEFORE the delete returned all 100; with DATA_RETENTION_TIME_IN_DAYS = 0 Time Travel answered 000707; the storage metrics then held 10,240 bytes in Fail-safe for the permanent table and none for the transient one; that Fail-safe ends after 7 days is documented, not measured. Source: [data-platform-architecture/results/poc-snowflake.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-snowflake.json)
<!-- evidence:end -->
