#!/usr/bin/env python3
"""Create the budgets declared in governance/budgets.yml (admin-run).

Budgets aren't bundle resources, and only an account admin, a workspace admin
(for their workspaces), or a delegated Budget Manager can create them. This
script turns the project's declarative spec into `databricks account budgets`
calls so the admin step is reviewable and repeatable.

Per target it can create two budgets, both filtered on the project's cost tags
(<project key>=<project name>, environment=<target>, plus any `filter_tags`;
the project key is `cost.project_tag_key` in the manifest, default "project"):

  <project>-<target>-all      all resources, alert-only (email)
  <project>-<target>-gateway  Unity Gateway spend; the last shared threshold can
                              block usage, plus optional per-user caps

Unity Gateway budgets match *service tags*, so the project's model services must
carry the cost tags (scripts/apply_service_tags.py runs after every deploy).

Usage (project root; needs an ACCOUNT-level CLI profile):
    python3 scripts/apply_budgets.py -p <account-profile> [--target prod] [--dry-run] [--replace]

Idempotent: a budget whose display name already exists is left alone when it
matches the spec. If it differs, the script stops and reports the difference;
budget filters are immutable, so --replace creates the new budget and then deletes the old one.
"""

import argparse
import decimal
import json
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC_FILE = ROOT / "governance" / "budgets.yml"
MANIFEST_FILE = ROOT / ".agentops-stacks" / "manifest.yml"
MAX_SHARED_ALERTS = 4  # per time period
PERIODS = {"daily": "DAY", "monthly": "MONTH"}


class SpecError(ValueError):
    pass


def _threshold(value, where):
    try:
        amount = float(value)
    except (TypeError, ValueError):
        raise SpecError(f"{where}: threshold {value!r} is not a number")
    if not 0 < amount <= 1_000_000_000:
        raise SpecError(f"{where}: threshold {value!r} must be between 0 and 1,000,000,000")
    return _plain(value)


