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
| One day's build and reports | <!-- PENDING: one-minute day --> | $0.10 (70 s awake) | measured |
| Monthly bill at 36 months, Medium size | $4,001 | $3,858 (Enterprise) | estimated: the cost model's assumptions on growth and hours awake |
| Terraform ownership of governance objects | 6 of 7 (the mask function is SQL) | 8 of 8, with two applies and one drift ignored | measured |
| Tables in an open format in the company's account | Delta on its S3, read as Iceberg through UniForm | by configuration (Iceberg tables) | documented, not measured |
| CDC from Postgres | connector in Public Preview | Openflow connector generally available | documented, not measured |

## Recommendation

<!-- PENDING: the score from 0005's rule and the recommendation it gives -->

## Choose differently if

<!-- PENDING: conditions, written once the result is known -->

## Not measured

CDC from the primary on either platform; a deployment in the company's EU region (the
Snowflake half ran in another AWS region, priced at EU rates); the Fail-safe week running
out; the Q13 audit query.
