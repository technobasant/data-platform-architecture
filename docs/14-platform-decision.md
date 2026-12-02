# 14. The platform decision, on one page

For the CTO, the CFO and the data lead, who decide
[0005](../decisions/0005-databricks-or-snowflake.md). Every figure links to its measurement in
[11. Proof of concept](11-proof-of-concept.md); each cost says whether it was measured or
estimated.

## The workload

The analytics that today run on the product's Postgres: 6,000 accounts, 350,000 events a day
(5 million in 36 months), a daily build of the star schema, four BI reports read by up to
eight analysts at once, and, at stage 3, an assistant that answers on governed tables. A data
team of two, four by month six, with no one on call for the platform
([1. Brief](01-brief.md)).

## The constraints

| Constraint | Source |
|---|---|
| Under $15,000 a month in year one | the CFO |
| Erasure within 30 days of a request, copies included; SOC 2 Type II from month three | the DPA two enterprise prospects asked for |
| One EU region; the product database untouched but for one restart | the brief |
| Managed first: nothing distributed is self-run in year one | [0004](../decisions/0004-managed-platform.md) |

## Parity: what both platforms did

Both passed every must-pass of 0005, on the same data and the same steps:

- **Correct numbers.** The dbt project built (11 models, 46 data tests, 3 unit tests) and
  revenue by plan matched to the cent; Databricks needed contract types renamed, not model
  logic changed.
- **Ingestion.** A file corrected under the same name defeated each platform's default
  loader; on both, one loader followed by a `MERGE` on the event key loaded exactly the
  events sent.
- **Governance.** One policy on the classification tag masked every personal column,
  including one added later; a row filter on the caller's identity showed no other
  account's rows. Snowflake needs one masking policy per data type.
- **Erasure.** Both put an erased row beyond recovery inside 30 days: 15 days on Databricks,
  21 on Snowflake (14 for the customer, then 7 of Fail-safe only Snowflake can read).

## Where they differ

| | Databricks | Snowflake | Measured or estimated |
|---|---|---|---|
| Slowest report, eight analysts, smallest size | 2.8 s | 7.8 s | measured |
| Price of an hour awake, smallest size, EU list | $3.64 | $5.27 | measured rate, list price |
| One day's build and reports, each at its shortest idle setting | $0.13 (about 131 s awake) | $0.10 (70 s awake) | Snowflake measured; Databricks estimated from its measured day, because Free Edition will not set a one-minute stop |
| Monthly bill at 36 months, Medium size | $4,001 | $3,858 (Enterprise) | estimated: the cost model's assumptions on growth and hours awake |
| Terraform ownership of governance objects | 6 of 7 (the mask function is SQL) | 8 of 8, with two applies and one drift ignored | measured |
| Tables in an open format in the company's account | Delta on its S3, read as Iceberg through UniForm | by configuration (Iceberg tables) | documented, not measured |
| CDC from Postgres | connector in Public Preview | Openflow connector generally available (gen 1; gen 2 in Public Preview) | documented, not measured |

## Recommendation

**Snowflake, on Enterprise edition** (which masking, row access policies and Time Travel past
one day need).

Under 0005's rule, fixed before the last figure was in, Databricks scores 93.4 of 100 and
Snowflake 91.8. That is a tie within 5 points, and the rule gives a tie to the lower bill at
36 months: Snowflake's, $3,858 a month against $4,001 (estimated; with the cost model's
operations time, $4,958 against $5,651). Databricks is ahead on speed and erasure; Snowflake
on the day's cost and Terraform. Both bills sit far under the $15,000 budget: the bill names
the winner only because the rule chose it to break a tie. What makes the tie-break safe to
follow is that it agrees with the constraints that weigh most here: a team of two with no one
on call, and CDC from Postgres on a connector that is generally available on Snowflake (Openflow
gen 1; gen 2 in Public Preview) rather than in Public Preview on Databricks.

The dbt project and the contracts ran on both, Databricks needing only contract type names
changed, so if a condition below turns, moving costs the ingestion and the policies, not the
models.

## Choose differently if

- **A paid Databricks workspace bills the one-minute day under $0.109.** Databricks then wins
  by more than 5 points. This is the one cost figure not measured; the billed 30-second
  shutdown puts it near $0.13.
- **Eight analysts at once is the normal load, not the peak**, and 7.8 s for the slowest
  report is too slow. On the smallest size Databricks answered in 2.8 s; Snowflake would need
  a larger warehouse, which was not measured.
- **Tables must stay in an open format in the company's own S3 by default**, for stage 3 or
  as the exit plan. Databricks keeps Delta there and serves it as Iceberg through UniForm;
  Snowflake gets there only by configuring Iceberg tables.
- **The BI warehouse stays awake most of the day on the smallest size.** An hour there is
  $3.64 on Databricks against $5.27 on Snowflake, so the bill follows hours awake and turns
  toward Databricks. At the Medium size the cost model prices, Snowflake's hour is 4% the
  cheaper, so this holds only while the smallest size is enough.

## Not measured

Snowflake-managed Iceberg tables, the format [0006](../decisions/0006-open-format-in-the-clients-account.md)
sets on Snowflake: speed, erasure and the day's bill were measured on its native tables. The
Databricks day at a one-minute auto-stop (Free Edition refuses to set it, add a second
warehouse or delete the first); CDC from the primary on either platform; a deployment in the company's EU region (the
Snowflake half ran in another AWS region, priced at EU rates); the Fail-safe week running
out; the Q13 audit query.

---

[← 13. Quality attributes](13-quality-attributes.md) · [README](../README.md) · [15. One field, end to end →](15-one-field-end-to-end.md)
