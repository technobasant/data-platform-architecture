# 16. The investment recommendation, for the CTO

One page for the CTO's review at week 6, with the CFO and the data lead in the room. It asks
for a decision and says what that decision buys, what is already proven, how to back out, and
what would change it. Figures link to where they were measured or modelled; the few
judgements are labelled as such.

## The ask

1. **Sign for Snowflake, Enterprise edition, in the company's EU region**
   ([14. The platform decision](14-platform-decision.md)). Modelled at list price: $962 a
   month at today's volume, $1,924 at 12 months and $3,858 at 36; with the operations time
   the cost model adds, $2,062, $3,024 and $4,958 ([4. Options](04-options.md#cost)). The
   budget is $15,000 a month. Pay as you go, with no capacity commitment until one month has
   been billed on real use (a judgement: one measured day is not a month).
2. **Keep the two data engineers starting in week 12.** The roadmap's waves 2 to 4 are sized
   for four people ([10. Roadmap](10-roadmap.md)); a late hire stretches them (R9).
3. **Book product engineering for three things:** one restart of the primary in an agreed
   window, the WAL alarm on their on-call rota, and the event stream for stage 2 from
   month 6 ([0002](../decisions/0002-cdc-from-the-product-database.md),
   [risks](risks.md)).
4. **Price the CDC service before signing.** Snowflake's Openflow connector for Postgres is
   generally available (gen 1; gen 2 is in Public Preview), but neither it nor the stage-2 store is in the cost model above.

## Why now

The BI tool's reports on the primary take the product's p95 from 40 ms to 525 ms; 3 of 35
long reports finished on the replica, the rest cancelled
([0001](../decisions/0001-analytics-off-the-product-database.md)). Monthly snapshots miss
533 of 570 account changes in a year, and an account table that keeps only the current plan
puts 15.1% of a year's revenue on the wrong one
([0002](../decisions/0002-cdc-from-the-product-database.md)). Two enterprise prospects want
SOC 2 Type II and a data processing agreement, and the assistant is due within twelve months
([1. Brief](01-brief.md#why-now)).

## What it buys

| By | What the company has | Platform bill (modelled) |
|---|---|---|
| Month 4 | finance on the platform (wave 2): revenue by plan from the change history; the first month-end close signed off by the CFO follows in week 20 | about $710–1,000 a month |
| Month 6 | stage 1 done: no BI query on the product's database, the replica's reporting role retired, an erasure drill passed | |
| Month 10 | stage 2 done: the in-product usage page off the primary | about $1,430–2,000 a month |
| Month 13 | stage 3: the assistant on governed tables | model costs in the [AI architecture](https://github.com/technobasant/ai-platform-architecture) |

## Already proven, before any money is spent

- **The numbers.** The dbt project built on Snowflake, Databricks and DuckDB with revenue by
  plan identical to the cent ([14](14-platform-decision.md)).
- **The move and the way back.** One reader cut over in 23 s and rolled back in 5.8 s against
  a 15-minute limit; the reconciliation suite caught both deliberate breaks, one cent on one
  invoice and one missing event ([8. Migration](08-migration.md#what-is-measured-and-what-is-not-yet)).
- **Erasure.** 0 rows left holding three erased users' e-mail or name, the files rewritten
  ([15. One field, end to end](15-one-field-end-to-end.md)); on Snowflake, beyond the
  customer's recovery in 14 days and anyone's in 21 ([0012](../decisions/0012-erasure.md)).
- **Governance as code.** One tag-driven policy masked every personal column; Terraform owned
  8 of 8 governance objects on Snowflake ([11. Proof of concept](11-proof-of-concept.md)).
- **The bill.** On Snowflake, a day's build and reports kept the warehouse awake 70 s and
  billed $0.10.

## How to back out

- **Before CDC is on (weeks 6–10):** nothing in production depends on the platform. Walking
  away costs what was billed; that is why no commitment comes before a billed month.
- **CDC:** dropping the replication slot stops capture at any point; the product is
  unaffected ([8. Migration](08-migration.md#cutover-and-rollback)).
- **Each dashboard:** it moves only after 10 working days matched and its owner's sign-off,
  and goes back by pointing it at the replica, which keeps its reporting role until 4 weeks
  after the last dashboard moves ([8. Migration](08-migration.md#cutover-and-rollback)).
- **Leaving Snowflake later:** the models and contracts ran on both platforms unchanged in
  logic, so a move costs the ingestion and the policies, not the models.

## If the cost, the staffing or the residency changes

**Cost.** The 36-month vendor bill leaves 3.9 times headroom in the budget, 3.0 times with
operations time. A budget cut to $5,000 a month still holds at 36 months, before the CDC
service and the stage-2 store, which are not yet priced; below that, the lever is how long
the warehouse stays awake ($3 a month woken once a day against $1,390 awake through working
hours, [11](11-proof-of-concept.md)), not the platform. The choice itself is
narrow: Snowflake won a tie on a 36-month bill 3.7% below Databricks' ($3,858 against
$4,001). If the quotes close that gap, re-run 0005's rule on the quotes before signing; after
signing, the bill is not a reason to move.

**Staffing.** The platform needs 0.1 of an engineer to run in the cost model; Databricks
0.15, the self-run Trino option a whole one. A smaller team changes the calendar, not the
choice: without the two hires by month 4 (R9's trigger), waves 2 to 4 stretch and stage 2
moves, and the dates in this page move with them. The calendar for a team of two has not been
re-planned.

**Residency.** The data stays in one EU region; the assistant's model calls are the one
proposed exception, inside the EU ([below](#open-before-month-10)). The Snowflake half of the proof ran in
another AWS region priced at EU rates, so the day's bill and the isolation tests are re-run
in the company's EU account in the first 30 days ([17. The first 90 days](17-first-90-days.md)).
If security requires private connectivity, PrivateLink needs Business Critical: $2,564 a
month at 12 months, $5,139 at 36 ($3,664 and $6,239 with operations), still inside the
budget. A second region is out of scope ([1. Brief](01-brief.md#out-of-scope)); asking for
one is a new decision, not a change to this one.

## Open before month 10

The AI architecture priced and decided the assistant on Databricks: the staff assistant
(Genie, [0004](https://github.com/technobasant/ai-platform-architecture/blob/main/decisions/0004-own-service-genie-for-staff.md)),
the model on the platform's serving
([0005](https://github.com/technobasant/ai-platform-architecture/blob/main/decisions/0005-model-choice.md))
and the cost per answer
([0014](https://github.com/technobasant/ai-platform-architecture/blob/main/decisions/0014-cost-per-answer.md)).
With Snowflake chosen, those three are decided again in
[0016](https://github.com/technobasant/ai-platform-architecture/blob/main/decisions/0016-on-snowflake-cortex.md),
proposed: Snowflake Cortex does not serve gpt-oss-120b, so the model moves to Llama 3.3 70B
through Cortex, at $0.00087 an answer by list price on tokens measured on Databricks (about
$52 a month at launch, against a $1,500 ceiling), with Cortex Analyst for staff. Nothing was
run on Cortex: the trial account has AI features off. Before the month-9 pilot, on the paid
EU account, three things must hold for 0016 to be accepted: the model's accuracy and latency
measured on the evaluation set, the isolation and escape suites passing in the stage-2
store's dialect (as
[0011](https://github.com/technobasant/ai-platform-architecture/blob/main/decisions/0011-identity-on-the-platform.md)
requires), and the security lead accepting inference anywhere in Snowflake's six-region EU
routing rather than only the company's region. If any fails, the model stays on Databricks'
serving under a second contract.

---

[← 15. One field, end to end](15-one-field-end-to-end.md) · [README](../README.md) · [17. The first 90 days →](17-first-90-days.md)
