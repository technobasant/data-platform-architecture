# 17. The first 90 days after the decision

For the CTO and the data lead. Day 0 is the platform decision in week 6
([10. Roadmap](10-roadmap.md)); day 90 falls in week 19. Each period says what is done, by
whom, what it waits on, what it costs to run, how it is rolled back, and the point at which
the CTO says go on or stop. The weeks come from the roadmap and are estimates; the lab
rehearsed the capture, reconciliation and cutover, not the calendar
([8. Migration](08-migration.md#what-is-measured-and-what-is-not-yet)).

## Days 1–30 (weeks 6–10): the platform exists, empty and governed

| | |
|---|---|
| **Work** | contract, the data processing agreement and the security review complete; the company's EU account set up by Terraform: roles, the classification tags, masking and row access policies, budgets with alerts at 50, 80 and 100% ([9. Operations](09-operations.md#what-is-watched)); the proof's day and its isolation tests re-run in that account; Openflow and the stage-2 store priced; the restart window agreed with product; the WAL alarm wired to the product's on-call |
| **People** | the architect and the analytics engineer; the analyst keeps the replica's reporting running; procurement, legal and the security lead for the contract and the review |
| **Waits on** | legal and procurement; the security review; product engineering for the window and the alarm |
| **Run cost** | the warehouse wakes only for the re-measurement: cents a day on the proof's measured rate |
| **Rollback** | nothing in production uses the platform; stopping costs what was billed |
| **Go at day 30 if** | the isolation tests pass in the EU account with 0 rows of another account returned; the re-run day bills no more than twice the proof's $0.10 (a threshold set here, before the run); the priced total, Openflow included, stays inside the budget; the quotes leave the tie-break as it was ([16](16-investment-recommendation.md#if-the-cost-the-staffing-or-the-residency-changes)). Otherwise stop and re-run 0005's rule on what changed |

## Days 31–60 (weeks 10–14): wave 1 starts

| | |
|---|---|
| **Work** | the restart of the primary and CDC on ([0002](../decisions/0002-cdc-from-the-product-database.md)); the Stripe files; the star schema; the backfill of events older than 90 days from the S3 exports, reconciled by each file's row count; reconciliation running daily against the replica ([8. Migration](08-migration.md#running-both)) |
| **People** | the analytics engineer leads; the two data engineers start in week 12 and take over the CDC slice through the six exercises in [`cdc/HANDOVER.md`](../cdc/HANDOVER.md), about three hours; product engineering for the restart |
| **Waits on** | the restart window; the hires (R9's trigger is month 4); the SOC 2 audit window opens in month 3, so the replica's personal roles, done in stage 0, are what auditors see until the platform's own controls complete by month 5 |
| **Run cost** | rising toward month 4's figure as the daily build runs; the spend alert fires at 80% of pro-rata (R5) |
| **Rollback** | drop the slot: capture stops and the product is unaffected; no dashboard has moved yet, so nobody reads the platform |
| **Go at day 60 if** | capture has run since the restart with the WAL alarm tested once; reconciliation runs daily and every difference is either fixed or explained; both engineers have started, or R9 is raised and the dates in [16](16-investment-recommendation.md) move |

## Days 61–90 (weeks 14–19): wave 1 done, finance moving

| | |
|---|---|
| **Work** | wave 1's exit: reconciliation green or explained for 10 consecutive days; wave 2 begins: finance dashboards and the board-pack exports run side by side, each moving after 10 working days matched and its owner's sign-off; a walkthrough with the CFO of every invoice whose plan the change history moved (R3) |
| **People** | the data team of four; finance; the CFO for sign-off |
| **Waits on** | finance's time for the side-by-side checks and the walkthrough |
| **Run cost** | about $710–1,000 a month by month 4 ([10. Roadmap](10-roadmap.md#months-613-stage-2-and-the-assistant)) |
| **Rollback** | point a moved dashboard back at the replica, which keeps its reporting role until 4 weeks after the last dashboard moves; rehearsed at 5.8 s for one reader ([8. Migration](08-migration.md#cutover-and-rollback)) |
| **Go at day 90 if** | wave 1 has exited; the first finance dashboards have moved or are inside their 10 days; the bill is under 80% of pro-rata; the CFO has not withheld sign-off on revenue by plan. The month-end close signed off from the platform, wave 2's exit, comes in week 20, just after day 90 |

## What the CTO watches across the 90 days

- **The product's p95 and the WAL alarm.** The platform's one dependency on the product is
  the slot; if the alarm fires, the slot is dropped before the product is put at risk (R1).
- **Spend against pro-rata**, monthly, re-projected from the billed month (R5).
- **The hires** (R9) and **the CFO's trust in revenue by plan** (R3): the two risks most
  likely to move the calendar.
- **Every question the new engineers ask** that the docs should have answered, logged in
  [`cdc/HANDOVER-LOG.md`](../cdc/HANDOVER-LOG.md) and fixed in the docs, not answered twice.

---

[← 16. The investment recommendation](16-investment-recommendation.md) · [README](../README.md) · [18. The first assessment →](18-first-assessment.md)
