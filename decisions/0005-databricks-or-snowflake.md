# 0005. Databricks or Snowflake: decided by a two-week proof of concept on fixed criteria

- Status: Proposed
- Date: 2026-10-19
- Deciders: CTO, CFO, data lead; proposed by the architect
- Evidence: dsl_dbt_databricks, dpa_tag_masking, dsl_databricks_corrected_missed, dpa_bi_speed, dpa_terraform_coverage, dpa_day_bill, sf_tag_masking, sf_masking_per_type, sf_session_variable_filter, sf_erasure_time_travel, sf_bi_speed, sf_terraform_coverage, sf_day_credits, dsl_dbt_snowflake, dsl_snowflake_corrected

## Context

Both vendors have pitched, and on paper both meet the stage-1 requirements
([4. Options](../docs/04-options.md)). At the company's scale the list-price bill does not
separate them. What does is how each handles this company's data and constraints, which
can be measured. The criteria and their weights are fixed here, before the proof of
concept runs, so the result cannot be argued backwards.

## Decision drivers

- The stage-1 requirements, Q1 to Q15.
- A team of two to four.
- The budget, measured on the company's workload rather than assumed.
- Stage 3: an assistant on governed tables.

## Options

| | Strengths for this company, on paper | Open questions the PoC answers |
|---|---|---|
| Databricks | Delta on the company's S3 with UniForm; Unity Catalog row filters, column masks and audit; Auto Loader and Lakeflow; AI/BI Genie | the PostgreSQL CDC connector is in Public Preview; the bill for a small, bursty SQL workload on serverless |
| Snowflake | least to operate for SQL-first work; Openflow PostgreSQL connector generally available; masking and row access policies; Cortex Analyst | Enterprise edition is needed for masking and row access policies and for Time Travel past one day; erasure through 7 days of Fail-safe |
| AWS-native (control) | the lowest bill; data stays open in the company's account | how much assembly a team of two can carry |

## Decision

Run the same work on Databricks and Snowflake for two weeks, with the AWS-native option
priced as the control, and score them:

