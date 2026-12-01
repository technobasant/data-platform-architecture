# Handover: the CDC and migration slice

You are taking over the lab in this folder. It rehearses how the product's Postgres reaches
the platform by change data capture ([0002](../decisions/0002-cdc-from-the-product-database.md)),
how the two sides are reconciled, and how one reader is cut over and rolled back
([8. Migration](../docs/08-migration.md)). It also holds the runbooks for a lost slot and a
producer's breaking change ([9. Operations](../docs/09-operations.md)). The pass criteria were
set before the first run and are in [`THRESHOLDS.md`](THRESHOLDS.md); the measured results are
in [`README.md`](README.md). A capture process in this folder stands in for the managed CDC
service the design chooses.

You know Postgres, SQL and Python. You have not seen this repo. The exercises below are the
work you are taking over, in the order it usually comes up. Use the repo's docs and code to do
them. Each exercise says what the end state is, not how to reach it.

How the handover runs:

- A facilitator sits with you. Ask them only when you are stuck after reading the docs, and
  say which doc you read.
- The facilitator logs every question in [`HANDOVER-LOG.md`](HANDOVER-LOG.md), with the doc
  that should have answered it. A question is not a mark against you. It is how the docs get
  better.
- Where [`THRESHOLDS.md`](THRESHOLDS.md) sets a time limit, the exercise says so. The clock
  starts when you decide to act, not when you start reading.
- All commands run from the repo root.

## Before you start

You need:

- Docker with the Compose plugin. The primary is limited to 4 GB and 2 CPUs and the replica to
  2 GB and 1 CPU ([`compose.yml`](compose.yml)), so give Docker at least 8 GB.
