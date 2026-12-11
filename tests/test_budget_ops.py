"""Contract tests for the budget-ops skill and its apply_budgets.py script."""

import copy
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parent.parent
SKILL_DIR = ROOT / "plugin" / "skills" / "budget-ops"
SKILL = SKILL_DIR / "SKILL.md"
SCRIPT = SKILL_DIR / "references" / "apply_budgets.py"


def _module():
    spec = importlib.util.spec_from_file_location("apply_budgets", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = previous
    return mod


def _yaml_blocks():
    return [yaml.safe_load(b) for b in re.findall(r"```yaml\n(.*?)```", SKILL.read_text(), flags=re.DOTALL)]


def _example_spec():
    [spec] = [b for b in _yaml_blocks() if isinstance(b, dict) and b.get("version") == 1]
    return spec


def _by_name(bodies):
    return {b["budget"]["display_name"]: b["budget"] for b in bodies}


def test_frontmatter_and_installers():
    meta = yaml.safe_load(SKILL.read_text().split("---", 2)[1])
    assert meta["name"] == "budget-ops"
    for trigger in ("budget", "spend limit", "block usage"):
        assert trigger in meta["description"]
    assert '"budget-ops"' in (ROOT / "plugin/skills/install_skills.sh").read_text()
    genie = (ROOT / "plugin/skills/install_genie_code_skills.py").read_text()
    assert '"budget-ops"' in genie and "references/apply_budgets.py" in genie
    assert "references/apply_budgets.py" in SKILL.read_text()


def test_example_spec_builds_expected_budgets():
    budgets = _by_name(_module().build_budgets("proj", _example_spec()))
    assert set(budgets) == {"proj-prod-all", "proj-prod-gateway", "proj-staging-all"}

    prod_all = budgets["proj-prod-all"]
    assert prod_all["resource_type"] == "BUDGET_RESOURCE_TYPE_ALL_RESOURCES"
    tags = {t["key"]: t["value"]["values"] for t in prod_all["filter"]["tags"]}
    assert tags == {"project": ["proj"], "environment": ["prod"], "cost_center": ["1234"]}
    assert prod_all["filter"]["workspace_id"] == {"operator": "IN", "values": [1234567890123456]}
    actions = {a["action_type"] for alert in prod_all["alert_configurations"] for a in alert["action_configurations"]}
    assert actions == {"EMAIL_NOTIFICATION"}  # account budgets can't block

    gateway = budgets["proj-prod-gateway"]
    assert gateway["resource_type"] == "BUDGET_RESOURCE_TYPE_UNITY_AI_GATEWAY"
    shared = [a for a in gateway["alert_configurations"] if a["scope_type"].endswith("SHARED")]
    blocking = [a for a in shared if {"action_type": "BLOCK_USAGE"} in a["action_configurations"]]
    assert [a["quantity_threshold"] for a in blocking] == ["400"]  # only the highest threshold blocks
    [per_user] = [a for a in gateway["alert_configurations"] if a["scope_type"].endswith("PER_USER")]
    assert per_user["time_period"] == "DAY"
    assert per_user["principal_overrides"] == [{"principal_id": 987654321, "override_threshold": "200"}]

    assert "workspace_id" not in budgets["proj-staging-all"]["filter"]


@pytest.mark.parametrize("mutate,needle", [
    (lambda s: s.update(version=2), "version"),
    (lambda s: s["targets"]["prod"]["all_resources"].update(monthly_usd=[5, 5]), "unique"),
    (lambda s: s["targets"]["prod"]["all_resources"].update(monthly_usd=[1, 2, 3, 4, 5]), "at most"),
    (lambda s: s["targets"]["prod"]["unity_gateway"]["per_user"]["overrides"][0].update(principal_id="admins"), "numeric"),
    (lambda s: s["targets"]["prod"]["unity_gateway"]["per_user"].update(monthly_usd=100), "exactly one"),
    (lambda s: s.update(recipients=[]), "recipients"),
    (lambda s: s.update(recipients=["not-an-email"]), "email"),
    (lambda s: s["targets"]["prod"]["all_resources"].update(monthly_usd=[0]), "between"),
    (lambda s: s.setdefault("filter_tags", {}).update(environment="prod"), "filter_tags"),
    (lambda s: s.setdefault("filter_tags", {}).update(project="other"), "filter_tags"),
], ids=["version", "duplicate", "too_many", "principal", "two_periods", "no_recipients", "bad_email", "zero",
        "filter_env", "filter_project"])
def test_spec_errors(mutate, needle):
    mod = _module()
    spec = copy.deepcopy(_example_spec())
    mutate(spec)
    with pytest.raises(mod.SpecError, match=needle):
        mod.build_budgets("proj", spec)


def test_custom_project_tag_key_filters_budgets():
    budgets = _by_name(_module().build_budgets("proj", _example_spec(), project_key="sk-project"))
    tags = {t["key"] for t in budgets["proj-prod-all"]["filter"]["tags"]}
    assert tags == {"sk-project", "environment", "cost_center"}


@pytest.mark.parametrize("value,expected", [(1500000, "1500000"), (1_000_000_000, "1000000000"),
                                            (12.50, "12.5"), ("1234.567", "1234.567"), (20, "20")])
def test_thresholds_are_plain_exact_decimals(value, expected):
    assert _module()._threshold(value, "t") == expected


def test_replace_creates_before_deleting(tmp_path, monkeypatch):
    """A failed create during --replace must leave the existing budget in place."""
    mod = _module()
    (tmp_path / "governance").mkdir()
    (tmp_path / ".agentops-stacks").mkdir()
    spec = _example_spec()
    (tmp_path / "governance" / "budgets.yml").write_text(yaml.safe_dump(spec))
    (tmp_path / ".agentops-stacks" / "manifest.yml").write_text("project_name: proj\ncost:\n  budgets: none\n")
    monkeypatch.setattr(mod, "SPEC_FILE", tmp_path / "governance" / "budgets.yml")
    monkeypatch.setattr(mod, "MANIFEST_FILE", tmp_path / ".agentops-stacks" / "manifest.yml")
    stale = copy.deepcopy(_by_name(mod.build_budgets("proj", spec))["proj-prod-all"])
    stale["alert_configurations"][0]["quantity_threshold"] = "1"
    stale["budget_configuration_id"] = "old-1"
    calls = []

    def fake_cli(profile, *args):
        calls.append(args[0])
        if args[0] == "list":
            return [stale]
        if args[0] == "create":
            raise RuntimeError("bad request")
        return {}

    monkeypatch.setattr(mod, "_cli", fake_cli)
    monkeypatch.setattr(sys, "argv", ["apply_budgets.py", "-p", "acct", "--target", "prod", "--replace"])
    assert mod.main() == 1
    assert "delete" not in calls
    assert "budgets: none" in (tmp_path / ".agentops-stacks" / "manifest.yml").read_text()


def test_unknown_target_rejected():
    mod = _module()
    with pytest.raises(mod.SpecError, match="qa"):
        mod.build_budgets("proj", _example_spec(), only_target="qa")


def test_server_copy_of_budget_is_not_a_difference():
    """IDs and reformatted amounts from the API mustn't trigger a replace."""
    mod = _module()
    wanted = _by_name(mod.build_budgets("proj", _example_spec()))["proj-prod-gateway"]
    server = copy.deepcopy(wanted)
    server.update(budget_configuration_id="b-1", account_id="acc", create_time=1)
    for i, alert in enumerate(server["alert_configurations"]):
        alert["alert_configuration_id"] = f"a-{i}"
        alert["quantity_threshold"] = f"{float(alert['quantity_threshold']):.2f}"
    server["alert_configurations"].reverse()
    assert not mod.differs(server, wanted)
    server["alert_configurations"][0]["quantity_threshold"] = "999"
    assert mod.differs(server, wanted)


def test_workspace_filter_survives_normalization():
    mod = _module()
    wanted = _by_name(mod.build_budgets("proj", _example_spec()))["proj-prod-all"]
    other = copy.deepcopy(wanted)
    other["filter"]["workspace_id"]["values"] = [1]
    assert mod.differs(other, wanted)


def test_compute_policy_example_matches_bundle_schema():
    [block] = [b for b in _yaml_blocks() if isinstance(b, dict) and "resources" in b]
    policy = block["resources"]["cluster_policies"]["cost_tagged"]
    json.loads(policy["definition"].replace("<project>", "p"))
    out = subprocess.run(["databricks", "bundle", "schema"], capture_output=True, text=True, check=True)
    bundle = json.loads(out.stdout)["$defs"]["github.com"]["databricks"]["cli"]["bundle"]
    defn = bundle["config"]["resources.ClusterPolicy"]
    assert set(policy) <= set(defn.get("oneOf", [defn])[0]["properties"])
    resources = bundle["config.Resources"]
    assert "cluster_policies" in resources.get("oneOf", [resources])[0]["properties"]
