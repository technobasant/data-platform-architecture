# CDC slice

Pass criteria are in [`THRESHOLDS.md`](THRESHOLDS.md), set before any run. This directory holds
a stand-in for the managed CDC service, the product's workload, the staging logic, the
reconciliation suite, and the runs that write [`../results/cdc-stage1.json`](../results/cdc-stage1.json)
(C1 to C5, C12) and [`../results/cdc-stage2.json`](../results/cdc-stage2.json) (C6 to C11).

Taking this over? Start with [`HANDOVER.md`](HANDOVER.md) (six exercises) and keep [`HANDOVER-LOG.md`](HANDOVER-LOG.md) open beside it.

## Results

Against the lab copy of the company's database (Postgres 17, 31.5 million events), at the
brief's peak of 12 events a second.

| # | Criterion | Result |
|---|---|---|
| C1 | lag p95 within 15 min | **pass**: p95 1.1 s, p50 0.58 s, max 1.11 s over 8,885 changes |
| C2 | crash mid-batch, nothing lost | **pass**: 0 of 10,579 lost; 29 duplicates in raw, 0 in staging |
| C3 | `last_seen_at` in no change record | **pass**: 0 of 31,937,655. Finding: all 3,060 updates that changed only `last_seen_at` still arrived, carrying `email` and `full_name` |
| C4 | the 90-day purge ignored | **pass**: 350,000 deletes in raw, the day's count in staging unchanged |
| C5 | Type 2 closed at commit time, personal columns kept | **pass**: 41 of 41. Finding: the product refuses a direct account delete (foreign key); the account's events stay behind it |
| C6 | an added column non-breaking | **pass** on `accounts` (accepted in 0.69 s, reached raw). Finding: a column added to `users` never reaches raw, because `users` is published with a column list |
| C7 | a rename breaking, quarantined | **pass**: decided 0.60 s after the first change; 231 changes held in `raw_changes` in `out/raw.duckdb`, with staging no longer applying `users` from the decision's log position, 0 loaded under the old mapping; other tables equal to the source |
| C8 | reconciliation both sides | **pass**: rows, 28 days of events (every day with events in the window), 24 months of invoices to the cent; 10 s; both deliberate breaks caught |
| C9 | cutover of one reader ≤ 15 min | **pass**: 22.8 s, reconciliation green up to a fixed time 40 s before the decision |
| C10 | rollback ≤ 5 min | **pass**: 5.8 s, same answers as before the cutover |
| C11 | slot lost, nothing lost | **pass**: no row's current state lost, every gap event arrived; 100 s from the new slot to a green suite (snapshot of 31.2 million rows 51 s). Finding: records changed twice in the gap keep only their last state (10 of 10 accounts, 10 of 10 users), and gap deletes are dated at the snapshot |
| C12 | WAL retained by a stopped slot | measured: 3.65 MB a minute, about 98 hours to the 20% alert per 100 GiB free |

Capture writes to `raw` once a second and confirms a position to the database every 5 s,
only after the write.

### Known limit of the stand-in

psycopg2 (2.9) moves the position it reports to the server's WAL end when a keepalive
arrives and the last message it received is at or below the last position capture
confirmed. The changes of a long transaction that overlapped later commits carry earlier
positions than those commits, so a keepalive in the middle of one could confirm it while
capture still holds it in memory, and a crash at that moment would lose it. At the default
`wal_sender_timeout` the server sends such a keepalive only after 30 s without a reply, and psycopg2 replies every 10 s
while capture reads, so it takes capture stalling for half a minute mid-transaction. No run
lost a change. The managed service replaces this process in the design.

