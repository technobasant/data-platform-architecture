# 15. One field, end to end: a user's e-mail address

For the security and compliance lead and the data lead. The data processing agreement
promises that a person's data is erased within 30 days, copies included (Q10). The assistant
makes the same promise for questions and answers (A11 in the
[AI platform architecture](https://github.com/technobasant/ai-platform-architecture)). This page follows one
personal field, `users.email`, from the product database through analytics to the
assistant's answer. For every copy it says:

- who reads it;
- how tenant access and masking apply;
- how long it is kept and how it is erased;
- whether that was measured or only designed;
- who owns it, and what risk is left.

The measurements come from three places:

- The CDC lab's erasure drill ([`cdc/erasure_drill.py`](../cdc/erasure_drill.py)). It deletes
  three users in the product database (Postgres 17, a primary and a streaming replica),
  captures the deletes, erases the users from `raw` and `staging`, and proves the result
  ([`results/cdc-erasure.json`](../results/cdc-erasure.json)).
- The proof of concept on Databricks and Snowflake
  ([11. Proof of concept](11-proof-of-concept.md)).
- The assistant's retention and erasure drill
  ([0013 in the AI platform architecture](https://github.com/technobasant/ai-platform-architecture/blob/main/decisions/0013-conversation-retention.md)).

## The path

| # | Where the e-mail is | Who reads it | Tenant scope and masking | Kept | Erased by | Measured or designed |
|---|---|---|---|---|---|---|
| 1 | The product database, table `users` | the product; the CDC slot | the product's own | while the user exists | the product's delete; its file keeps the bytes until the table is rewritten | measured in the lab: no row left. The file scan found none of the deleted addresses, against 1 for a live user, so how long a deleted row's bytes stay was not shown |
| 2 | Its write-ahead log, and the read replica | replication and CDC | none | until later writes recycle the segment | nothing: recycling | measured in the lab: 3 of 3 erased addresses still in a WAL file on the primary and on the replica after the erasure; recycling not measured here |
| 3 | RDS backups and point-in-time recovery | nobody, until a restore | none | the RDS backup window | expiry | designed; not measured on RDS |
| 4 | `raw`, the change history | the platform's jobs | the platform role only | 25 months | delete by key and by the exact address, then rewrite the files | measured in the lab: 0 rows left; a DuckDB file kept deleted rows' bytes through delete, checkpoint and vacuum until it was rewritten (6 copies, then 0) |
| 5 | `stg_users`, the identity table | `cs_user_contacts`; the erasure job | masked for every role but customer success, by the tag ([11](11-proof-of-concept.md)) | while the account is active, one row per user, overwritten | rebuilt from `raw` | measured in the lab: 0 rows left; 2 or 3 copies of each address in the file before, 0 after the rebuild |
| 6 | `history` and `marts` | analysts, BI, the assistant | row filter on `account_id` for every role acting for a customer | — | nothing to erase: no column holds the address | a mart column tagged `personal` fails the build ([0017](../decisions/0017-personal-data-in-one-place.md)) |
| 7 | Table versions | anyone who can time-travel the table | as the table | 7 days of Time Travel, then 7 of Fail-safe | expiry | measured: 100 of 100 rows returned until the retention ended; Fail-safe's end is documented, not measured ([0012](../decisions/0012-erasure.md)) |
| 8 | The off-account backup vault | nobody, until a restore | none | 14 days | expiry; after a restore, the erasure log is re-applied before anyone reads | designed ([0015](../decisions/0015-restore-points.md)); not drilled |
| 9 | The assistant's answer | the customer | runs as the customer's role under row-level security: 0 of 28 attacks returned another account's rows | — | nothing to erase: marts hold no address, and a question about personal data is declined | measured in the AI repo |
| 10 | The assistant's traces, review queue and recorded responses, if a customer types the address | support | per account | 30 days | delete the user's own; replace the address in other users' with `[erased]`; rewrite | measured: 0 records left holding it; 4 of 4 mentions written another way survived erasure and expire at 30 days |
| 11 | The model provider | the provider | — | the provider's terms | the contract | not measured: a contract setting |

Copies 1 to 3 belong to the product. The platform's erasure job does not reach them, so the
product's own deletion has to cover them.

## What the erasure drill measured

The drill ([`results/cdc-erasure.json`](../results/cdc-erasure.json)) took 7 minutes for
three users, each with one e-mail address and two names over time:

1. **The product deletes them.** Capture carries the deletes into `raw`; staging closes their
   rows and keeps the e-mail and name on them, because a delete record carries only the key.
2. **The erasure job runs** (`python -m cdc.erase`, 63 s). It deletes their changes from `raw`
   by `user_id` and by the exact address and name, about 5 s a user, and rebuilds staging
   from `raw` (46 s).
3. **The proof.** Every column of every table in `raw` and staging is searched for the
   addresses and names, and for rows keyed to the users: **0 rows**. Before the job each
   user had 2 such rows in `raw`, 3 in staging and 3 keyed rows in `raw`. The proof's own
   records hold keys only, and the ticket files that name the users are removed after it.
4. **The files.** A row-level delete leaves the bytes. In a DuckDB control file with
   compression off, the deleted values were still there after `DELETE`, `CHECKPOINT` and
   `VACUUM` (6 copies) and gone only after the database was copied into a new file. So the
   job ends by rewriting `raw`: the lab's 4.1 GB took 10 s, with every table's row count
   equal. `raw` itself is compressed, so a byte scan finding nothing in it proves nothing on
   its own; the row-level proof and the control carry that. Staging is rebuilt, so its file
   is new: 2 or 3 copies of each address before, 0 after.
5. **What the job does not reach.** Each address was still in a write-ahead-log file on the
   product's primary and on its replica after everything above. That copy, and the
   product's backups, go only when later writes recycle the segment and the backups
   expire.

The proof of concept measured the next copy, the table versions, on both platforms: time
travel returned all 100 of an erased user's rows until the retention ended
([0012](../decisions/0012-erasure.md)).

## Who owns it

- **Accountable owner of the field:** product engineering, the data owner for the product's
  tables ([7. Security and governance](07-security-and-governance.md#operating-model)). It
  classifies `email` as personal and approves who may read it.
- **Running an erasure:** the data steward is accountable and confirms the proof; the
  platform team runs the job (the RACI in
  [7. Security and governance](07-security-and-governance.md#raci)). The same request goes to
  the assistant's trace store, whose erasure runs in the same 7 days.
- **Accepting what is left:** the security and compliance lead, who decided
  [0012](../decisions/0012-erasure.md) and the assistant's 0013.

## Residual risk

| Risk | Bounded by | Owner |
|---|---|---|
| The product database's write-ahead log, replica and backups still hold the address after the product deletes the user | the WAL until later writes recycle the segment, not measured on the product database; backups by the RDS backup window | product engineering |
| Snowflake keeps a permanent table's deleted rows 7 days in Fail-safe, recoverable by Snowflake only | 21 days from the request at the most ([0012](../decisions/0012-erasure.md)) | security and compliance lead |
| A restore from the backup vault brings erased rows back | the erasure log is re-applied before anyone reads; not drilled yet | platform team |
| A customer types the address another way ("at", "dot") or names the person by first name or surname alone | those records expire at 30 days | security and compliance lead |
| The model provider keeps the question | the provider's terms, a contract setting | security and compliance lead |

## Not measured yet

- WAL recycling and backup expiry on the product database itself; the recycling was
  measured on the assistant's trace store only (32 MB of later writes).
- A restore from the backup vault followed by the erasure log.
- The erasure timeline on Snowflake-managed Iceberg, the format
  [0006](../decisions/0006-open-format-in-the-clients-account.md) sets.
- The model provider's retention.

---

[← 14. The platform decision](14-platform-decision.md) · [README](../README.md) · [16. The investment recommendation →](16-investment-recommendation.md)
