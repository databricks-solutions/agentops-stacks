#!/usr/bin/env python3
"""Validate inputs for agentops-stacks scaffolding.

Usage:
    python validate_inputs.py --config <path-to-json>

The JSON file should contain all input_* keys from databricks_template_schema.json.
Exits 0 if all inputs are valid, non-zero with descriptive messages otherwise.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{2,}$")
VALID_CLOUDS = {"aws", "azure", "gcp"}
VALID_CICD = {
    "github_actions",
    "github_actions_for_github_enterprise_servers",
    "azure_devops",
    "gitlab",
}
VALID_MEMORY_TYPES = {"short_term", "long_term", "both"}
VALID_EVAL_SOURCES = {"synthetic", "manual", "production_traces", "existing"}
YES_NO = {"yes", "no"}
# Serverless usage policy ID: a UUID, or blank to skip (kept in sync with the schema pattern).
USAGE_POLICY_ID_PATTERN = re.compile(
    r"^$|^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
# Keep in sync with input_extra_cost_tags in databricks_template_schema.json.
EXTRA_COST_TAGS_PATTERN = re.compile(
    r"^$|^[A-Za-z0-9_.:@+-]+=[A-Za-z0-9_.:@+-]*(,[A-Za-z0-9_.:@+-]+=[A-Za-z0-9_.:@+-]*)*$"
)
TAG_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_.:@+-]+$")


def validate(config: dict) -> tuple[list[str], list[str]]:
    """Returns (errors, warnings)."""
    errors = []
    warnings = []

    # --- Required infra inputs ---
    name = config.get("input_project_name", "")
    if not NAME_PATTERN.match(name):
        errors.append(
            f"Invalid project_name '{name}'. "
            "Must start with a lowercase letter, contain only lowercase letters/digits/underscores, "
            "and be at least 3 characters. Examples: my_agent, rag_bot_v2"
        )

    agent_name = config.get("input_initial_agent_name", "")
    if not NAME_PATTERN.match(agent_name):
        errors.append(
            f"Invalid initial_agent_name '{agent_name}'. "
            "Same rules as project_name: lowercase letters/digits/underscores, min 3 chars."
        )

    cloud = config.get("input_cloud", "")
    if cloud not in VALID_CLOUDS:
        errors.append(f"Invalid cloud '{cloud}'. Must be one of: {', '.join(sorted(VALID_CLOUDS))}")

    cicd = config.get("input_cicd_platform", "")
    if cicd not in VALID_CICD:
        errors.append(f"Invalid cicd_platform '{cicd}'. Must be one of: {', '.join(sorted(VALID_CICD))}")

    dest = config.get("destination", "")
    if dest:
        path = Path(dest)
        if not path.exists():
            errors.append(f"Destination '{dest}' does not exist.")
        elif not path.is_dir():
            errors.append(f"Destination '{dest}' is not a directory.")
        else:
            try:
                subprocess.run(
                    ["git", "rev-parse", "--show-toplevel"],
                    cwd=str(path),
                    capture_output=True,
                    check=True,
                )
            except (subprocess.CalledProcessError, FileNotFoundError):
                warnings.append(
                    f"WARNING: '{dest}' is not inside a Git folder. "
                    "The Workspace UI Deployments panel won't appear. "
                    "Proceed with CLI-only deploy, or move into a Git folder first."
                )

    # --- Agent architecture inputs (yes/no enums) ---
    for key in [
        "input_use_vector_search",
        "input_has_chunked_table",
        "input_use_lakebase",
        "input_use_uc_functions",
        "input_uc_functions_exist",
    ]:
        val = config.get(key, "no")
        if val not in YES_NO:
            errors.append(f"Invalid {key} '{val}'. Must be 'yes' or 'no'.")

    # Schema default is "yes", unlike the inputs above.
    cost_tags = config.get("input_enable_cost_tags", "yes")
    if cost_tags not in YES_NO:
        errors.append(f"Invalid input_enable_cost_tags '{cost_tags}'. Must be 'yes' or 'no'.")

    # --- Conditional validations ---
    if config.get("input_use_vector_search") == "no" and config.get("input_has_chunked_table") == "yes":
        warnings.append(
            "input_has_chunked_table is 'yes' but vector search is disabled. "
            "The chunked table setting will be ignored."
        )

    if config.get("input_use_lakebase") == "yes":
        mem = config.get("input_memory_type", "short_term")
        if mem not in VALID_MEMORY_TYPES:
            errors.append(f"Invalid memory_type '{mem}'. Must be one of: {', '.join(sorted(VALID_MEMORY_TYPES))}")

    if config.get("input_use_uc_functions") == "no" and config.get("input_uc_functions_exist") == "yes":
        warnings.append(
            "input_uc_functions_exist is 'yes' but UC functions are disabled. "
            "The setting will be ignored."
        )

    # --- Usage tracking ---
    policy_id = config.get("input_usage_policy_id") or ""
    if not isinstance(policy_id, str) or not USAGE_POLICY_ID_PATTERN.fullmatch(policy_id):
        errors.append(
            f"Invalid usage_policy_id {policy_id!r}. Must be a UUID or blank."
        )
        policy_id = ""
    if cost_tags == "no" and policy_id:
        warnings.append(
            "input_usage_policy_id is set but cost tags are disabled. "
            "The policy ID will be ignored."
        )
    elif cost_tags == "yes" and not policy_id:
        warnings.append(
            "No usage policy ID: resources are tagged, but serverless usage (Apps, "
            "Vector Search, Lakebase) stays untagged until one is set. "
            "See docs/usage-tracking.md in the generated project."
        )

    project_key = config.get("input_project_tag_key") or "project"
    if not isinstance(project_key, str) or not TAG_KEY_PATTERN.fullmatch(project_key):
        errors.append(
            f"Invalid project_tag_key {project_key!r}. Use letters, digits, and _ . : @ + - only."
        )
        project_key = "project"
    elif project_key in {"environment", "agent"}:
        errors.append(f"project_tag_key can't be {project_key!r}; that key is set automatically.")
    reserved_keys = {project_key, "environment", "agent"}

    extra_tags = config.get("input_extra_cost_tags") or ""
    if not isinstance(extra_tags, str) or not EXTRA_COST_TAGS_PATTERN.fullmatch(extra_tags):
        errors.append(
            f"Invalid extra_cost_tags {extra_tags!r}. Use comma-separated key=value "
            "pairs with no spaces (e.g. cost_center=1234,owner=ml-platform), or blank."
        )
    elif extra_tags:
        keys = [pair.split("=", 1)[0] for pair in extra_tags.split(",")]
        reserved = sorted((reserved_keys).intersection(keys))
        if reserved:
            errors.append(
                f"extra_cost_tags can't set reserved key(s) {', '.join(reserved)}; "
                "they are set automatically."
            )
        if len(set(keys)) != len(keys):
            errors.append("extra_cost_tags has a duplicate key.")
        if cost_tags == "no":
            warnings.append(
                "input_extra_cost_tags is set but cost tags are disabled. "
                "The extra tags will be ignored."
            )

    llm_routing = config.get("input_llm_routing", "direct")
    if llm_routing not in {"direct", "gateway"}:
        errors.append(f"Invalid input_llm_routing '{llm_routing}'. Must be 'direct' or 'gateway'.")
    elif llm_routing == "gateway":
        warnings.append(
            "input_llm_routing is 'gateway': the bundle model_services resource is Beta and the "
            "workspace needs Unity Gateway. The app's service principal also needs USE CATALOG "
            "and USE SCHEMA on the project schema."
        )

    spend_alerts = config.get("input_enable_spend_alerts", "no")
    if spend_alerts not in YES_NO:
        errors.append(f"Invalid input_enable_spend_alerts '{spend_alerts}'. Must be 'yes' or 'no'.")
    elif spend_alerts == "yes" and cost_tags == "no":
        warnings.append(
            "input_enable_spend_alerts is 'yes' but cost tags are disabled. "
            "The spend monitor filters on tags, so it won't be created."
        )

    # --- Eval dataset source ---
    eval_source = config.get("input_eval_dataset_source", "synthetic")
    if eval_source not in VALID_EVAL_SOURCES:
        errors.append(
            f"Invalid eval_dataset_source '{eval_source}'. "
            f"Must be one of: {', '.join(sorted(VALID_EVAL_SOURCES))}"
        )

    return errors, warnings


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] != "--config":
        print(f"Usage: {sys.argv[0]} --config <path-to-json>", file=sys.stderr)
        return 2

    config_path = Path(sys.argv[2])
    if not config_path.exists():
        print(f"ERROR: Config file not found: {config_path}", file=sys.stderr)
        return 2

    config = json.loads(config_path.read_text())
    errors, warnings = validate(config)

    for w in warnings:
        print(w, file=sys.stderr)

    if errors:
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        return 1

    print("All inputs valid.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