- [uv](https://docs.astral.sh/uv/). It installs Python 3.11 or later on its own.
- Ports 55442 and 55443 free on 127.0.0.1.
- Network on the first run: Docker pulls `postgres:17-bookworm`, and capture's contract check
  fetches `datacontract-cli` 1.2.6 through `uvx`.
- Disk: after the exercises the primary's volume is about 9.6 GB, the replica's about 5.3 GB
  and `cdc/out/` about 4.3 GB. Keep 30 GB free.
- Time: about 3 hours for all six exercises, with the facilitator's questions included.

Set-up:

```bash
uv sync --group cdc
uv run pytest -q tests/test_cdc_pgoutput.py     # the decoder's tests; no Docker needed
```

`uv sync --group cdc` removes any package that is not in `cdc` or the default `dev` group, such
as the packages of another group you installed earlier (`baseline`, `poc`, `snowflake`). In a
shared environment, skip it: `uv run --group cdc ...`, which the commands below use, installs
what it needs and removes nothing. Or run `uv sync --group cdc --inexact`.

You do not start the stack for E1. The run's `load` phase runs `docker compose down -v`, then
`up -d --wait` ([`run.py`](run.py), `phase_load`), in a quick run as in a full one. A run also
deletes the files in `cdc/out/` before it starts, so keep your notes outside that folder.

When you stop for the day, leave the stack stopped, not deleted:

```bash
docker compose -f cdc/compose.yml --profile replica stop
```

Without `--profile replica`, `stop` leaves the replica running once you have started it. To
bring the primary back the next day, run `docker compose -f cdc/compose.yml up -d --wait`; it is
healthy when `docker compose -f cdc/compose.yml ps` says so. Never run `down -v` yourself: it
deletes the database, and the `load` phase of a run does that already.

## Exercises

### E1. Bring the stack up from nothing and run the quick rehearsal

**Goal.** A running stack, and a rehearsal of the stage 1 criteria that you ran yourself.

**Do.** Run the stage 1 rehearsal with short windows, not the 30-minute run. It starts the
stack itself. Read [`README.md`](README.md#running-it) first.

**Done when.** This prints `True [('C1', True), ('C2', True), ('C3', True), ('C4', True), ('C5', True), ('C12', None)]`
(C12 is a measurement, so it has no pass):

```bash
uv run --group cdc python -c "import json; d = json.load(open('cdc/out/cdc-stage1-quick.json')); print(d['quick_rehearsal'], [(c['id'], c['pass']) for c in d['criteria']])"
```

The run deletes and recreates the primary's database and empties `cdc/out/` before it starts.
A quick run writes its result to `cdc/out/`, so `results/cdc-stage1.json`, the full run's
numbers, stays as it is.

**Time.** No limit set. The run itself takes about 9 minutes. Expected for the exercise: 15 to
25 minutes with the set-up and first pulls.

### E2. Find a planted break

**Goal.** Know what the reconciliation suite checks, and read its output.

**Do.** The facilitator has made staging differ from the product's database in one place.
Run the reconciliation suite. Say which check caught the difference, and where: which table,
day or month, and what the two sides hold. Reading: [8. Migration, Running both](../docs/08-migration.md#running-both),
and the header of [`reconcile.py`](reconcile.py). Do not rebuild staging before you answer: that
would remove the break.

**Done when.** From the suite's own output you can tell the facilitator the name of each check
that reports `"equal": false`, the table, day or month it points at, and the source and staging
values. The checks are the suite's three top-level keys, `rows`, `events_per_day` and
`invoices`; `"equal"` also appears at lower levels inside them. The output shows
`"all_green": false`. You do not need to fix anything.

**Time.** No limit set. Expected: 20 minutes. The suite itself takes 5 to 12 seconds.

### E3. Cut over one reader

**Goal.** Move one reader from the old side to the platform, and show it answers the same.

**Do.** The reader is the report runner in [`reports.py`](reports.py). It answers three reports
from the replica now. Decide whether you may move it, by the rule in
[8. Migration](../docs/08-migration.md#cutover-and-rollback) and [`THRESHOLDS.md`](THRESHOLDS.md)
(C9 and the paragraph under the table). In the lab that rule is C9: the reconciliation suite
is green for a fixed time, and each of the three reports has the same digest from the replica
and from the platform. The 10 working days side by side and the owner's sign-off in
[8. Migration](../docs/08-migration.md#cutover-and-rollback) cannot be rehearsed here, and the
line you write should say so. Write one line saying which rule you applied and what you saw.
If the rule is not met, do not switch: say what you did instead. If it is met, switch the
reader and show a report answered by the platform.

Choose the fixed time (`--as-of`) a minute or more in the past, and one the replica has
replayed past. Use the same `--as-of` and `--days` for every report run, before and after the
switch. The commands (start the replica, start, drain and stop capture, staging, reconcile,
set-reader) are in the table in [`README.md`](README.md#operating-it-by-hand). The replica
reader needs a physical standby,
which is not started by default. The product keeps writing while you work; the facilitator
starts it. Your clock starts when you say you have decided, and stops at the first
`cdc.reports run` that prints `"answered_from": "platform"`. In the lab capture stays stopped
after the switch, so the platform answers from a fixed state; in production capture keeps
running and the switch happens with staging current.

**Done when.**

- Before the switch, `uv run --group cdc python -m cdc.reconcile --as-of <time>` printed
  `"all_green": true` for a fixed time you chose.
- After the switch, `uv run --group cdc python -m cdc.reports run --as-of <time>` prints
  `"answered_from": "platform"`, and its `digests` equal the digests the replica gave for the
  same time and window before the switch.
- The elapsed time from your decision is 15 minutes or less.

**Time.** 15 minutes ([`THRESHOLDS.md`](THRESHOLDS.md), C9).

### E4. Roll back

**Goal.** Know the way back, and that it works.

**Do.** Return the same reader to the replica. Show it gives the same answers as before the
cutover. Time yourself from your decision to the first report the replica answers.

**Done when.**

- `uv run --group cdc python -m cdc.reports run --as-of <time>` (the same time and window as in
  E3) prints `"answered_from": "replica"`.
- Its `digests` equal the digests from before the cutover.
- The elapsed time is 5 minutes or less.

**Time.** 5 minutes ([`THRESHOLDS.md`](THRESHOLDS.md), C10).

### E5. The slot is lost

**Goal.** Recover capture after the slot has gone, and know what the recovery cannot give back.

**Do.** The facilitator tells you that capture has stopped and that the replication slot no
longer exists, as after a failover. The product kept writing. Recover raw and staging by the
runbook in [9. Operations](../docs/09-operations.md#the-cdc-slot-stalls-or-is-lost) and the
`--resnapshot` row of the table in [`README.md`](README.md#operating-it-by-hand), and show
that the platform and the product agree again. Then write down what the docs say is lost in the
gap, and what you would record about it. The lab has no `audit` table, so put the gap's start
and end in your answer. In the lab, read the start as the newest `commit_ts` in `raw_changes`
in `cdc/out/raw.duckdb` among rows whose `op` is not `S` or `R`, before you start the
re-snapshot (its copy carries the snapshot's time). The end is the `taken_at` in the
`resnapshot_done` line, which capture prints and keeps in `capture_log`.

**Done when.**

- With the product's writes stopped and capture stopped,
  `uv run --group cdc python -m cdc.reconcile` prints `"all_green": true`.
- Your written answer says what the re-snapshot cannot recover, in the words of the runbook.

**Time.** No limit set. The lab measured 113 s from the new slot to a green suite
([`README.md`](README.md), C11). Expected: 30 minutes for the exercise. Note your own time
from the new slot to the green suite.

### E6. A producer renames a column

**Goal.** Know what capture does when the product ships a breaking change, and what is yours
to do next.

**Do.** The product team renames `users.email` to `email_address` in production and the
change ships. Write, in a few sentences: what capture does, from the moment of the first change
under the new name; what happens to the `users` table, to the other tables and to the changes
that arrive meanwhile; and what you do next. Reading:
[9. Operations, A producer wants a breaking change](../docs/09-operations.md#a-producer-wants-a-breaking-change),
[0013](../decisions/0013-contracts-at-the-producer.md), and the C7 row in
[`README.md`](README.md). A written answer is enough; E6 needs no run. If you want to see it
happen, the lab reproduces it. It reloads the baseline, so it ends the state of the earlier
exercises, and it starts with `docker compose down -v`, which also deletes the replica's volume:

```bash
uv run --group cdc python -m cdc.run2 fresh c7   # then read cdc/out/s2-c7.json
```

**Done when.** The facilitator has your written answer. It names the check that decides, the
table that stops, what the other tables do, where the held changes are kept, and who approves
what.

**Time.** No limit set. Expected: 20 minutes for the written answer; 10 more if you run C7.

## Facilitator notes

### Rules

- Answer only when asked. Do not hint, and do not offer a command the docs do not give.
- Log every question in [`HANDOVER-LOG.md`](HANDOVER-LOG.md) when it is asked: what was asked,
  which doc should have answered it, and the change made to that doc afterwards. A question you
  answered by pointing at a file is still a doc gap if the file was hard to find.
- Log every error the engineer hits, with the command and the message.
- The clock for E3 and E4 starts when the engineer says they have decided, and stops at the
  first report answered by the other side. It keeps running while they ask you something.
- Do not edit the docs during an exercise. Make the changes after, and list them at the end of
  the log.
- Copy the log for each handover. Leave `HANDOVER-LOG.md` blank.

### State at the start of each exercise

| Exercise | State |
|---|---|
| E1 | Set-up done as in "Before you start". No stack yet: E1's run starts it. Nothing else run. |
| E2 | E1 finished. Capture stopped, staging built, the suite green (check it first). The plant is made (below). |
| E3 | E2 finished, staging still holding the plant. Replica not started. Capture stopped. The facilitator starts the product's writes. |
| E4 | E3 finished. The writes keep going. |
| E5 | E4 finished. The facilitator has stopped the writes, started capture, then makes the slot loss (below). |
| E6 | Any state. |

### E2: plant a break

Capture and staging must not be running (DuckDB takes one writer). One missing event, which
stays in `out/staging.duckdb` until staging is rebuilt:

```bash
uv run --group cdc python -c "import duckdb; c = duckdb.connect('cdc/out/staging.duckdb'); print(c.execute('delete from stg_events where event_id = (select max(event_id) from stg_events) returning event_id').fetchall())"
```

One cent on one invoice. `perturb` is an argument of `reconcile.suite`; the command line of
`cdc.reconcile` does not expose it. The plant does not survive: each run of the suite writes the
Stripe stand-in again from the source and loads it over `stg_invoices`. So the facilitator runs
the suite once with it and hands over the output:

```bash
uv run --group cdc python -c "
import json, duckdb
from cdc import reconcile
s = reconcile.suite(duckdb.connect('cdc/out/staging.duckdb'), perturb=\"update stg_invoices set amount_usd = amount_usd + 0.01 where invoice_id = (select min(invoice_id) from stg_invoices)\")
print(json.dumps(s, indent=1, default=str))"
```

A correct answer, for the missing event: `all_green` is false and two checks are red.
`events_per_day` lists the day of the newest event under `mismatched`, for example
`{"day": "2026-12-01", "source": 2884, "staging": 2883}`. `rows` is red because of
`tables.events`: staging holds 350000 rows the product has purged (`purged_rows_in_staging`),
and once those are taken out the source is one row higher. `invoices` is equal. For the one
cent: only `invoices` is red, and its `mismatched` has one entry, the month of the lowest
invoice id, for example `{"month": "2026-03", "source": [3147, "520753.00"], "staging": [3147, "520753.01"]}`.
`grand_total_staging` is `grand_total_source` plus 0.01. `rows` and `events_per_day` are
equal.

### E3: start the writes, and what a correct run looks like

Before the engineer starts, in another terminal:

```bash
uv run --group cdc python -m cdc.workload steady --seconds 1800 --phase handover
```

It writes 12 events a second for half an hour. Kill it with Ctrl-C when E4 is done.

A correct run, in this order (the lab's own version is `phase_c9` in [`run2.py`](run2.py)):

1. The replica is started: `docker compose -f cdc/compose.yml --profile replica up -d replica`.
   It is ready when `pg_is_in_recovery()` is true on port 55443, about 20 s.
2. Capture is started and caught up (`uv run --group cdc python -m cdc.capture`; its progress
   is in `cdc/out/capture.status.json`). The engineer's staging still holds the plant.
3. A fixed time is chosen a minute or more in the past, and the replica has replayed past it
   (`pg_last_xact_replay_timestamp()`).
4. `cdc.reports run --as-of <time>` on the replica gives the "before" digests.
5. The decision. Capture is drained: `python -m cdc.workload marker` writes one no-op change
   and prints `{"xid": N}`; capture has drained when N is in `recent_xids` in
   `cdc/out/capture.status.json`. Then capture is stopped (Ctrl-C or SIGTERM), staging rebuilt
   (`python -m cdc.staging`) and the suite run with `--as-of`
   (`python -m cdc.reconcile --as-of <time>`): all three checks equal.
6. `python -m cdc.reports set-reader platform`, then `cdc.reports run --as-of <time>`: it says
   `"answered_from": "platform"` and its digests match step 4.

The rule the engineer should state: the suite is green for a fixed time and the three reports
agree on both sides, as in C9. The 10 working days of side-by-side running and the owner's
sign-off in [8. Migration](../docs/08-migration.md#cutover-and-rollback) cannot be rehearsed in
the lab, and a good answer says so. If the engineer runs the suite before rebuilding staging,
they see it red from the plant; the right move is to rebuild from raw and run it again, not to
switch.

Timings in the verification run, with a 7-day window and the commands scripted: 24 s from the
decision to the first report answered by the platform (drain 1 s, staging rebuild 10 s, suite
13 s). By hand it takes longer, which is the point of the 15-minute limit.

Common wrong turns to log, not to prevent: reports run with different `--days` before and
after, so the digests differ; an as-of the replica has not replayed yet; staging built while
capture still holds the DuckDB file.

### E4: what a correct run looks like

`python -m cdc.reports set-reader replica`, then `cdc.reports run --as-of <same time>` with the
same `--days`. `"answered_from": "replica"`, same digests as step 4 of E3. Adding `--answers`
prints the answers themselves, for a full comparison. The lab took 6.6 s with the 90-day window;
the verification run took under 1 s with a 7-day window. Stop the writes (Ctrl-C in the
workload's terminal) when E4 is done.

### E5: cause the slot loss

The writes are stopped. Start capture and let it catch up on what E3 and E4 left behind: wait
for `"state": "streaming"` in `cdc/out/capture.status.json`, run `python -m cdc.workload marker`,
and wait for the xid it prints to appear in `recent_xids` there. Stop capture with Ctrl-C, as
`phase_c11` in [`run2.py`](run2.py) does, then drop the slot:

```bash
docker compose -f cdc/compose.yml exec -T primary psql -U postgres -Atc "select pg_drop_replication_slot('platform_slot')"
```

The command prints an empty line. Check the slot is gone with
`docker compose -f cdc/compose.yml exec -T primary psql -U postgres -Atc "select count(*) from pg_replication_slots where slot_name = 'platform_slot'"`,
which prints `0`.

Then make the gap. Write for about three minutes, and change ten accounts twice, so the runbook's
claim can be checked:

```bash
uv run --group cdc python -m cdc.workload steady --seconds 180 --phase gap &
docker compose -f cdc/compose.yml exec -T primary psql -U postgres -Atc "update accounts set plan_id = plan_id % 4 + 1, updated_at = now() where account_id between 201 and 210"
sleep 10
docker compose -f cdc/compose.yml exec -T primary psql -U postgres -Atc "update accounts set plan_id = plan_id % 4 + 1, updated_at = now() where account_id between 201 and 210"
docker compose -f cdc/compose.yml exec -T primary psql -U postgres -Atc "delete from users where user_id in (401, 402, 403)"
wait
```

Note the time before and after: those are the gap's start and end. Do not use
`cdc.workload script`: its choices are fixed and the quick rehearsal has already used them.
Hand the engineer the stopped stack. Starting `python -m cdc.capture` now fails with
`the slot is gone: start with --resnapshot to recreate it and copy again`.

A correct run: `python -m cdc.capture --resnapshot`, waited until streaming (the lab's copy of
31.2 million rows took 55 s), a marker as above and a wait for its xid, capture stopped,
`python -m cdc.staging`, then `python -m cdc.reconcile` with `"all_green": true`. In the
scripted verification run that took about 110 s from the new slot to the green suite, as the
runbook says (113 s). Step by step from the README's table, unscripted, it took about 150 s. Waiting for the primary's
`pg_current_wal_lsn()` instead of a marker does not work here: on an idle primary the confirmed
position never reaches it, and the wait ran 8 minutes until a write arrived. Log it if the
engineer tries.

A correct answer on what is lost, from [9. Operations](../docs/09-operations.md#the-cdc-slot-stalls-or-is-lost):
not lost are any row's current state and any event. Lost is history inside the gap. A record
changed twice shows only its last state: accounts 201 to 210 have one version in `stg_accounts`
since the gap began, not two. A delete is dated at the snapshot, not at its commit: users 401 to
403 have `valid_to` equal to the snapshot's `taken_at` (the `resnapshot_done` line capture prints, also
in its `capture_log` table), which is later than the real deletes. The gap's start and end should be
recorded so a report over that window can say so.

### E6: a correct answer

- Capture checks every new column list before the first change under it: pgoutput sends a
  Relation message, capture builds an observed contract from it and runs `datacontract breaking`
  against [`models/contracts/product-database.odcs.yaml`](../models/contracts/product-database.odcs.yaml)
  ([0013](../decisions/0013-contracts-at-the-producer.md), [`contract_check.py`](contract_check.py)).
- A rename is breaking. The decision is `quarantine`, recorded in `contract_decisions` in
  `cdc/out/raw.duckdb` with the log position of the first change.
- Capture keeps appending `users` changes to raw, so none is lost. Staging stops applying
  `users` from that position. The other tables keep loading. In the lab: decided 0.63 s after
  the first change, 231 changes held, none loaded under the old mapping.
- Next, per [9. Operations](../docs/09-operations.md#a-producer-wants-a-breaking-change) and
  0013: this is a migration to agree with the producing team, not something to patch in
  staging. The producer adds the new column, backfills, consumers move, the old column goes in a
  later version. Releasing the quarantined table is the migration the data owner approves
  (product engineering, for the product's tables: [7. Security and governance, RACI](../docs/07-security-and-governance.md#raci)).
  The shipped rename also means the producer's CI check did not stop it, which is worth raising.
- How a quarantined table is released is not built in the lab; [`README.md`](README.md#operating-it-by-hand)
  says so. A good answer notices it and does not invent a release step.

### After the handover

```bash
docker compose -f cdc/compose.yml --profile replica stop
```

Fill in the end of the log, "Doc changes made because of this handover", and make those changes
on a branch.