def _plain(value):
    """Exact decimal string without exponent notation: 1500000 -> '1500000', 12.50 -> '12.5'."""
    text = format(decimal.Decimal(str(value)).normalize(), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _shared_alerts(cfg, recipients, where, block_last=False):
    alerts = []
    for period_key, period in PERIODS.items():
        values = cfg.get(f"{period_key}_usd") or []
        if not values:
            continue
        thresholds = [_threshold(v, f"{where}.{period_key}_usd") for v in values]
        if len(set(thresholds)) != len(thresholds):
            raise SpecError(f"{where}.{period_key}_usd: thresholds must be unique")
        if len(thresholds) > MAX_SHARED_ALERTS:
            raise SpecError(f"{where}.{period_key}_usd: at most {MAX_SHARED_ALERTS} thresholds")
        thresholds.sort(key=float)
        for i, threshold in enumerate(thresholds):
            actions = [{"action_type": "EMAIL_NOTIFICATION", "target": r} for r in recipients]
            if block_last and i == len(thresholds) - 1:
                actions.append({"action_type": "BLOCK_USAGE"})
            if not actions:
                raise SpecError(f"{where}: set recipients (or block) so alerts have an action")
            alerts.append({
                "time_period": period,
                "trigger_type": "CUMULATIVE_SPENDING_EXCEEDED",
                "quantity_type": "LIST_PRICE_DOLLARS_USD",
                "quantity_threshold": threshold,
                "scope_type": "ALERT_CONFIGURATION_SCOPE_TYPE_SHARED",
                "action_configurations": actions,
            })
    return alerts


def _per_user_alert(cfg, where):
    per_user = cfg.get("per_user")
    if not per_user:
        return []
    periods = [p for p in PERIODS if f"{p}_usd" in per_user]
    if len(periods) != 1:
        raise SpecError(f"{where}.per_user: set exactly one of daily_usd or monthly_usd")
    period = periods[0]
    overrides = []
    for i, o in enumerate(per_user.get("overrides") or []):
        if not isinstance(o.get("principal_id"), int):
            raise SpecError(f"{where}.per_user.overrides[{i}]: principal_id must be the numeric user or group ID")
        overrides.append({
            "principal_id": o["principal_id"],
            "override_threshold": _threshold(o.get(f"{period}_usd"), f"{where}.per_user.overrides[{i}]"),
        })
    alert = {
        "time_period": PERIODS[period],
        "trigger_type": "CUMULATIVE_SPENDING_EXCEEDED",
        "quantity_type": "LIST_PRICE_DOLLARS_USD",
        "quantity_threshold": _threshold(per_user[f"{period}_usd"], f"{where}.per_user"),
        "scope_type": "ALERT_CONFIGURATION_SCOPE_TYPE_PER_USER",
        "action_configurations": [{"action_type": "BLOCK_USAGE"}],
    }
    if overrides:
        alert["principal_overrides"] = overrides
    return [alert]


def _filter(project, target, spec, project_key="project"):
    extra = spec.get("filter_tags") or {}
    reserved = sorted({project_key, "environment"} & set(extra))
    if reserved:
        raise SpecError(f"filter_tags can't set {', '.join(reserved)}; the project and target set them")
    tags = {project_key: project, "environment": target, **extra}
    result = {"tags": [
        {"key": k, "value": {"operator": "IN", "values": [str(v)]}} for k, v in tags.items()
    ]}
    workspace_id = (spec.get("workspace_ids") or {}).get(target)
    if workspace_id is not None:
        if not isinstance(workspace_id, int):
            raise SpecError(f"workspace_ids.{target} must be a numeric workspace ID")
        result["workspace_id"] = {"operator": "IN", "values": [workspace_id]}
    return result


def build_budgets(project, spec, only_target=None, project_key="project"):
    """Return a list of create-request bodies ({"budget": {...}}) for the spec."""
    if spec.get("version") != 1:
        raise SpecError("governance/budgets.yml: version must be 1")
    recipients = spec.get("recipients") or []
    if not isinstance(recipients, list) or not all(isinstance(r, str) and "@" in r for r in recipients):
        raise SpecError("recipients must be a list of email addresses")
    targets = spec.get("targets") or {}
    if only_target:
        if only_target not in targets:
            raise SpecError(f"target {only_target!r} isn't in governance/budgets.yml")
        targets = {only_target: targets[only_target]}
    bodies = []
    for target, cfg in targets.items():
        where = f"targets.{target}"
        filt = _filter(project, target, spec, project_key)
        if cfg.get("all_resources"):
            alerts = _shared_alerts(cfg["all_resources"], recipients, f"{where}.all_resources")
            if not alerts:
                raise SpecError(f"{where}.all_resources: set daily_usd or monthly_usd")
            bodies.append({"budget": {
                "display_name": f"{project}-{target}-all",
                "resource_type": "BUDGET_RESOURCE_TYPE_ALL_RESOURCES",
                "filter": filt,
                "alert_configurations": alerts,
            }})
        gw = cfg.get("unity_gateway")
        if gw:
            alerts = _shared_alerts(gw, recipients, f"{where}.unity_gateway", block_last=gw.get("block", False))
            alerts += _per_user_alert(gw, f"{where}.unity_gateway")
            if not alerts:
                raise SpecError(f"{where}.unity_gateway: set thresholds or per_user")
            bodies.append({"budget": {
                "display_name": f"{project}-{target}-gateway",
                "resource_type": "BUDGET_RESOURCE_TYPE_UNITY_AI_GATEWAY",
                "include_external_spend": bool(gw.get("include_external_spend", False)),
                "filter": filt,
                "alert_configurations": alerts,
            }})
    if not bodies:
        raise SpecError("governance/budgets.yml declares no budgets")
    return bodies


_COMPARED = ("resource_type", "filter", "alert_configurations", "include_external_spend")
_SERVER_FIELDS = {"alert_configuration_id", "action_configuration_id", "budget_configuration_id",
                  "account_id", "create_time", "update_time"}
_THRESHOLDS = {"quantity_threshold", "override_threshold"}


def _normalize(budget):
    """Comparable view of a budget: drop server-assigned fields, canonicalize amounts."""
    def strip(obj):
        if isinstance(obj, dict):
            return {k: (_plain(v) if k in _THRESHOLDS else strip(v))
                    for k, v in sorted(obj.items()) if k not in _SERVER_FIELDS}
        if isinstance(obj, list):
            return sorted((strip(v) for v in obj), key=lambda v: json.dumps(v, sort_keys=True))
        return obj
    view = {k: budget.get(k) for k in _COMPARED}
    view["include_external_spend"] = bool(view["include_external_spend"])
    return strip(view)


def differs(existing, wanted):
    return _normalize(existing) != _normalize(wanted)


def _cli(profile, *args):
    result = subprocess.run(["databricks", "account", "budgets", *args, "-p", profile, "-o", "json"],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return json.loads(result.stdout) if result.stdout.strip() else {}


def _project_name():
    match = re.search(r"(?m)^project_name:\s*(\S+)", MANIFEST_FILE.read_text())
    if not match:
        raise SpecError(f"no project_name in {MANIFEST_FILE}")
    return match.group(1)


def _project_tag_key():
    match = re.search(r"(?m)^  project_tag_key:\s*(\S+)", MANIFEST_FILE.read_text())
    return match.group(1) if match else "project"


def _record_in_manifest():
    content = MANIFEST_FILE.read_text()
    updated = re.sub(r"(?m)^  budgets: none$", "  budgets: governance/budgets.yml", content)
    if updated != content:
        MANIFEST_FILE.write_text(updated)
        print("Recorded budgets: governance/budgets.yml in .agentops-stacks/manifest.yml")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("-p", "--profile", required=True, help="account-level CLI profile")
    parser.add_argument("--target", help="only this target (default: all in the spec)")
    parser.add_argument("--dry-run", action="store_true", help="print request bodies, change nothing")
    parser.add_argument("--replace", action="store_true", help="delete and recreate budgets that differ")
    args = parser.parse_args()

    try:
        import yaml
    except ImportError:
        sys.exit("apply_budgets.py needs PyYAML: pip install pyyaml")
    try:
        bodies = build_budgets(_project_name(), yaml.safe_load(SPEC_FILE.read_text()) or {}, args.target,
                               _project_tag_key())
    except (SpecError, FileNotFoundError) as exc:
        sys.exit(f"error: {exc}")

    if args.dry_run:
        print(json.dumps(bodies, indent=2))
        return 0

    try:
        listed = _cli(args.profile, "list")
    except RuntimeError as exc:
        sys.exit(f"error: can't list budgets with profile {args.profile!r} (account admin, workspace admin, "
                 f"or Budget Manager required): {exc}")
    if isinstance(listed, dict):
        listed = listed.get("budgets", [])
    existing = {b.get("display_name"): b for b in listed}

    conflicts = 0
    for body in bodies:
        wanted = body["budget"]
        name = wanted["display_name"]
        current = existing.get(name)
        if current and not differs(current, wanted):
            print(f"{name}: up to date")
            continue
        if current and not args.replace:
            conflicts += 1
            print(f"{name}: differs from governance/budgets.yml. Filters are immutable; "
                  "rerun with --replace to delete and recreate it.", file=sys.stderr)
            continue
        # Create first, then delete the old budget, so a failed create never
        # leaves the project without a budget (or without its block action).
        try:
            created = _cli(args.profile, "create", "--json", json.dumps(body))
        except RuntimeError as exc:
            conflicts += 1
            print(f"{name}: create failed, existing budget left in place: {exc}", file=sys.stderr)
            continue
        budget_id = (created.get("budget") or {}).get("budget_configuration_id", "?")
        print(f"{name}: created ({budget_id})")
        if current:
            try:
                _cli(args.profile, "delete", current["budget_configuration_id"])
                print(f"{name}: deleted the previous version ({current['budget_configuration_id']})")
            except RuntimeError as exc:
                conflicts += 1
                print(f"{name}: new budget created, but deleting the old one failed; delete "
                      f"{current['budget_configuration_id']} by hand: {exc}", file=sys.stderr)

    if conflicts:
        return 1
    _record_in_manifest()
    return 0


if __name__ == "__main__":
    sys.exit(main())
