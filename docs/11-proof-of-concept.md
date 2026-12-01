# 11. Proof of concept: Databricks and Snowflake

[0005](../decisions/0005-databricks-or-snowflake.md) decides between Databricks and Snowflake by
a two-week proof of concept on criteria fixed in advance. Every criterion has run on
Databricks and on Snowflake; criteria 1 and 2 ran in
[data-stack-lab](https://github.com/technobasant/data-stack-lab), the rest here. 0005 is
Accepted: Snowflake, on the tie rule its [scoring](../decisions/0005-databricks-or-snowflake.md#scoring)
fixed before the last figure, the Databricks day at a one-minute auto-stop. That figure is
estimated, because Free Edition will not set the auto-stop.
[14. The platform decision](14-platform-decision.md) has the result on one page.

The Databricks half ran on Databricks Free Edition (Databricks SQL 2026.39, Unity Catalog, one
serverless SQL warehouse of the smallest size, 2X-Small), by
[`poc/databricks/run.py`](../poc/databricks/run.py) (governance and erasure,
[`results/poc-databricks.json`](../results/poc-databricks.json)),
[`poc/databricks/workload.py`](../poc/databricks/workload.py) (speed and cost,
[`results/poc-databricks-workload.json`](../results/poc-databricks-workload.json)) and
[`poc/databricks/terraform.py`](../poc/databricks/terraform.py) (operability,
[`results/poc-databricks-terraform.json`](../results/poc-databricks-terraform.json)).
Free Edition runs no bill; the cost below is what its billing table records, priced at list.

The Snowflake half ran on a Snowflake Enterprise trial on AWS (10.42), on one X-Small (Gen2)
warehouse with one cluster, by the same scripts' counterparts in
[`poc/snowflake/`](../poc/snowflake/): [`run.py`](../poc/snowflake/run.py)
([`results/poc-snowflake.json`](../results/poc-snowflake.json)),
[`workload.py`](../poc/snowflake/workload.py)
([`results/poc-snowflake-workload.json`](../results/poc-snowflake-workload.json)) and
[`terraform.py`](../poc/snowflake/terraform.py)
([`results/poc-snowflake-terraform.json`](../results/poc-snowflake-terraform.json)). Prices are
the cost model's, for AWS EU Dublin, not the trial's region.

| # | Criterion | Databricks | Snowflake |
|---|---|---|---|
| 1 | The dbt project builds unchanged; revenue reconciles | **passed with one change**: 11 models, 46 data tests and 3 unit tests; revenue figures identical to DuckDB's ([data-stack-lab](https://github.com/technobasant/data-stack-lab/tree/main/databricks)) | **passed with no change**: 11 models, 46 data tests and 3 unit tests; revenue figures identical to DuckDB's, plan by plan to the cent ([data-stack-lab](https://github.com/technobasant/data-stack-lab/tree/main/snowflake)) |
| 2 | Ingestion: corrected, late and duplicate files; CDC | measured in [data-stack-lab](https://github.com/technobasant/data-stack-lab/tree/main/databricks): only Auto Loader with `allowOverwrites` and a `MERGE` was exact | measured in [data-stack-lab](https://github.com/technobasant/data-stack-lab/tree/main/snowflake): `COPY INTO` reloaded the corrected file in full (3,995 duplicate rows), Snowpipe skipped it (1,638 events missing); only `COPY INTO` and a `MERGE` was exact |
| 3 | Governance: masking and row filters | **measured, below** | **measured, below**: masking follows the tag, with one policy per data type; a per-request row filter can be created, and the caller can set its value |
| 4 | Erasure through time travel | **measured, below** | **measured, below**: Time Travel returns the rows until the table's retention ends; then 7 days of Fail-safe that only Snowflake can recover from |
| 5 | Cost from the billing tables | **measured, below**: a day's build and reports took 38 s and were billed 0.743 DBU, 95% of it the auto-stop wait; $21 to $961 a month at EU list price by how often the warehouse wakes, far inside the budget | **measured, below**: the same day, 10 s from first statement to last and 70 s awake with a 60-second auto-suspend, 0.0264 credits ($0.10), the billing tables agreeing at 1.35 credits an hour |
| 6 | Speed of the BI query set | **measured, below**: every query under 3 s at concurrency 8, on the smallest warehouse | **measured, below**: median under 2 s at concurrency 2 and under 8 s at concurrency 8, on the smallest warehouse |
| 7 | Operability and Terraform coverage | **measured, below**: Terraform owned the governed tag, schema, table, column tags, mask policy and grants, and planned clean after applying; the mask function needs SQL | **measured, below**: Terraform owned all eight objects, the policy body included; it takes two applies, an ignore rule for one drift, and a detach before destroy |

## Governance: masking by classification

The design in [0011](../decisions/0011-tags-drive-masking-and-row-filters.md) is that every
column carries its classification from its contract, and masking follows the tag, so a new
personal column is masked the day it ships.

On Databricks:

- A governed tag `class` with the values public, internal, confidential and personal (a tag
  policy: Unity Catalog's attribute-based policies refuse an ungoverned tag key).
- The product contract's four tables created, and every one of their 26 columns tagged from
  the contract's classification.
- One schema-level policy: a column mask for every column where `class = personal`.

On Snowflake, the same tables and tags, and a masking policy attached to the tag itself, so
every column carrying the tag is masked by it.

| | Columns in the contract, tagged | Personal | Masked by the tag's policy | Added after the policy, masked | Non-personal columns read |
|---|---:|---:|---:|---|---|
| Databricks | 26 | 2 (`users.email`, `users.full_name`) | 3 of 3 | yes: `support_contacts.phone`, tagged and nothing else | readable: account name and plan |
| Snowflake | 26 | 2 (`users.email`, `users.full_name`) | 3 of 3 | yes: `support_contacts.phone`, tagged and nothing else | readable: account name and plan |

On both, nobody wrote a mask for a column. The one thing that made a new personal column
masked was its tag, which the build sets from the contract.

Snowflake's tag-based masking has one rule the design has to carry: a tag holds one policy
per data type. With only the string policy on the tag, a personal `DATE` column and a personal
`NUMBER` column were tagged and still readable; each was masked only once a policy of its own
type was attached to the tag. A second string policy on the same tag is refused
(`Tag is already assigned to a masking policy MASK_PERSONAL with same data-type`). The
contract's personal columns are all strings today, so the platform needs three policies, string,
date and number, attached from the start, and a contract check that fails on a personal column
of any other type.

The policy decides on the roles in the session, not only the primary one: a user whose
secondary roles include the reader role sees the values. Platform roles are therefore granted
so that only the reader role carries the right to see personal data, and service sessions run
with secondary roles switched off.

## Governance: row filters and the caller's identity

On Databricks:

- A row filter keyed to `current_user()` through a mapping table scopes a five-account table
  to the mapped account; moving the mapping moves the scope.
- A row filter keyed to a session variable, the per-request value a service such as the
  usage assistant could set, cannot be created: a function cannot read a session variable.

On Snowflake, the same five-account table:

- A row access policy keyed to `CURRENT_ROLE()` through a mapping table scopes the table to the
  role's account; moving the mapping moves the scope, two roles at once each see their own
  account, and an unmapped role sees nothing.
- A row access policy keyed to a session variable can be created, and scopes each request to
  the account the variable names.
- A row access policy keyed to `CURRENT_SESSION()` through a mapping table scopes the session
  to the account a service mapped it to.

| Row filter keyed to | Databricks: visible to the caller | Snowflake: visible to the caller |
|---|---|---|
| the caller's identity, mapped to account 2 | 1 of 5 accounts (200 rows, account 2) | 1 of 5 accounts (200 rows, account 2) |
| the same, the mapping moved to account 4 | 1 account (account 4) | 1 account (account 4) |
| a session variable set per request | cannot be created: `UNRESOLVED_COLUMN` | the account the variable names (accounts 3, 4 and 5 tried) |
| the same, the variable never set | | an error, or no rows when read with `GETVARIABLE` |
| the same, a restricted role setting the variable itself | | **the account it chose**: 2, then 4 |
| the session, mapped to an account by a service | | 0 rows before the mapping, 1 account after |

The session variable is a scope only for a caller who cannot run SQL: any session can set its
own variables, and a restricted role that did so read the account it chose. It gives the
stage-3 assistant nothing the tool's own query rewriting does not, because both rest on the
tool, not the model, holding the connection. The session mapping is stronger: the scope lives
in a table the caller's role is not granted to write, so it holds even against a caller that
runs SQL (that grant was not attacked here). The consequence for the assistant is in the AI
architecture's
[0011](https://github.com/technobasant/ai-platform-architecture/blob/main/decisions/0011-identity-on-the-platform.md):
the assistant's tool scopes each query by rewriting it, measured to return exactly what
row-level security returns.

## Erasure through time travel

The design in [0012](../decisions/0012-erasure.md) is that an erasure deletes by key and then
lets every version that still holds the rows expire inside 30 days. Followed on a Delta table
with deletion vectors, from `DELETE` to the point where no version returns the user's rows:

| Step | The user's rows, current table | The same rows, by time travel to before the delete |
|---|---:|---:|
| Before | 100 | |
| `DELETE`: 8 deletion vectors written, 0 files rewritten | 0 | **100** |
| `REORG TABLE … APPLY (PURGE)`: 8 files rewritten without the rows | 0 | **100** |
| `VACUUM … RETAIN 0 HOURS` | refused: `DELTA_VACUUM_RETENTION_PERIOD_TOO_SHORT` | |
| `VACUUM`, default retention (7 days) | 0 | **100** |
| `VACUUM` after the table's retention (set to 1 hour for the test) had passed | 0 | refused: `DELTA_UNSUPPORTED_TIME_TRAVEL_BEYOND_DELETED_FILE_RETENTION_DURATION` |

A `DELETE` on a table with deletion vectors rewrites nothing: the rows stay in the data files,
marked deleted, and every earlier version still returns them. `REORG … APPLY (PURGE)` writes
files without them, and the earlier versions still return them from the old files. Only
when the table's deleted-file retention has passed does `VACUUM` remove the old files, after
which Databricks refuses time travel to those versions. `VACUUM` refuses a shorter retention
than the table's setting unless a safety check is switched off, which the erasure design does
not do.

On the format the design chose, Delta with UniForm so other engines read it as Iceberg
([0006](../decisions/0006-open-format-in-the-clients-account.md)), the same steps go
differently:

| Step, on a UniForm table | The user's rows, current table | By time travel to before the delete |
|---|---:|---:|
| Create it with deletion vectors | refused: `DELTA_ICEBERG_COMPAT_VIOLATION.DELETION_VECTORS_SHOULD_BE_DISABLED` | |
| `DELETE`: 0 deletion vectors, 8 files removed, 1 written | 0 | **100** |
| `VACUUM`, default retention (7 days) | 0 | **100** |
| `VACUUM` after the table's retention (1 hour for the test) had passed | 0 | refused |

UniForm refuses deletion vectors, so the `DELETE` rewrites every file that holds the user's
rows and no purge is needed. The old files stay reachable by time travel for the same
retention, so the timeline is the same; what changes is that every row-level change, the
weekly erasure and the CDC merges included, rewrites whole files.

For [0012](../decisions/0012-erasure.md) on Databricks: delete by key, purge, and `VACUUM` once
the retention has passed. With the default 7-day retention, a weekly erasure job and a daily
`VACUUM`, a request is unrecoverable within 15 days, inside the 30 the DPA allows, and the
7-day restore window of [0015](../decisions/0015-restore-points.md) is kept. The table's
retention is the lever: shortening it shortens both.

On Snowflake, the same steps on a permanent table (the default kind) and on a transient one
(no Fail-safe), each with a 1-day Time Travel retention:

| Step | The user's rows, current table | By Time Travel to before the delete |
|---|---:|---:|
| Before | 100 | |
| `DELETE` | 0 | **100** |
| The table's retention set to 0 | 0 | refused: `Time travel data is not available` |
| After Time Travel, permanent table | 0 | 7 days of Fail-safe, recoverable by Snowflake only |
| After Time Travel, transient table | 0 | none |

There is no purge step and no file housekeeping: Time Travel ends when the table's retention
ends, and nothing the customer can run returns the rows after that. A permanent table then
holds them for 7 more days in Fail-safe, which no setting shortens and only Snowflake can
recover from; that the week runs out is the documented behaviour, not measured here, since a
week-long wait does not fit a trial. That the data goes there was measured: hours later, the
account's storage view held 10,240 bytes of the permanent table in Fail-safe and none of the
transient one. (The database's own storage view returns rows only to the ACCOUNTADMIN role,
which the test role does not have.)

For [0012](../decisions/0012-erasure.md) on Snowflake: delete by key and let the retention and
Fail-safe run out. Keeping the 7-day restore window of
[0015](../decisions/0015-restore-points.md) needs a 7-day retention, so with a weekly erasure
job a request is beyond anyone's recovery within 21 days, and beyond the customer's within 14:
inside the 30 the DPA allows, six days later than on Databricks. A transient table drops the
Fail-safe week, and with it Snowflake's own recovery of the table.

## Speed: the BI query set

The four queries the BI tool runs against the product's database today
([`baseline/analytics.sql`](../baseline/analytics.sql)), unchanged but for the timestamp
literals, on the same data at today's scale: 6,000 accounts, 60,000 users, about 70,000
invoices and 90 days of events, 31.5 million rows, generated in each warehouse as `baseline/`
generates them for Postgres (the two generators' hash functions differ, so Snowflake's invoices
number 70,100 against Databricks' 70,470, and the events match in number (31.5 million) and
timestamps but not in which user, type and platform each is assigned). Each analyst had a
session of their own with the result cache switched off, so every query was executed (each
platform's query history confirms none came from the cache); timings are after one warm-up
pass, each query's total elapsed time from each platform's own query history.

| Query (median seconds) | Postgres primary, 2 analysts, product at its peak rate | Databricks 2X-Small, 2 analysts | Databricks 2X-Small, 8 analysts | Snowflake X-Small, 2 analysts | Snowflake X-Small, 8 analysts |
|---|---:|---:|---:|---:|---:|
| Daily active users by plan, 90 days | 62.0 | 1.52 | 2.82 | 1.78 | 7.83 |
| Weekly event mix | 90.2 | 1.19 | 2.31 | 1.72 | 7.41 |
| Top accounts, last 30 days | 24.4 | 0.50 | 0.78 | 0.22 | 0.77 |
| Revenue by plan and month | 0.4 | 0.64 | 0.91 | 0.16 | 0.33 |

The smallest warehouse on either platform ran the reports that take a minute or more on the
product's database in one to two seconds with two analysts. With eight analysts at once, no
query waited for capacity on either: each platform's one cluster ran them together. On
Databricks each of the two heavy reports ran about twice as slowly; on Snowflake about four
times, so the slowest report's median was 7.8 s against 2.8 s. The two sizes do not cost the
same an hour: $5.27 for Snowflake's X-Small (Gen2) warehouse against $3.64 for Databricks'
2X-Small at EU list price, about 45% more. The two light reports were faster on
Snowflake, and its revenue report the only warehouse figure faster than Postgres's.

Eight analysts at once on the heaviest reports is the busiest case the brief describes; at
7.8 s the dashboards stay usable but no longer interactive. The next Snowflake size, Small, or
a second cluster would be the response; neither was measured.

The comparison with Postgres is not like for like, and is not meant to be: the Postgres
figures are the company's lab database on 2 vCPU under the product's own load, and the
warehouses are managed services of undisclosed hardware. What it shows is the order of
magnitude the company buys: interactive dashboards on the full history, with no load on the
product.

## Cost: what the billing table charged

One day of the company's work on the same 2X-Small warehouse, alone in a clock hour from a
stopped warehouse, so the hour's billing rows belong to it: the daily build (30 September's
350,000 events loaded with `INSERT … REPLACE WHERE`, the usage mart's last three days
replaced as [0008](../decisions/0008-incremental-by-interval.md) has it, the mart contract's
quality check), then the four reports once by each of two analysts. Then the warehouse was
left to stop itself, after the default 10 minutes idle.

| | |
|---|---|
| Work, first statement to last | 38 s (the build 23.7 s, the reports 7.5 s) |
| Running, from `system.compute.warehouse_events` | 11 min 9 s |
| Billed, from `system.billing.usage` | **0.743 DBU**, at 4 DBU an hour of uptime |
| Of the bill, the wait after the last statement | 95% (10 min 33 s) |

The billing table charges uptime at the size's rate, whatever runs: in three other hours
the same warehouse was up 54.2, 33.45 and 27.37 minutes and was charged 3.614, 2.230 and
1.825 DBU, again 4 an hour. The work does not set the bill; how often the warehouse wakes does. At list price
in the company's region (serverless SQL $0.91 a DBU in AWS EU Ireland, so $3.64 an hour for
a 2X-Small):

| How the warehouse is used | Hours awake a month | A month at list price |
|---|---:|---:|
| Woken once a day for the build and the reports | 5.6 | $21 |
| The build, and reports in six separate sessions on working days | about 30 | about $109 |
| Awake through EU working hours | 264 | $961 |
| Awake all month | 730 | $2,657 |

The cost model's assumption for Databricks today, 1.5 hours a day of a Medium warehouse
([`cost/workloads.yml`](../cost/workloads.yml)), is $996 a month at the same price: about what
the smallest size costs awake through every working hour, and more than the measured work
needs. At 36 months the data is about 14 times larger; if report time grows with the rows
read, keeping the reports to seconds takes a Small or a Medium (4 and 8 times the workers),
$2,883 to $5,766 a month awake through working hours: inside the budget either way. Criterion
5 passes on Databricks; the number that matters for the company is the hours awake, which is
set by auto-stop, by how analysts use dashboards, and by keeping always-on consumers off the
warehouse. The stage-3 assistant is one: a warehouse kept awake for it would cost $2,657 a
month at the smallest size, more than its own budget, so its queries go to the stage-2 store
([ai-platform-architecture 0014](https://github.com/technobasant/ai-platform-architecture/blob/main/decisions/0014-cost-per-answer.md)).

The same day on Snowflake's X-Small (Gen2) warehouse, set to suspend after 60 seconds idle, started
from suspended at the top of an hour: the build (350,000 events, the mart's three days, 125,934
rows rewritten, the contract check with no duplicates), then the four reports by two analysts.

| | |
|---|---|
| Work, first statement to last | 10.4 s (the build 3.6 s executing) |
| Awake, from the first statement to the suspend 60 s after the last | 70 s |
| Credits, at 1.35 an hour of uptime for an X-Small Gen2 warehouse | **0.0264**, $0.10 at EU list price |
| Of the uptime, the wait after the last statement | 85% |

That figure is derived from the warehouse's own statement history and Snowflake's published
rate of 1.35 credits an hour for an X-Small Gen2 warehouse on AWS (Gen2 is the default for new
warehouses where it is available), billed by the second with a 60-second minimum. The billing
tables agree. The hour's metering row also holds other work run on the warehouse that hour:
0.371 compute credits over six uptime intervals, 987 billed seconds, which is 1.35 credits an
hour. The day's own interval, 70 s from resume to suspend, is 0.0264 credits of it.

The day costs 10 cents on Snowflake against 68 cents on Databricks, but that is the
idle setting, not the platform: Databricks ran at its default 10-minute auto-stop, and a
serverless SQL warehouse can be set to stop after one minute through its API. Free Edition
would not set it, so [0005](../decisions/0005-databricks-or-snowflake.md#scoring) estimates the
one-minute day from this one, at about $0.13. An hour awake
costs $5.27 on Snowflake's smallest Gen2 warehouse against $3.64 on Databricks' smallest size,
so the monthly picture follows the hours awake:

| How the X-Small warehouse is used | Hours awake a month | A month at 1.35 credits an hour, $3.90 a credit |
|---|---:|---:|
| Woken once a day for the build and the reports, 60 s auto-suspend | 0.6 | $3 |
| Awake through EU working hours | 264 | $1,390 |
| Awake all month | 730 | $3,843 |

Criterion 5 passes on Snowflake as on Databricks; on both, the bill is set by how long the
warehouse stays awake, not by the work.

## Operability: what Terraform can own

The governance above was built by API and SQL. [`poc/databricks/terraform/`](../poc/databricks/terraform/main.tf)
declares the same objects in a schema of their own, and
[`terraform.py`](../poc/databricks/terraform.py) applies them from an empty state, plans
again, checks the result and destroys it (OpenTofu 1.13.1, Databricks provider 1.138.0).

| Object | Resource | In Terraform |
|---|---|---|
| The governed tag `class`, created earlier through the API | `databricks_tag_policy`, adopted with an `import` block | ✔ |
| The schema and the `users` table | `databricks_schema`, `databricks_sql_table` | ✔ |
| Each column's classification, from the contract | `databricks_entity_tag_assignment` (4) | ✔ |
| The schema's mask policy, matching `has_tag_value('class', 'personal')` | `databricks_policy_info` | ✔ |
| Grants on the schema | `databricks_grants` | ✔ |
| The mask function the policy calls | none: the provider has no resource for a Unity Catalog function | ✘ SQL |

| Step | Exit | Seconds |
|---|---:|---:|
| Apply the schema and the table, targeted | 0 | 7.8 |
| Create the mask function, SQL | | 2.0 |
| Apply everything | 0 | 6.8 |
| Plan again | 0, no changes | 3.8 |
| Destroy, the shared tag left in place | 0 | 10.0 |

Nine resources, and a plan with no changes after the apply. A row inserted into the
Terraform-built table read back with `email` and `full_name` as `***` and `role` readable:
the policy Terraform declared, on the tags Terraform set, did the masking.

The gap is the function. A policy and the function it calls are in different tools, so on an
empty workspace the policy cannot be applied until the function exists: the deployment is
two applies with a SQL step between them, or a SQL migration that runs before Terraform's
policy step, and a change to the function is reviewed like a change to the policy. The same
resource declares attribute-based row filters, which were not exercised here. Nothing
broke on the platform's side; the one failure in the run was in my own check, which inserted
values in declared order while Terraform had created the columns in a map's key order.

[`poc/snowflake/terraform/`](../poc/snowflake/terraform/main.tf) declares the same objects on
Snowflake (OpenTofu 1.13.9, Snowflake provider 2.24.0):

| Object | Resource | In Terraform |
|---|---|---|
| The schema and the `users` table | `snowflake_schema`, `snowflake_table` | ✔ |
| The classification tag | `snowflake_tag` | ✔ |
| Each column's classification | `snowflake_tag_association` (2) | ✔ |
| The masking policy, its body included | `snowflake_masking_policy` | ✔ |
| The policy attached to the tag | the tag's `masking_policies` argument | ✔ |
| The reader role and the grants | `snowflake_account_role`, `snowflake_grant_privileges_to_account_role` (4) | ✔ |

| Step | Exit | Seconds |
|---|---:|---:|
| Apply everything but the policy's attachment to the tag | 0 | 4.7 |
| Apply everything | 0 | 5.2 |
| Plan again | 0, no changes | 3.6 |
| Destroy | 1: `Policy MASK_PERSONAL cannot be dropped/replaced as it is associated with one or more entities` | 7.4 |
| Detach the policy from the tag, then destroy | 0, 0 | 5.5, 11.2 |

Eleven resources, every object in Terraform, and no SQL step: the policy's body is part of its
resource, so a change to what the mask does is a reviewed plan. A row read back through the
owner role showed `email` and `full_name` as `***`, and through the reader role showed them.

Three things broke on the way, and each is now in the configuration; two trace to how the
configuration names the policy, one to how the provider reads the table back. The first apply,
in one pass, failed because the policy was created before the tag its body names: Snowflake
checks that the tag exists when it creates the policy, and the body names it by a string, so
Terraform saw no order. The provider attaches a policy through the tag's own argument, so the
tag must exist before the policy and be changed after it; the configuration orders them with a
`depends_on`, refers to the policy from the tag by a string (a resource reference would be a
cycle), and attaches in a second apply. The plan after the apply wanted to change the table,
because the tag's policy reads back as a masking policy on each tagged column; an ignore rule
on those columns made it clean, and it would also hide a column-level policy added to them by
hand. And destroy fails while the policy is attached: Snowflake refuses to drop an attached
policy, and the string gives Terraform no order to detach it first, so tearing down is a
detach and then a destroy. None took more than one run to fix, but all three would surprise a
team the first time.

---

[← 10. Roadmap](10-roadmap.md) · [README](../README.md) · [12. SOC 2 readiness →](12-soc2-readiness.md)
