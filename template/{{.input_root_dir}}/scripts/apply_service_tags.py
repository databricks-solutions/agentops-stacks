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
    python3 scripts/apply_service_tags.py -t staging [--dry-run] [--bundle-json bundle-staging.json]

Permissions: the deployer owns the services it created, which is enough. For
governed tag keys, it also needs ASSIGN on the tag policy.
"""

import argparse
import json
import os
import re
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


REFERENCE = re.compile(r"\$\{resources\.([a-z_]+)\.([A-Za-z0-9_-]+)\.([a-z_]+)\}")


def resolve(value, config):
    """Resolve ${resources.<type>.<key>.<field>} from the validated config.

    `bundle validate` leaves resource references unresolved (they're filled in
    at deploy), e.g. a service parent of schemas/${var.catalog}.${resources.schemas.x.name}.
    """
    def lookup(match):
        rtype, key, field = match.groups()
        found = (((config.get("resources") or {}).get(rtype) or {}).get(key) or {}).get(field)
        if not isinstance(found, str) or "${" in found:
            raise ValueError(f"can't resolve {match.group(0)} from the bundle config")
        return found
    return REFERENCE.sub(lookup, value)


def services(config):
    """Yield (entity_type, full_name) for each Gateway service in the bundle."""
    for rtype, entity_type in ENTITY_TYPES.items():
        for key, res in ((config.get("resources") or {}).get(rtype) or {}).items():
            parent = resolve(res.get("parent") or "", config).removeprefix("schemas/")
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


def _hint(message):
    lowered = message.lower()
    if "not an allowed value" in lowered or "tag policy" in lowered:
        return ("\n  This key is a governed tag. Add the value to the tag policy (needs MANAGE on it), "
                "or change the value in presets.tags. Budgets can't match this service until it's tagged.")
    if "permission" in lowered:
        return "\n  The deployer needs APPLY TAG on the service, and ASSIGN on governed tag policies."
    return ""


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("-t", "--target", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--bundle-json", help="reuse `bundle validate -t <target> -o json` output instead of rerunning it")
    args = parser.parse_args()

    # The CI check step writes --bundle-json only when check_tags.py runs, so fall
    # back to a fresh validate if the file isn't there.
    if args.bundle_json and os.path.exists(args.bundle_json):
        with open(args.bundle_json) as f:
            config = json.load(f)
    else:
        config = json.loads(_cli("bundle", "validate", "-t", args.target, "-o", "json"))
    desired = desired_tags(config)
    try:
        found = list(services(config))
    except ValueError as exc:
        print(f"apply_service_tags: {exc}", file=sys.stderr)
        return 1
    if not found:
        print("apply_service_tags: no Unity Gateway services in this bundle; nothing to do.")
        return 0
    if not desired:
        # check_tags.py is the gate for missing cost tags; don't fail the deploy twice.
        print("apply_service_tags: presets.tags is empty; no service tags to apply.", file=sys.stderr)
        return 0

    failed = False
    for entity_type, name in found:
        try:
            create, update = plan(current_tags(entity_type, name), desired)
        except RuntimeError as exc:
            failed = True
            print(f"error: {name}: {exc}", file=sys.stderr)
            continue
        if not create and not update:
            print(f"{name}: service tags up to date")
        changes = [("add", k, v) for k, v in create.items()] + [("set", k, v) for k, v in update.items()]
        for verb, key, value in changes:
            print(f"{name}: {verb} {key}={value}")
            if args.dry_run:
                continue
            try:
                if verb == "add":
                    _cli("entity-tag-assignments", "create", name, key, entity_type, "--tag-value", value)
                else:
                    _cli("entity-tag-assignments", "update", entity_type, name, key, "tag_value",
                         "--tag-value", value)
            except RuntimeError as exc:
                failed = True
                print(f"error: {name}: {key}={value}: {exc}{_hint(str(exc))}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
