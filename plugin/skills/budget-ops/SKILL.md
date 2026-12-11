---
name: budget-ops
description: Set spend limits and budget alerts for an AgentOps Stacks project — account budgets and Unity Gateway budgets scoped by the project's cost tags, blocking at a threshold, per-user LLM caps, and the account-admin handoff that applies them. Triggers on "budget", "spend limit", "cap cost", "block usage", "cost alert", "limit LLM spend", "how do I stop this project overspending".
---

# budget-ops — Budgets and Spend Limits

Budgets turn the project's cost tags into alerts and limits. They aren't bundle
resources and need an admin, so this skill writes a reviewable spec,
`governance/budgets.yml`, and a script an admin runs to apply it.
Attribution itself (tags, usage policies) is the `usage-tracking-ops` skill;
Gateway rate limits and service tags are `unity-gateway-ops`.

References: [Budgets](https://docs.databricks.com/aws/en/admin/account-settings/budgets),
[Unity Gateway budgets](https://docs.databricks.com/aws/en/ai-gateway/budgets),
[Attribute Gateway spend](https://docs.databricks.com/aws/en/ai-gateway/cost-observability#attribute-spend),
[`account budgets` CLI](https://docs.databricks.com/aws/en/dev-tools/cli/reference/account-budgets-commands).

## When to use

- "set a budget for this project" / "alert me at $X a month"
- "cap or block LLM spend" / "limit tokens per user per day"
- "who can set budgets?" / "why isn't my budget seeing this spend?"

## Controls and who owns them

| Control | Effect | Who can apply it | In the bundle? |
|---|---|---|---|
| Cost tags (`presets.tags`, Lakebase `custom_tags`, usage policy, service tags) | Attribution; every budget filters on these | Deployer (usage policy: workspace admin creates it) | Yes, plus post-deploy service tags |
| Gateway `rate_limits` | Hard per-minute/hour request or token cap | Deployer with `MANAGE` on the service | Yes |
| Account budget (all resources) | Email alerts at up to 4 thresholds per period | Account admin; workspace admin for own workspaces; delegated Budget Manager | No |
| Unity Gateway budget | Alerts; can **block** at the highest shared threshold; per-user daily/monthly caps with group overrides | Same as account budget | No |
| Compute policy (`cluster_policies`) | Hard: required tags and `dbus_per_hour` on classic compute | Workspace admin | Yes (admin deployer) |
| Spend-monitor job (`input_enable_spend_alerts`) | Alert from `system.billing.usage` against a project budget | Deployer, with `SELECT` on system billing tables | Yes |

A developer or CI service principal can't create budgets. Never create,
replace, or delete a budget yourself unless the user explicitly asks and has
an account-level profile with the right role.

## Preflight

1. `.agentops-stacks/manifest.yml` exists. Read its `cost:` block.
2. `cost.tags` is `yes` and `databricks.yml` has `presets.tags`. Without tags a
   filtered budget sees nothing; send the user to `usage-tracking-ops` first.
3. For staging and prod, `cost.usage_policy` is `set`. Otherwise serverless
   usage (Apps, Vector Search) is untagged and missing from every budget.
4. For an LLM spend block, `cost.llm_routing` is `gateway` (or the project has
   Unity Gateway services from `unity-gateway-ops`), and CI runs
   `scripts/apply_service_tags.py`. Unity Gateway budgets match **service
   tags** only. An agent calling a serving endpoint directly isn't covered.
5. Note the tag values budgets will match: `<project_tag_key>` (from the
   manifest's `cost:` block, default `project`) = bundle name, and
   `environment` = target name. They're case-sensitive.
6. If the account governs those keys, the values must be allowed. Unity
   Catalog rejects a service tag whose value isn't in the tag policy, and the
   Gateway budget then sees nothing. Check with
   `databricks tag-policies get-tag-policy <key>`; an empty value list allows
   no values. Adding a value needs `MANAGE` on the tag policy.

## Workflow

1. **Collect inputs** (ask only what isn't known):
   - targets to budget (usually `staging`, `prod`);
   - monthly (or daily) thresholds in list-price USD for all project spend;
   - Gateway thresholds, and whether the highest one blocks;
   - optional per-user cap (`daily_usd` or `monthly_usd`) and group overrides
     (numeric group IDs: `databricks account groups list`);
   - alert recipients (emails; they needn't be Databricks users);
   - optional workspace IDs per target, and any extra filter tags
     (`input_extra_cost_tags` keys such as `cost_center`).
2. **Write `governance/budgets.yml`** using the spec below.
3. **Copy the apply script** from this skill's
   [`references/apply_budgets.py`](references/apply_budgets.py) to the
   project's `scripts/apply_budgets.py`.
4. **Dry run** and show the request bodies:
   `python3 scripts/apply_budgets.py -p <account-profile> --dry-run`
   (needs PyYAML).
5. **Apply, or hand off.** Ask who will run it. With an account-level profile
   and an admin or Budget Manager role, and only on explicit request:
   `python3 scripts/apply_budgets.py -p <account-profile>`. Otherwise write the
   handoff note below for the admin. The script records
   `budgets: governance/budgets.yml` in the manifest after a clean run.
6. **Close the loop.** Point alerts at `docs/cost-runbook.md` (or create it from
   the runbook section below) and commit the spec with the project.

## Spec: `governance/budgets.yml`

```yaml
version: 1
# Emails for every shared alert.
recipients:
  - ml-platform-oncall@example.com
# Optional: limit each target's budgets to its workspace.
workspace_ids:
  prod: 1234567890123456
# Optional extra tag filters. Can't override the project or environment keys.
filter_tags:
  cost_center: "1234"
targets:
  prod:
    all_resources:            # <project>-prod-all: alerts only
      monthly_usd: [800, 1000]
    unity_gateway:            # <project>-prod-gateway: LLM spend through the Gateway
      monthly_usd: [300, 400]
      block: true             # the highest shared threshold blocks usage
      include_external_spend: false  # Beta; immutable after create
      per_user:
        daily_usd: 20
        overrides:
          - principal_id: 987654321   # a group, e.g. the app's service principals
            daily_usd: 200
  staging:
    all_resources:
      monthly_usd: [200]
```

Rules the script enforces: up to 4 unique shared thresholds per period; one
per-user period; numeric principal and workspace IDs; at least one recipient
or block action per alert. Filters are immutable after create, so a changed
budget is only replaced with `--replace`, which creates the new budget and then
deletes the old one (a failed create leaves the old budget in place).

## Admin handoff note

When the user can't apply budgets, give them this to send:

> **Budget request: `<project>`.** Please run, from the repository root with an
> account-level CLI profile:
> `pip install pyyaml && python3 scripts/apply_budgets.py -p <account-profile> --dry-run`,
> review the bodies, then rerun without `--dry-run`. It creates budgets named
> `<project>-<target>-all` and `<project>-<target>-gateway`, filtered on tags
> `<project_tag_key>=<project>` and `environment=<target>`. Spec: `governance/budgets.yml`.
> Alternatively, create them on the account console's budgets page with
> the same thresholds and tag filters. Please also grant me Budget Viewer on each.

## Optional admin controls

- **Usage policies:** `scripts/create_usage_policy.sh <account-profile>` creates
  one per target with the cost tags and wires the IDs in.
- **Compute policy for classic clusters** (workspace-admin deployer only):

  ```yaml
  resources:
    cluster_policies:
      cost_tagged:
        name: ${bundle.name}-cost-tagged
        definition: |
          {
            "custom_tags.project": {"type": "fixed", "value": "<project>"},
            "dbus_per_hour": {"type": "range", "maxValue": 20}
          }
  ```

- **Governed tags** restrict tag *values* on Unity Catalog and workspace
  objects. They don't apply to compute billing tags. If `project` or
  `environment` are governed, the deployer needs `ASSIGN` for service tags.

## Limits to tell the user

- Blocking is approximate: in-flight requests finish, and spend can overshoot.
  Don't present it as an exact cap. Rate limits are the hard throughput cap.
- Spend is measured at list price, without discounts. Emails can lag up to a day.
- Unity Gateway budgets don't cover provisioned-throughput destinations,
  endpoints that bypass the Gateway, or request tags.
- Usage policies are Public Preview; budget webhooks and external spend are Beta.

## Cost runbook

Every alert should map to an action:

| Alert | First check | Actions |
|---|---|---|
| Gateway budget threshold | `system.ai_gateway.usage` by caller identity and `endpoint_tags`; for external models, `system.ai_gateway.external_model_spend` also has the `agent` request tag | Lower `rate_limits`; fix a retry loop or prompt bloat; add a per-user cap |
| Gateway block hit | Was the spike legitimate? | Raise the threshold in `governance/budgets.yml` and rerun with `--replace`, or wait for reset (00:00 UTC daily, monthly) |
| All-resources threshold | `system.billing.usage` by `sku_name`, `usage_metadata` | Scale down Lakebase / Vector Search; check runaway jobs |
| Untagged spend found | `custom_tags` missing `project` | Run `scripts/check_tags.py`; wire the usage policy; rerun `apply_service_tags.py` |

Feed findings back: a cost regression becomes an eval or load-test case, and a
new resource without tags becomes a `check_tags.py` failure in CI.

## Security and operational record

- **Data flow:** billing records (list-price spend by tag, workspace, and
  identity) are read by the budget service; alert emails leave the workspace to
  the listed recipients.
- **Storage and logging:** budget definitions live in the account; the spec is
  in Git. No payloads or prompts are involved.
- **Permissions:** account admin, workspace admin, or Budget Manager to create;
  grant Budget Viewer to the project team. The account-level profile must not
  be stored in CI for this project.
- **Compliance:** recipients outside the organization receive spend figures and
  project names; use internal lists. Note the Preview/Beta items above.
- **DASF posture:** supplies cost attribution and spend alerting by default;
  blocking, per-user caps, and compute policies need customer configuration;
  exact spend caps are out of scope.

End every review with: **What are we missing?**