| # | Criterion | Weight | How it is measured | Must pass |
|---|---|---:|---|---|
| 1 | Correct numbers | gate | the dbt project builds with no change to model logic on both; revenue by plan reconciles to the Stripe export to the cent | yes |
| 2 | Ingestion | 20 | the [ten-day delivery test](https://github.com/technobasant/data-stack-lab/tree/main/databricks) and CDC from the Postgres primary: events missing, duplicated, and the effort to make both zero | zero missing, zero duplicated |
| 3 | Governance | 20 | a row filter per account and a mask on personal columns, attacked by the isolation tests; the audit query for Q13 | no cross-account row |
| 4 | Erasure | 15 | time from delete to unrecoverable, through time travel and any fail-safe; the proof query | inside 30 days |
| 5 | Cost | 20 | credits or DBUs for a week of the daily build and the BI query set, from the platform's billing tables, projected to 12 and 36 months | under budget at 36 months |
| 6 | Speed | 10 | the BI query set at concurrency 2 and 8 | |
| 7 | Operability | 15 | moving parts the team runs; Terraform coverage of users, roles, grants and policies; what broke and how long it took to fix | |

The higher weighted score wins. A tie within 5 points goes to the lower measured cost at
36 months.

## Scoring

The weights were fixed on 19 October; how a measurement becomes points was not. It is fixed
here on 1 December, before the one measurement still open, so that one cannot be argued
backwards either.

On each weighted criterion the better result takes the full weight and the other takes the
weight times the ratio of the better figure to its own; equal results score equally. Both
platforms pass the gate and every must-pass: the one change on Databricks was to contract
types, not model logic.

| # | Criterion (weight) | Figure scored | Databricks | Snowflake |
|---|---|---|---:|---:|
| 2 | Ingestion (20) | exact only with one loader and a `MERGE` on the event key, on both; CDC from the primary was measured on neither and does not score | 20 | 20 |
| 3 | Governance (20) | 3 of 3 personal columns masked from the tag, no cross-account row through the identity mapping, on both; the Q13 audit query was run on neither | 20 | 20 |
| 4 | Erasure (15) | days until an erased row is beyond anyone's recovery: 15 and 21 | 15 | 10.7 |
| 5 | Cost (20) | the day's billed cost at EU list price, each warehouse at its shortest idle setting | open | open |
| 6 | Speed (10) | the slowest report's median, averaged over the two concurrencies as a ratio: 1.52 s and 1.78 s with two analysts, 2.82 s and 7.83 s with eight | 10 | 6.1 |
| 7 | Operability (15) | the share of governance objects Terraform owned: 6 of 7 and 8 of 8 | 12.9 | 15 |
| | **Without cost** | | **77.9** | **71.8** |

Cost is read as the criterion states it, the measured bill for the daily build and the
reports, not the price of an hour awake. The day measured so far is not that comparison yet:
Snowflake ran with a 60-second auto-suspend, the least it bills for a resume, and cost $0.103;
Databricks ran its default 10-minute auto-stop and cost $0.68. A serverless SQL warehouse can
stop after one minute when set through the API, so the Databricks day is measured again at
one minute, and that figure is scored.

What that figure decides, from the scores above:

| Databricks day at one minute | Result |
|---|---|
| under $0.109 | Databricks, by more than 5 points |
| $0.109 to $0.231 | a tie within 5 points, which goes to the lower measured cost at 36 months: Snowflake ($3,858 a month against $4,001) |
| over $0.231 | Snowflake, by more than 5 points |

The first day was awake 69 s beyond its idle wait, start-up included, which puts a one-minute
day near $0.13; that is an estimate, and the measurement replaces it. Read the other way, by
the price of an hour awake on the smallest size of each ($3.64 against $5.27), Databricks would
take the full 20 and win at 97.9 to 85.6; at the Medium size the cost model prices, the two are
within 4% ($21.84 against $21.06). Speed was measured on the smallest size each sells, and
Snowflake's is the dearer of the two.

## Consequences

- Two weeks of the data team's time, and two trial accounts.
- The recommendation becomes a measured result the CFO can check, instead of a preference.
- Whichever loses, the dbt project and the contracts stay portable, so the decision can be
  revisited at the cost of moving ingestion and policies, not the models.

## Revisit when

The proof of concept completes: this record becomes Accepted with the scores as evidence.
After that, at contract renewal, or if the measured bill passes the budget.

## Evidence

<!-- evidence:start -->
- **11, 46, 3** models, data tests and unit tests that passed when the dbt project was built on Databricks after one change, with revenue figures identical to DuckDB's. Dbt-databricks 1.12.7 on Databricks SQL 2026.39: the 13 monthly extracts replayed through dbt snapshot, then dbt build; measure.py's revenue questions asked of the Databricks marts with the same SQL. The one change: contract types varchar became string, because Databricks refuses VARCHAR without a length. Source: [data-stack-lab/results/dbt-databricks.json](https://github.com/technobasant/data-stack-lab/blob/main/results/dbt-databricks.json)
- **3 of 3** personal columns masked by one policy on the classification tag, including a column on a table created after the policy. Databricks SQL 2026.39 on Free Edition: a governed tag `class`; the product contract's four tables created and all 26 columns tagged from the contract; one schema-level column-mask policy matching has_tag_value('class', 'personal'); the non-personal columns read (an account's name and plan) stayed readable. Source: [data-platform-architecture/results/poc-databricks.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-databricks.json)
- **1,638** events never loaded by COPY INTO and Auto Loader after a truncated file was corrected under the same name. Databricks Free Edition (Databricks SQL 2026.39): ten days of event files (29,095 events) delivered into a Unity Catalog volume and loaded six ways after each delivery; the counts matched a prediction made from the documented semantics. Source: [data-stack-lab/MEASUREMENTS.md](https://github.com/technobasant/data-stack-lab/blob/main/MEASUREMENTS.md)
- **2.82 s** the slowest BI report's median on the smallest Databricks warehouse with eight analysts at once; 62 s on the product's Postgres. The four queries of baseline/analytics.sql on the brief's data at today's scale (31.5 million events), Databricks SQL 2026.39 on Free Edition, a 2X-Small serverless warehouse with one cluster, result cache off, timings from system.query.history; no query waited for capacity. Postgres: the same queries on the primary at the brief's peak rate. Source: [data-platform-architecture/results/poc-databricks-workload.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-databricks-workload.json)
- **6 of 7** kinds of governance object Terraform owned on Databricks, with a clean plan after applying; the seventh, the mask function, needs SQL. OpenTofu 1.13.1 and the Databricks provider 1.138.0 from an empty state: the governed tag (adopted with an import block), schema, table, column tags, the tag-matching mask policy and grants; nine resources; a row read back masked. Source: [data-platform-architecture/results/poc-databricks-terraform.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-databricks-terraform.json)
- **0.743 DBU** billed for one day's build and reports on the smallest Databricks SQL warehouse: 38 s of work, 11 min 9 s awake, 95% of it the wait for auto-stop. Databricks SQL 2026.39 on Free Edition, a 2X-Small serverless warehouse with the default 10-minute auto-stop, started from stopped at the top of an hour with nothing else on it; the daily build (350,000 events by REPLACE WHERE, three days of the usage mart, the contract check) and the four reports by two analysts; system.billing.usage for that hour against uptime from system.compute.warehouse_events, 4 DBU an hour; $0.52 at list price in the workspace's region, $0.68 in the company's. Source: [data-platform-architecture/results/poc-databricks-workload.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-databricks-workload.json)
- **3 of 3** personal string columns masked on Snowflake by one policy attached to the classification tag, including a column on a table created after the policy. Snowflake Enterprise 10.42 on AWS: a tag `class`; the product contract's four tables created and all 26 columns tagged from the contract; one string masking policy attached to the tag; the non-personal columns read (an account's name and plan) stayed readable. Source: [data-platform-architecture/results/poc-snowflake.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-snowflake.json)
- **3 policies** on the personal tag, one per data type: a personal DATE and a personal NUMBER column stayed readable under the string policy until a policy of their own type was attached. Snowflake Enterprise 10.42: a second string policy on the same tag was refused (391837, Tag is already assigned to a masking policy with same data-type); a date and a number policy attached to the tag masked the other two columns. Source: [data-platform-architecture/results/poc-snowflake.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-snowflake.json)
- **caller-chosen** the account a restricted role read through a Snowflake row access policy keyed to a session variable, after setting the variable itself. Snowflake Enterprise 10.42: row access policies on $account_id and on GETVARIABLE('ACCOUNT_ID') scoped each request to the account set; a session under a restricted role ran SET account_id = 2, then 4, and read that account's 200 rows each time. Source: [data-platform-architecture/results/poc-snowflake.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-snowflake.json)
- **100 of 100** rows of an erased user still returned by Snowflake Time Travel after DELETE; refused once the table's retention was set to 0, after which a permanent table keeps 7 days of Fail-safe. Snowflake Enterprise 10.42: a permanent and a transient table with 1-day retention, DELETE of one user's 100 rows, BEFORE the delete returned all 100; with DATA_RETENTION_TIME_IN_DAYS = 0 Time Travel answered 000707; the storage metrics then held 10,240 bytes in Fail-safe for the permanent table and none for the transient one; that Fail-safe ends after 7 days is documented, not measured. Source: [data-platform-architecture/results/poc-snowflake.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-snowflake.json)
- **7.83 s** the slowest BI report's median on the smallest Snowflake warehouse with eight analysts at once; 1.78 s with two. The four queries of baseline/analytics.sql on the brief's data at today's scale (31.5 million events), Snowflake Enterprise 10.42, an X-Small warehouse with one cluster, result cache off in every session; every statement found in the query history, none from the cache, none queued. Source: [data-platform-architecture/results/poc-snowflake-workload.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-snowflake-workload.json)
- **8 of 8** governance objects Terraform owned on Snowflake, the masking policy's body included, with a clean plan after applying; it took two applies, an ignore rule for one drift and a detach before destroy. OpenTofu 1.13.9 and the Snowflake provider 2.24.0 from an empty state: schema, tag, table, column tags, masking policy, the policy on the tag, reader role, grants; eleven resources; a row read back masked for the owner and readable for the reader. Source: [data-platform-architecture/results/poc-snowflake-terraform.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-snowflake-terraform.json)
- **0.0264 credits** for one day's build and reports on the smallest Snowflake warehouse: 10 s from first statement to last, 70 s awake with a 60-second auto-suspend, 85% of it the wait. Snowflake Enterprise 10.42, an X-Small Gen2 warehouse started from suspended at the top of an hour; the daily build (350,000 events, three days of the usage mart, the contract check) and the four reports by two analysts; uptime from the statements in INFORMATION_SCHEMA.QUERY_HISTORY plus the auto-suspend, at 1.35 credits an hour for an X-Small Gen2 warehouse on AWS; $0.10 at the Enterprise price in AWS EU Dublin. The billing tables agree: the hour's 0.371 compute credits over 987 billed seconds of uptime are 1.35 credits an hour, and the day's own interval is 0.0264 of them. Source: [data-platform-architecture/results/poc-snowflake-workload.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-snowflake-workload.json)
- **11, 46, 3** models, data tests and unit tests that passed when the dbt project was built on Snowflake with no change, with revenue figures identical to DuckDB's. A Snowflake Enterprise trial (AWS, X-Small warehouse) with dbt-snowflake 1.12.5: the 13 monthly extracts replayed through dbt snapshot, then dbt build; measure.py's revenue questions asked of the Snowflake marts. The raw parquet needed USE_LOGICAL_TYPE = TRUE so timestamps load as timestamps, and uppercased column names. Source: [data-stack-lab/results/dbt-snowflake.json](https://github.com/technobasant/data-stack-lab/blob/main/results/dbt-snowflake.json)
- **3,995 and 1,638** after a truncated file was corrected under the same name: duplicate rows from COPY INTO, which reloaded it in full, and events Snowpipe never loaded, because it skipped it. Snowflake Enterprise trial (AWS, X-Small warehouse): ten days of event files (29,095 events) delivered into an internal stage and loaded five ways after each delivery; only COPY INTO followed by a MERGE on the event key ended with exactly the events sent. The counts matched a prediction made from the documented semantics. Source: [data-stack-lab/MEASUREMENTS.md](https://github.com/technobasant/data-stack-lab/blob/main/MEASUREMENTS.md)
<!-- evidence:end -->
