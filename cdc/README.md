# CDC slice

Pass criteria are in [`THRESHOLDS.md`](THRESHOLDS.md), set before any run. This directory holds
stage 1 (C1 to C5 and C12): a stand-in for the managed CDC service, the product's workload, the
staging logic, and the run that writes [`../results/cdc-stage1.json`](../results/cdc-stage1.json).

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
uv run --group cdc python -m cdc.run --quick    # the same with short windows, to rehearse
uv run --group cdc python -m cdc.run setup c1   # named phases only
uv run --group cdc python -m cdc.run2 fresh c6 c7        # stage 2: schema changes against the contract
uv run --group cdc python -m cdc.run2 reload c8 c9 c11   # reconciliation, cutover and rollback, slot lost
uv run --group cdc python -m cdc.run2 report             # results/cdc-stage2.json
docker compose -f cdc/compose.yml stop          # leave the stack stopped, not deleted
```

`load` drops the stack's own volume and loads `baseline/` again (about a minute), so a run starts
from the same rows; the scripted operations run once per load. Everything a run writes goes to
`cdc/out/` (ignored by git). Capture and staging can also be run by hand:

```bash
uv run --group cdc python -m cdc.capture        # stop with SIGTERM; SIGKILL is the crash test
uv run --group cdc python -m cdc.staging        # needs capture stopped (DuckDB takes one writer)
```

## Tests

```bash
uv run pytest -q tests/test_cdc_pgoutput.py     # decoder, byte fixtures; no Docker, no extra packages
uv run --group cdc pytest -q tests/test_cdc_staging.py
```
