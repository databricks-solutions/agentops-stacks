#!/usr/bin/env python3
"""Apply the bundle's cost tags to its Unity Gateway services as service tags.

Unity Gateway model, model provider, and MCP services are Unity Catalog securables with no tag
field in the bundle schema yet, so `bundle deploy` can't tag them. Budgets
match *service tags*, so an untagged service is LLM spend no budget sees.
CI runs this right after `databricks bundle deploy`; remove it once
`model_services` gains a `tags` field.

Tags come from `presets.tags` in databricks.yml (the same map as every other
resource). Existing keys with a different value are updated; tags this script
doesn't manage are left alone.

Usage (bundle root, workspace auth):
    python3 scripts/apply_service_tags.py -t staging [--dry-run]

Permissions: the deployer owns the services it created, which is enough. For
governed tag keys, it also needs ASSIGN on the tag policy.
"""

import argparse
import json
import subprocess
import sys

ENTITY_TYPES = {
    "model_services": "model-services",
    "model_provider_services": "model-provider-services",
    "mcp_services": "mcp-services",
}
ID_FIELDS = {
    "model_services": "model_service_id",
    "model_provider_services": "model_provider_service_id",
    "mcp_services": "mcp_service_id",
}


def _cli(*args):
    result = subprocess.run(["databricks", *args], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return result.stdout


def services(config):
    """Yield (entity_type, full_name) for each Gateway service in the bundle."""
    for rtype, entity_type in ENTITY_TYPES.items():
        for key, res in ((config.get("resources") or {}).get(rtype) or {}).items():
            parent = (res.get("parent") or "").removeprefix("schemas/")
            service_id = res.get(ID_FIELDS[rtype])
            if not parent or not service_id:
                raise ValueError(f"resources.{rtype}.{key} needs parent and {ID_FIELDS[rtype]}")
            yield entity_type, f"{parent}.{service_id}"


def desired_tags(config):
    tags = dict((config.get("presets") or {}).get("tags") or {})
    tags.pop("dev", None)  # development mode's per-user tag isn't a cost key
    return tags


def plan(current, desired):
    """Return (to_create, to_update) dicts of key -> value."""
    create = {k: v for k, v in desired.items() if k not in current}
    update = {k: v for k, v in desired.items() if k in current and current[k] != v}
    return create, update


def current_tags(entity_type, name):
    data = json.loads(_cli("entity-tag-assignments", "list", entity_type, name, "-o", "json") or "[]")
    if isinstance(data, dict):
        data = data.get("tag_assignments", [])
    return {t["tag_key"]: t.get("tag_value", "") for t in data}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("-t", "--target", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    config = json.loads(_cli("bundle", "validate", "-t", args.target, "-o", "json"))
    desired = desired_tags(config)
    found = list(services(config))
    if not found:
        print("apply_service_tags: no Unity Gateway services in this bundle; nothing to do.")
        return 0
    if not desired:
        print("apply_service_tags: presets.tags is empty; set cost tags in databricks.yml.", file=sys.stderr)
        return 1

    failed = False
    for entity_type, name in found:
        try:
            create, update = plan(current_tags(entity_type, name), desired)
            for key, value in create.items():
                print(f"{name}: add {key}={value}")
                if not args.dry_run:
                    _cli("entity-tag-assignments", "create", name, key, entity_type, "--tag-value", value)
            for key, value in update.items():
                print(f"{name}: set {key}={value}")
                if not args.dry_run:
                    _cli("entity-tag-assignments", "update", entity_type, name, key, "tag_value",
                         "--tag-value", value)
            if not create and not update:
                print(f"{name}: service tags up to date")
        except RuntimeError as exc:
            failed = True
            hint = ""
            if "PERMISSION_DENIED" in str(exc) or "permission" in str(exc).lower():
                hint = " (governed tag? the deployer needs ASSIGN on the tag policy)"
            print(f"error: {name}: {exc}{hint}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