What these feed is in [0002](../decisions/0002-cdc-from-the-product-database.md),
[0012](../decisions/0012-erasure.md), [0013](../decisions/0013-contracts-at-the-producer.md),
[8. Migration](../docs/08-migration.md#what-is-measured-and-what-is-not-yet),
[9. Operations](../docs/09-operations.md) and
[13. Quality attributes](../docs/13-quality-attributes.md).

| File | What it is |
|---|---|
| [`compose.yml`](compose.yml) | Postgres 17, project `dpa-cdc`, 2 CPUs and 4 GB, `127.0.0.1:55442`, `wal_level=logical` |
| [`publication.sql`](publication.sql) | publication `platform`: accounts, users (without `last_seen_at`), plans, events |
| [`pgoutput.py`](pgoutput.py) | decoder for the pgoutput protocol (version 1); no dependencies |
| [`capture.py`](capture.py) | creates the slot, copies the tables under its snapshot, streams changes to `out/raw.duckdb` |
| [`staging.py`](staging.py) | raw changes to `stg_users`, `stg_accounts` (Type 2), `stg_events`, `stg_plans` (DuckDB) |
| [`workload.py`](workload.py) | the product's writes at 12 events a second, and the scripted deletes, plan changes and purge |
| [`run.py`](run.py) | the stage 1 phases below, and `results/cdc-stage1.json` |
| [`run2.py`](run2.py) | the stage 2 phases (C6 to C11), and `results/cdc-stage2.json` |
| [`contract_check.py`](contract_check.py) | capture's check of each new column list against the committed contract (`datacontract breaking`) |
| [`reconcile.py`](reconcile.py) | the reconciliation suite: rows, events per day, invoice totals |
| [`reports.py`](reports.py) | three reports answered from the replica or the platform, one config line to switch |

## Running it

```bash
uv sync --group cdc
docker compose -f cdc/compose.yml up -d --wait
uv run --group cdc python -m cdc.run            # load, setup, c1, c2, c4c5, c12, report: about 30 minutes
uv run --group cdc python -m cdc.run --quick    # the same with short windows, to rehearse (writes out/cdc-stage1-quick.json)
uv run --group cdc python -m cdc.run setup c1   # named phases only
uv run --group cdc python -m cdc.run2 fresh c6 c7        # stage 2: schema changes against the contract
uv run --group cdc python -m cdc.run2 reload c8 c9 c11   # reconciliation, cutover and rollback, slot lost
uv run --group cdc python -m cdc.run2 report             # results/cdc-stage2.json
docker compose -f cdc/compose.yml --profile replica stop   # leave the stack stopped, not deleted (replica included)
```

`load` drops the stack's own volume and loads `baseline/` again (about a minute), so a run starts
from the same rows; the scripted operations run once per load. Everything a run writes goes to
`cdc/out/` (ignored by git). Capture and staging can also be run by hand:

```bash
uv run --group cdc python -m cdc.capture        # stop with Ctrl-C or SIGTERM (table below); SIGKILL is the crash test
uv run --group cdc python -m cdc.staging        # needs capture stopped (DuckDB takes one writer)
```

### Operating it by hand

The steps the runs script, for when you drive the slice yourself:

| To | Run | Notes |
|---|---|---|
| start capture | `uv run --group cdc python -m cdc.capture` | in its own terminal, or in the background; it runs until stopped |
| see capture's progress | read `cdc/out/capture.status.json` | `state` is `streaming` once the initial copy is done |
| drain capture | `uv run --group cdc python -m cdc.workload marker` | prints `{"xid": N}`; capture has drained when N is in `recent_xids` in the status file. Do not wait for `pg_current_wal_lsn()`: on an idle primary the confirmed position never reaches it |
| stop capture cleanly | Ctrl-C in its terminal, or `pkill -TERM -f "python -m cdc.capture"` | `uv run` starts two processes, uv and python; the signal reaches python either way. Capture flushes, confirms its position and prints `stopped`. Wait for it to exit before you build staging (DuckDB takes one writer) |
| rebuild staging from raw | `uv run --group cdc python -m cdc.staging` | capture stopped first |
| reconcile up to a fixed time | `uv run --group cdc python -m cdc.reconcile --as-of <ISO time>` | `"all_green": true` when every check is equal; without `--as-of`, stop the writes first. It writes `stg_invoices` into `out/staging.duckdb`, so that file's modified time is the reconcile's, not the staging build's |
| start the replica | `docker compose -f cdc/compose.yml --profile replica up -d replica` | ready when `select pg_is_in_recovery()` is true on port 55443, about 20 s; check `pg_last_xact_replay_timestamp()` has passed your as-of time |
| run the reports | `uv run --group cdc python -m cdc.reports run --as-of <ISO time> --days 7` | prints who answered and a digest per report; use the same `--days` on both sides |
| switch the reader | `uv run --group cdc python -m cdc.reports set-reader platform` (or `replica`) | the whole switch is this one line in `cdc/out/reports.json` |
| recover a lost slot | `uv run --group cdc python -m cdc.capture --resnapshot` | creates the slot again and copies every table. Then, in order: wait for `"state": "streaming"` in the status file; run `cdc.workload marker` and wait for its xid in `recent_xids` (the marker is itself one no-op write); stop capture; `cdc.staging`; `cdc.reconcile` |
| write the product's load | `uv run --group cdc python -m cdc.workload steady --seconds 1800` | 12 events a second |

Not built: releasing a table that capture quarantined after a breaking change. The quarantine
is rebuilt from `contract_decisions` in `out/raw.duckdb` each time staging is built, and the
design leaves the release to the migration agreed with the producer
([0013](../decisions/0013-contracts-at-the-producer.md)).

## Tests

```bash
uv run pytest -q tests/test_cdc_pgoutput.py     # decoder, byte fixtures; no Docker, no extra packages
uv run --group cdc pytest -q tests/test_cdc_staging.py
```
