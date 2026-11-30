"""Criterion 7 of the proof of concept: Terraform's coverage of the governance objects, on Snowflake.

Applies poc/snowflake/terraform/ (OpenTofu or Terraform, with the Snowflake provider) and records
what Terraform owns and whether a plan after the apply is clean:

  1. init, which pins the provider (the lock file is kept);
  2. apply with `attach_policy=false`: the schema, the reader role, the `class` tag, the masking
     policy, the users table, the tag on each column, the grants (Snowflake wants the tag to
     exist before a policy that names it, and the provider attaches the policy through the tag);
  3. apply with `attach_policy=true`: the policy attached to the tag;
  4. a plan, which must show no changes;
  5. a row inserted and read back: the personal columns must come back masked, and unmasked
     for the reader role (the positive control);
  6. destroy; if it fails, detach the policy (apply with `attach_policy=false`) and destroy again.

    python poc/snowflake/terraform.py      # writes results/poc-snowflake-terraform.json

Needs the connection variables of conn.py and `tofu` on the path (set TF to use terraform).
The provider reads its connection from the environment, built here from the same variables.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from conn import ROOT, Snowflake, redact, version, write_result  # noqa: E402

TF_DIR = HERE / "terraform"
RESULT = ROOT / "results" / "poc-snowflake-terraform.json"
SCHEMA = "DPA_POC.TF"
READERS = "DPA_POC_TF_PERSONAL_READERS"
OK = "✔"
NO = "✘"

# The governance objects the masking experiment (run.py) builds, and the Terraform resource type
# that owns each one.
OBJECTS = {
    "the schema": "snowflake_schema",
    "the classification tag": "snowflake_tag",
    "the users table": "snowflake_table",
    "the tag on each column": "snowflake_tag_association",
    "the masking policy, its body inside the resource": "snowflake_masking_policy",
    "the policy attached to the tag": "snowflake_tag",  # the `masking_policies` argument of the tag
    "the reader role": "snowflake_account_role",
    "the grants": "snowflake_grant_privileges_to_account_role",
}


# Two earlier configurations, each run once on 2026-12-01 and since replaced by the one in main.tf.
# The first message is as the provider's debug log printed it; the second is the plan's own text.
EARLIER_ATTEMPTS = [
    {
        "configuration": "the tag's masking_policies referenced the policy resource",
        "step": "apply",
        "exit": 1,
        "failed_resource": "snowflake_masking_policy.mask_personal",
        "provider_summary": "[errors.go:23] object does not exist or not authorized",
        "snowflake_error": (
            "002003 (02000): SQL compilation error: Tag 'DPA_POC.TF.CLASS' does not exist or not "
            "authorized. Your primary role DPA_POC or one of your secondary roles must have at least one "
            "privilege granted on TAG DPA_POC.TF.CLASS."
        ),
        "why": "the policy was created before the tag its body names, which Snowflake checks at creation",
    },
    {
        "configuration": "the same, in two phases, and the users table without a lifecycle block",
        "step": "plan_after_apply",
        "exit": 2,
        "plan": "Plan: 0 to add, 1 to change, 0 to destroy.",
        "changed_resource": "snowflake_table.users",
        "diff": "on each column the policy the tag brought is read back as a masking_policy block "
        "(policy_name and using) that the configuration does not declare: '- masking_policy {...} -> null'",
        "columns_with_the_diff": ["EMAIL", "FULL_NAME", "ROLE"],
    },
]


def account_parts(account: str) -> tuple[str, str]:
    """'ORGANISATION-ACCOUNT' as the provider wants it: the organisation, then the account name."""
    organisation, _, name = account.partition("-")
    if not name:
        raise ValueError("SNOWFLAKE_ACCOUNT must be of the form ORGANISATION-ACCOUNT for the provider")
    return organisation, name


def provider_env(env: dict[str, str], key: str) -> dict[str, str]:
    """The environment the provider reads: key-pair (JWT) authentication, the account as its two
    parts (the provider's `account` and the two parts conflict, so the account itself is dropped)."""
    organisation, name = account_parts(env["SNOWFLAKE_ACCOUNT"])
    out = {k: v for k, v in env.items() if k not in ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_PRIVATE_KEY_FILE")}
    out.update(
        SNOWFLAKE_ORGANIZATION_NAME=organisation,
        SNOWFLAKE_ACCOUNT_NAME=name,
        SNOWFLAKE_AUTHENTICATOR="SNOWFLAKE_JWT",
        SNOWFLAKE_PRIVATE_KEY=key,
        TF_VAR_warehouse=env["SNOWFLAKE_WAREHOUSE"],
    )
    return out


def coverage(kinds: set[str]) -> dict[str, str]:
    """Each governance object, with a tick if Terraform's state holds a resource of its type."""
    return {name: (OK if kind in kinds else NO) for name, kind in OBJECTS.items()}


def kinds_of(state: list[str]) -> set[str]:
    """The resource types in `tofu state list` output ('snowflake_tag.class' and so on)."""
    return {line.split(".")[0] for line in state if line.strip()}


def binary() -> str:
    return os.environ.get("TF", "tofu")


def tf(*args: str, env: dict[str, str]) -> dict:
    command = [binary(), *args, "-no-color"]
    started = time.perf_counter()
    run = subprocess.run(command, cwd=TF_DIR, capture_output=True, text=True, env=env)
    out = {
        "command": " ".join(command[:2]),
        "exit": run.returncode,
        "seconds": round(time.perf_counter() - started, 1),
    }
    if run.returncode not in (0, 2):  # plan -detailed-exitcode returns 2 for changes
        out["error"] = redact((run.stderr or run.stdout)[-2500:])
    print(f"  {' '.join(args[:2])}: exit {run.returncode} in {out['seconds']} s", flush=True)
    return out


def reset(sf: Snowflake) -> None:
    """Start clean: whatever an earlier, interrupted run left behind."""
    sf.sql(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
    sf.sql(f"DROP ROLE IF EXISTS {READERS}")
    for leftover in TF_DIR.glob("terraform.tfstate*"):
        leftover.unlink()


def read_back(sf: Snowflake) -> dict:
    """Insert a row; read it as the owner role (masked) and as the reader role (unmasked)."""
    sf.sql(
        f"INSERT INTO {SCHEMA}.USERS (USER_ID, EMAIL, FULL_NAME, ROLE) "
        "VALUES (1, 'ana@example.test', 'Ana Example', 'admin')"
    )
    owner = os.environ["SNOWFLAKE_ROLE"]
    sql = f"SELECT USER_ID, EMAIL, FULL_NAME, ROLE FROM {SCHEMA}.USERS"
    masked = sf.sql(sql)[0]
    out = {"owner_role": {"email": masked[1], "full_name": masked[2], "role": masked[3]}}
    try:
        sf.sql(f'GRANT ROLE {READERS} TO USER "{os.environ["SNOWFLAKE_USER"]}"')
        sf.role(READERS)
        unmasked = sf.sql(sql)[0]
        out["reader_role"] = {"email": unmasked[1], "full_name": unmasked[2], "role": unmasked[3]}
    finally:
        sf.role(owner)
    return out


def main() -> None:
    key = Path(os.environ["SNOWFLAKE_PRIVATE_KEY_FILE"]).expanduser().read_text()
    env = provider_env(dict(os.environ), key)
    sf = Snowflake(schema=None, query_tag="dpa-poc terraform")
    result: dict = {**version(sf), "started": datetime.now(UTC).isoformat(timespec="seconds")}
    result["earlier_attempts_observed"] = EARLIER_ATTEMPTS
    reset(sf)
    steps = {"init": tf("init", "-input=false", env=env)}
    steps["apply_without_policy_attachment"] = tf(
        "apply", "-auto-approve", "-input=false", "-var=attach_policy=false", env=env
    )
    steps["apply"] = tf("apply", "-auto-approve", "-input=false", "-var=attach_policy=true", env=env)
    steps["plan_after_apply"] = tf("plan", "-detailed-exitcode", "-input=false", env=env)
    state = subprocess.run([binary(), "state", "list"], cwd=TF_DIR, capture_output=True, text=True, env=env)
    resources = [line for line in state.stdout.split() if line]
    if steps["apply"]["exit"] == 0:
        result["row_read_back"] = read_back(sf)
        owner_row = result["row_read_back"]["owner_role"]
        result["personal_columns_masked"] = owner_row["email"] == "***" and owner_row["full_name"] == "***"
        reader_row = result["row_read_back"].get("reader_role", {})
        result["reader_role_sees_real_values"] = reader_row.get("email") == "ana@example.test"
    steps["destroy"] = tf("destroy", "-auto-approve", "-input=false", env=env)
    if steps["destroy"]["exit"] != 0:
        steps["detach_policy"] = tf(
            "apply", "-auto-approve", "-input=false", "-var=attach_policy=false", env=env
        )
        steps["destroy_after_detach"] = tf("destroy", "-auto-approve", "-input=false", env=env)
    leftovers = sf.sql("SHOW SCHEMAS LIKE 'TF' IN DATABASE DPA_POC")
    result["cleaned_up_by_sql_after_the_destroy"] = False
    if leftovers:
        reset(sf)
        result["cleaned_up_by_sql_after_the_destroy"] = True
    sf.close()
    kinds = kinds_of(resources)
    result.update(
        provider="snowflakedb/snowflake 2.24.0",
        tool=subprocess.run([binary(), "version"], capture_output=True, text=True).stdout.splitlines()[0],
        steps=steps,
        in_terraform={"resources": len(resources), "kinds": sorted(kinds), "list": resources},
        coverage=coverage(kinds),
        plan_after_apply_clean=steps["plan_after_apply"]["exit"] == 0,
    )
    write_result(RESULT, result)
    print(f"wrote {RESULT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
