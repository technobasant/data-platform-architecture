# 0011. Classification tags drive masking and row filters; every table carries the account

- Status: Accepted
- Date: 2026-10-19
- Deciders: security and compliance lead, data lead; proposed by the architect
- Evidence: dpa_tag_masking, dpa_row_filter_identity, dpa_session_variable_filter, dpa_terraform_coverage, sf_tag_masking, sf_masking_per_type, sf_row_filter_identity, sf_session_variable_filter, sf_terraform_coverage

## Context

Today one database login reads everything, and isolation between customers exists only in
the product's application code. The platform will be read by analysts, finance, the BI
tool, the usage page in stage 2 and the assistant in stage 3, and SOC 2 needs access
reviewed and logged. Grants written table by table drift as tables are added.

## Decision drivers

- Q11: no path open to a customer returns another account's rows.
- Q13: who read personal or confidential data, answered from logs.
- Personal data out of what analysts read, unless a use case is approved.
- Works the same on Databricks and Snowflake.

## Options

| | Q11 isolation | New tables covered without new grants | Auditable | Portable |
|---|---|---|---|---|
| Grants per table and per role | ◐ | ✘ | ◐ | ✔ |
| Separate copies per audience (a masked mart, a per-customer view) | ◐ | ✘ | ◐ | ✔ |
| **Column tags set in the model's contract; tag-based masking policies; a row filter on the account key, applied by policy** | ✔ | ✔ | ✔ | ◐ same design, two syntaxes |

## Decision

