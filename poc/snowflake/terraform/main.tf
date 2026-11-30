# Criterion 7 of the proof of concept: how much of the governance the PoC built with SQL
# (run.py's masking experiment) Terraform can own on Snowflake. The same objects as the
# Databricks half's terraform/main.tf, in their own schema: the classification tag, a schema,
# the users table, the tag on each column, the masking policy (its body is in the resource),
# the tag-to-policy association, a reader role and the grants.
#
# The provider reads its connection from the environment (poc/snowflake/terraform.py sets
# it): SNOWFLAKE_ORGANIZATION_NAME, SNOWFLAKE_ACCOUNT_NAME, SNOWFLAKE_USER, SNOWFLAKE_ROLE,
# SNOWFLAKE_WAREHOUSE, SNOWFLAKE_AUTHENTICATOR=SNOWFLAKE_JWT and SNOWFLAKE_PRIVATE_KEY.

terraform {
  required_providers {
    snowflake = {
      source  = "snowflakedb/snowflake"
      version = "2.24.0"
    }
  }
}

# snowflake_table is a Preview resource: the provider refuses it until it is enabled here.
provider "snowflake" {
  preview_features_enabled = ["snowflake_table_resource"]
}

variable "database" {
  type    = string
  default = "DPA_POC"
}

# Snowflake checks that the tag named in the policy body exists when it creates the policy, and the
# provider attaches a policy to a tag through the tag's own `masking_policies` argument. So the
# tag must exist before the policy and be changed after it: the first apply runs with this false,
# the second with true (and the destroy goes back to false first).
variable "attach_policy" {
  type    = bool
  default = true
}

variable "warehouse" {
  type        = string
  description = "The warehouse the reader role may use"
}

locals {
  schema  = "TF"
  classes = ["public", "internal", "confidential", "personal"]
  # The users table of the product contract, with each column's classification.
  columns = {
    USER_ID   = { type = "NUMBER(38,0)", class = "internal" }
    EMAIL     = { type = "VARCHAR", class = "personal" }
    FULL_NAME = { type = "VARCHAR", class = "personal" }
    ROLE      = { type = "VARCHAR", class = "internal" }
  }
  by_class = { for c in local.classes : c => [for k, v in local.columns : k if v.class == c] }
  # The policy's identifier as a string: a reference to the resource would make the tag depend on it.
  policy_id = format("\"%s\".\"%s\".\"MASK_PERSONAL\"", var.database, local.schema)
}

resource "snowflake_schema" "poc" {
  database = var.database
  name     = local.schema
}

resource "snowflake_account_role" "readers" {
  name    = "DPA_POC_TF_PERSONAL_READERS"
  comment = "May read personal columns unmasked"
}

# One masking policy per data type: this one is for strings. The body asks the tag.
resource "snowflake_masking_policy" "mask_personal" {
  database = var.database
  schema   = snowflake_schema.poc.name
  name     = "MASK_PERSONAL"
  argument {
    name = "V"
    type = "VARCHAR"
  }
  return_data_type = "VARCHAR"
  depends_on       = [snowflake_tag.class]
  body             = <<-EOF
    CASE WHEN SYSTEM$GET_TAG_ON_CURRENT_COLUMN('${var.database}.${local.schema}.CLASS') = 'personal'
              AND NOT IS_ROLE_IN_SESSION('${snowflake_account_role.readers.name}')
         THEN '***' ELSE V END
  EOF
}

# The tag, and in it the association with the masking policy (the provider has no separate resource).
resource "snowflake_tag" "class" {
  database               = var.database
  schema                 = snowflake_schema.poc.name
  name                   = "CLASS"
  comment                = "Data classification (data-platform-architecture)"
  ordered_allowed_values = local.classes
  masking_policies       = var.attach_policy ? [local.policy_id] : []
}

resource "snowflake_table" "users" {
  database = var.database
  schema   = snowflake_schema.poc.name
  name     = "USERS"
  dynamic "column" {
    for_each = local.columns
    content {
      name = column.key
      type = column.value.type
    }
  }
  # The tag's policy shows up on every string column the tag reaches, and the table resource reads
  # it back as a masking_policy of the column that the configuration does not declare: without
  # this, every plan after the apply proposes to remove it.
  lifecycle {
    ignore_changes = [
      column[0].masking_policy, column[1].masking_policy, column[2].masking_policy, column[3].masking_policy,
    ]
  }
}

# One association per classification, over the columns that have it.
resource "snowflake_tag_association" "class" {
  for_each           = { for c, cols in local.by_class : c => cols if length(cols) > 0 }
  object_type        = "COLUMN"
  object_identifiers = [for col in each.value : format("%s.\"%s\"", snowflake_table.users.fully_qualified_name, col)]
  tag_id             = snowflake_tag.class.fully_qualified_name
  tag_value          = each.key
}

resource "snowflake_grant_privileges_to_account_role" "database" {
  account_role_name = snowflake_account_role.readers.name
  privileges        = ["USAGE"]
  on_account_object {
    object_type = "DATABASE"
    object_name = var.database
  }
}

resource "snowflake_grant_privileges_to_account_role" "warehouse" {
  account_role_name = snowflake_account_role.readers.name
  privileges        = ["USAGE"]
  on_account_object {
    object_type = "WAREHOUSE"
    object_name = var.warehouse
  }
}

resource "snowflake_grant_privileges_to_account_role" "schema" {
  account_role_name = snowflake_account_role.readers.name
  privileges        = ["USAGE"]
  on_schema {
    schema_name = snowflake_schema.poc.fully_qualified_name
  }
}

resource "snowflake_grant_privileges_to_account_role" "table" {
  account_role_name = snowflake_account_role.readers.name
  privileges        = ["SELECT"]
  on_schema_object {
    object_type = "TABLE"
    object_name = snowflake_table.users.fully_qualified_name
  }
}
