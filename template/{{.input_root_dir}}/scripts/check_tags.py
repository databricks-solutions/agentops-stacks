#!/usr/bin/env python3
"""Fail CI when a bundle resource would deploy without cost-attribution tags.

Budgets filter on tags, so an untagged resource is spend that no budget sees.
The required keys are the keys of `presets.tags` in databricks.yml.

Usage (run from the bundle root, with workspace auth):
    databricks bundle validate -t staging -o json | python3 scripts/check_tags.py
    ... | python3 scripts/check_tags.py --policy-required-targets staging,prod

Checks, per resource type:
  * Tag maps/lists (jobs, pipelines, clusters, instance pools, SQL warehouses,
    serving endpoints, Lakebase, experiments) must carry every required key.
  * Resources tagged only through a serverless usage policy (Apps, Vector
    Search endpoints, serverless jobs and pipelines) must set budget_policy_id
    or usage_policy_id. This is an error for the prod target (pass
    --policy-required-targets to change that) and a warning elsewhere, so a
    fresh scaffold's CI passes before an admin has created the usage policy,
    but untagged serverless spend can't be promoted to prod.
  * Unity Gateway model and MCP services have no bundle tag field. They are
    tagged after deploy by scripts/apply_service_tags.py, so they're listed
    but not checked here.

Exit code: 0 when clean (warnings allowed), 1 on any error.
"""

import argparse
import json
import sys

DEFAULT_POLICY_REQUIRED_TARGETS = ("prod",)

# resource type -> path to its tags, and whether they're a map or a key/value list
TAG_FIELDS = {
    "jobs": (["tags"], "map"),
    "pipelines": (["tags"], "map"),
    "clusters": (["custom_tags"], "map"),
    "instance_pools": (["custom_tags"], "map"),
    "sql_warehouses": (["tags", "custom_tags"], "list"),
    "model_serving_endpoints": (["tags"], "list"),
    "postgres_projects": (["custom_tags"], "list"),
    "database_instances": (["custom_tags"], "list"),
    "experiments": (["tags"], "list"),
}
# Serverless resources that bill only under their usage policy's tags.
POLICY_ONLY = {"apps", "vector_search_endpoints"}
SERVICE_TAGGED = {"model_services", "model_provider_services", "mcp_services"}


def _get(obj, path):
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _tag_keys(value, shape):
    if not value:
        return set()
    if shape == "map":
        return {k for k, v in value.items() if v not in (None, "")}
    return {t.get("key") for t in value if isinstance(t, dict) and t.get("value") not in (None, "")}


def _has_policy(resource):
    return bool(resource.get("budget_policy_id") or resource.get("usage_policy_id"))


def _is_serverless_job(job):
    tasks = job.get("tasks") or []
    # No tasks means no compute yet, so there's no serverless spend to tag.
    if not tasks or job.get("job_clusters"):
        return False
    return not any(
        t.get("new_cluster") or t.get("existing_cluster_id") or t.get("job_cluster_key")
        for t in tasks
    )


def check(config, policy_required_targets=DEFAULT_POLICY_REQUIRED_TARGETS):
    """Return (errors, warnings, notes) for a `bundle validate -o json` document."""
    errors, warnings, notes = [], [], []
    required = set((_get(config, ["presets", "tags"]) or {}).keys())
    dev_mode = _get(config, ["bundle", "mode"]) == "development"
    # Development mode adds its own "dev" tag to presets; it isn't a cost key.
    required.discard("dev")
    if not required:
        return ["presets.tags is not set in databricks.yml; there are no cost tags to apply."], [], []

    target = _get(config, ["bundle", "target"])
    policy_problems = errors if (target in policy_required_targets and not dev_mode) else warnings
    for rtype, items in (config.get("resources") or {}).items():
        for name, res in (items or {}).items():
            ref = f"resources.{rtype}.{name}"
            if rtype in TAG_FIELDS:
                path, shape = TAG_FIELDS[rtype]
                missing = sorted(required - _tag_keys(_get(res, path), shape))
                if missing:
                    errors.append(f"{ref} is missing cost tag(s): {', '.join(missing)}")
            needs_policy = (
                rtype in POLICY_ONLY
                or (rtype == "pipelines" and res.get("serverless"))
                or (rtype == "jobs" and _is_serverless_job(res))
            )
            if needs_policy and not _has_policy(res):
                policy_problems.append(
                    f"{ref} runs on serverless but has no budget_policy_id, so its usage is "
                    "untagged. Wire a usage policy (scripts/enable_usage_policy.py)."
                )
            if rtype == "jobs" and name == "spend_monitor" and not dev_mode:
                if not (_get(res, ["email_notifications", "on_failure"]) or []):
                    warnings.append(f"{ref} has no spend_alert_emails, so an over-budget run notifies no one")
            if rtype in SERVICE_TAGGED:
                notes.append(f"{ref}: tagged after deploy by scripts/apply_service_tags.py")
    return errors, warnings, notes


def main():
    parser = argparse.ArgumentParser(description="Check cost tags in `bundle validate -o json` output (stdin).")
    parser.add_argument("--policy-required-targets", default=",".join(DEFAULT_POLICY_REQUIRED_TARGETS),
                        help="comma-separated targets where a missing usage policy is an error (default: prod)")
    args = parser.parse_args()
    try:
        config = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        print(f"check_tags: expected `databricks bundle validate -o json` on stdin ({exc})", file=sys.stderr)
        return 1
    required = tuple(t for t in args.policy_required_targets.split(",") if t)
    errors, warnings, notes = check(config, required)
    for n in notes:
        print(f"note: {n}")
    for w in warnings:
        print(f"warning: {w}")
    for e in errors:
        print(f"error: {e}")
    if errors:
        print(f"check_tags: {len(errors)} error(s). See docs/usage-tracking.md.", file=sys.stderr)
        return 1
    print("check_tags: all resources carry the cost tags.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