Accepted after both halves of the proof of concept measured it (criterion 3 of
[0005](0005-databricks-or-snowflake.md), in
[11. Proof of concept](../docs/11-proof-of-concept.md#governance-masking-by-classification)).
The design held on both platforms; it is built on Snowflake, which 0005 chose. A Snowflake
tag holds one masking policy per data type, so the personal tag carries a string, a date and
a number policy:

- Every column is classified in the dbt model's YAML (public, internal, confidential,
  personal); the build applies the tag in the catalog.
- Masking policies attach to tags, not to columns, so a new personal column is masked the
  day it ships.
- Every table that holds customer data carries `account_id`, and a row access policy on it
  is applied to every role that acts for a customer (the usage page, exports, the assistant).
  The policy keys on the caller's role or on the session, each through a mapping table the
  caller cannot write; never on a session variable, which the caller can set.
- People get roles, not grants; roles map to zones and classes
  ([7. Security and governance](../docs/07-security-and-governance.md)).

## Consequences

- The isolation tests become part of CI: for each customer-facing path, a query as one
  account must return nothing of another's.
- On Snowflake this needs Enterprise edition; on Databricks, Unity Catalog with a governed
  tag (a tag policy), which attribute-based policies require.
- Measured on Databricks: one schema-level policy masked every personal column from the
  contract and a personal column on a table created after the policy, with nothing but its
  tag set; a row filter on the caller's identity scoped a table to one account.
- Also measured on Databricks: a row filter cannot read a session variable, so a service
  acting for many customers (the stage-3 assistant) cannot pass the customer per request
  into the policy. The assistant's tool scopes its queries instead
  ([AI architecture, 0011](https://github.com/technobasant/ai-platform-architecture/blob/main/decisions/0011-identity-on-the-platform.md)).
- Measured on Snowflake: one string policy on the tag masked every personal string column,
  including one on a table created after the policy; a personal date and number column
  stayed readable until a policy of their own type was attached to the tag. A personal
  column of a fourth type would ship readable, so CI checks that every type tagged personal
  has a policy on the tag.
- Also measured on Snowflake: a row access policy keyed to the caller's role scoped the table
  to one account; one keyed to a session variable could be created, but a restricted role
  set the variable itself and read the account it chose. A policy keyed to `CURRENT_SESSION()`
  through a mapping table held the session to the account a service mapped it to, which is
  the per-request scope the assistant can use; that the caller cannot write the mapping rests
  on the grant, which was not attacked.
- Terraform owns the governance objects on Snowflake, the policy bodies included (8 of 8 kinds
  in the proof of concept), after two applies and one drift ignored; on Databricks the mask
  function was the one object left to SQL.
- A wrong tag is a wrong policy: tags are reviewed with the contract.

## Revisit when

An isolation test in CI returns another account's rows; a personal column ships with a data
type that has no policy on the tag; or a customer-facing path needs a per-request scope that
neither the role nor the session mapping can give.

## Evidence

<!-- evidence:start -->
- **3 of 3** personal columns masked by one policy on the classification tag, including a column on a table created after the policy. Databricks SQL 2026.39 on Free Edition: a governed tag `class`; the product contract's four tables created and all 26 columns tagged from the contract; one schema-level column-mask policy matching has_tag_value('class', 'personal'); the non-personal columns read (an account's name and plan) stayed readable. Source: [data-platform-architecture/results/poc-databricks.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-databricks.json)
- **1 of 5** accounts visible through a row filter keyed to the caller's identity. A row filter on account_id that admits the accounts mapped to current_user() in a mapping table; moving the mapping moved the scope to the other account. Source: [data-platform-architecture/results/poc-databricks.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-databricks.json)
- **UNRESOLVED_COLUMN** what Databricks returns for a row filter function that reads a session variable: a per-request value cannot scope rows. DECLARE VARIABLE request_account, then CREATE FUNCTION … RETURN account_id = request_account, on Databricks SQL 2026.39. Source: [data-platform-architecture/results/poc-databricks.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-databricks.json)
- **6 of 7** kinds of governance object Terraform owned on Databricks, with a clean plan after applying; the seventh, the mask function, needs SQL. OpenTofu 1.13.1 and the Databricks provider 1.138.0 from an empty state: the governed tag (adopted with an import block), schema, table, column tags, the tag-matching mask policy and grants; nine resources; a row read back masked. Source: [data-platform-architecture/results/poc-databricks-terraform.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-databricks-terraform.json)
- **3 of 3** personal string columns masked on Snowflake by one policy attached to the classification tag, including a column on a table created after the policy. Snowflake Enterprise 10.42 on AWS: a tag `class`; the product contract's four tables created and all 26 columns tagged from the contract; one string masking policy attached to the tag; the non-personal columns read (an account's name and plan) stayed readable. Source: [data-platform-architecture/results/poc-snowflake.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-snowflake.json)
- **3 policies** on the personal tag, one per data type: a personal DATE and a personal NUMBER column stayed readable under the string policy until a policy of their own type was attached. Snowflake Enterprise 10.42: a second string policy on the same tag was refused (391837, Tag is already assigned to a masking policy with same data-type); a date and a number policy attached to the tag masked the other two columns. Source: [data-platform-architecture/results/poc-snowflake.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-snowflake.json)
- **1 of 5** accounts visible on Snowflake through a row access policy keyed to the caller's role. A row access policy on account_id that admits the accounts mapped to CURRENT_ROLE() in a mapping table; moving the mapping moved the scope, two roles each saw their own account, an unmapped role saw no rows. Source: [data-platform-architecture/results/poc-snowflake.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-snowflake.json)
- **caller-chosen** the account a restricted role read through a Snowflake row access policy keyed to a session variable, after setting the variable itself. Snowflake Enterprise 10.42: row access policies on $account_id and on GETVARIABLE('ACCOUNT_ID') scoped each request to the account set; a session under a restricted role ran SET account_id = 2, then 4, and read that account's 200 rows each time. Source: [data-platform-architecture/results/poc-snowflake.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-snowflake.json)
- **8 of 8** governance objects Terraform owned on Snowflake, the masking policy's body included, with a clean plan after applying; it took two applies, an ignore rule for one drift and a detach before destroy. OpenTofu 1.13.9 and the Snowflake provider 2.24.0 from an empty state: schema, tag, table, column tags, masking policy, the policy on the tag, reader role, grants; eleven resources; a row read back masked for the owner and readable for the reader. Source: [data-platform-architecture/results/poc-snowflake-terraform.json](https://github.com/technobasant/data-platform-architecture/blob/main/results/poc-snowflake-terraform.json)
<!-- evidence:end -->
