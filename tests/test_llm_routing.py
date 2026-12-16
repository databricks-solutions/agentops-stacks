"""Tests for input_llm_routing (direct vs Unity Gateway) and Gateway service tags."""

import importlib.util
import json
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

import pytest
import yaml

from utils import RESOURCE_TEMPLATE_ROOT_DIRECTORY, file_exists, generate, read_file, read_workflow

ROOT = Path(RESOURCE_TEMPLATE_ROOT_DIRECTORY)
SCRIPTS = ROOT / "template/{{.input_root_dir}}/scripts"
ADD_AGENT = ROOT / "plugin/skills/agentops-stacks/scripts/add_agent.py"
SERVICE_ID = "my-agentops-project-llm"


def gen(tmp_path, **overrides):
    return generate(tmp_path, context=overrides)


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    # Don't write __pycache__ into the template tree (it would be rendered into projects).
    previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = previous
    return mod


@lru_cache(maxsize=1)
def _schema_defs():
    out = subprocess.run(["databricks", "bundle", "schema"], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)["$defs"]["github.com"]["databricks"]


def _props(defn):
    return set(defn.get("oneOf", [defn])[0]["properties"])


def _enum(defn):
    return set(defn.get("oneOf", [defn])[0]["enum"])


# ---------------------------------------------------------------------------
# direct (default)
# ---------------------------------------------------------------------------


def _app_env(project):
    """The default App's env: resources.apps.default.config.env in databricks.yml."""
    app = yaml.safe_load(read_file(project, "databricks.yml"))["resources"]["apps"]["default"]
    return {e["name"]: e.get("value", e.get("value_from")) for e in app["config"]["env"]}


def test_direct_is_default_and_unchanged(tmp_path):
    p = gen(tmp_path)
    assert not file_exists(p, "resources/unity_gateway.yml")
    assert "unity_gateway" not in read_file(p, "databricks.yml")
    graph = read_file(p, "src/agents/default/graph.py")
    assert "ChatDatabricks(endpoint=LLM_ENDPOINT)" in graph
    assert "ai-gateway" not in graph
    assert "LLM_ENDPOINT" in _app_env(p)
    assert "langchain-openai" not in read_file(p, "src/agents/default/pyproject.toml")
    assert "llm_routing: direct" in read_file(p, ".agentops-stacks/manifest.yml")


# ---------------------------------------------------------------------------
# gateway
# ---------------------------------------------------------------------------


def test_gateway_scaffolds_model_service_and_points_agent_at_it(tmp_path):
    p = gen(tmp_path, input_llm_routing="gateway")
    assert "  - ./resources/unity_gateway.yml" in read_file(p, "databricks.yml")
    service = yaml.safe_load(read_file(p, "resources/unity_gateway.yml"))["resources"]["model_services"]["llm"]
    assert service["model_service_id"] == SERVICE_ID
    destination = service["config"]["routing"]["destinations"][0]
    assert destination["pay_per_token_config"]["model"] == "models/system.ai.${var.llm_model}"
    gateway = yaml.safe_load(read_file(p, "resources/unity_gateway.yml"))
    # Verified against a workspace: Databricks' system.ai.claude-sonnet-4-5 service
    # routes to models/system.ai.databricks-claude-sonnet-4-5.
    assert gateway["variables"]["llm_model"]["default"] == "databricks-claude-sonnet-4-5"
    assert service["parent"] == "schemas/${var.catalog}.${resources.schemas.project_schema.name}"
    keys = {r["key"] for r in service["config"]["rate_limits"]}
    assert keys == {"RATE_LIMIT_KEY_SERVICE", "RATE_LIMIT_KEY_USER_DEFAULT"}
    assert service["grants"] == [{
        "principal": "${resources.apps.default.service_principal_client_id}",
        "privileges": ["EXECUTE"],
    }]

    graph = read_file(p, "src/agents/default/graph.py")
    assert "ChatDatabricks" not in graph
    assert "/ai-gateway/mlflow/v1" in graph
    assert "Databricks-Ai-Gateway-Request-Tags" in graph
    assert f'"LLM_MODEL_SERVICE", "{SERVICE_ID}"' in graph
    compile(graph, "graph.py", "exec")
    assert _app_env(p)["LLM_MODEL_SERVICE"] == SERVICE_ID
    assert "langchain-openai" in read_file(p, "src/agents/default/pyproject.toml")
    assert "llm_routing: gateway" in read_file(p, ".agentops-stacks/manifest.yml")


def test_gateway_resource_matches_bundle_schema(tmp_path):
    """Every field and enum in the rendered service exists in the installed CLI's schema."""
    p = gen(tmp_path, input_llm_routing="gateway")
    service = yaml.safe_load(read_file(p, "resources/unity_gateway.yml"))["resources"]["model_services"]["llm"]
    defs = _schema_defs()
    catalog = defs["databricks-sdk-go"]["service"]
    assert set(service) <= _props(defs["cli"]["bundle"]["config"]["resources.ModelService"])
    assert set(service["config"]) <= _props(catalog["catalog.ModelServiceConfig"])
    for limit in service["config"]["rate_limits"]:
        assert set(limit) <= _props(catalog["catalog.RateLimit"])
        assert limit["key"] in _enum(catalog["catalog.RateLimitRateLimitKey"])
        assert limit["renewal_period"] in _enum(catalog["catalog.RateLimitRateLimitRenewalPeriod"])


def test_invalid_llm_routing_rejected(tmp_path):
    with pytest.raises(RuntimeError):
        gen(tmp_path, input_llm_routing="proxy")


# ---------------------------------------------------------------------------
# apply_service_tags.py
# ---------------------------------------------------------------------------


def _bundle(**resources):
    return {
        "presets": {"tags": {"project": "p", "environment": "staging", "dev": "someone"}},
        "resources": resources,
    }


def test_apply_service_tags_finds_services_and_tags():
    mod = _load(SCRIPTS / "apply_service_tags.py", "apply_service_tags")
    config = _bundle(
        model_services={"llm": {"parent": "schemas/cat.sch", "model_service_id": "p-llm"}},
        model_provider_services={"oai": {"parent": "schemas/cat.sch", "model_provider_service_id": "p-oai"}},
        mcp_services={"tools": {"parent": "schemas/cat.sch", "mcp_service_id": "p-tools"}},
    )
    assert list(mod.services(config)) == [
        ("model-services", "cat.sch.p-llm"),
        ("model-provider-services", "cat.sch.p-oai"),
        ("mcp-services", "cat.sch.p-tools"),
    ]
    assert mod.desired_tags(config) == {"project": "p", "environment": "staging"}


def test_apply_service_tags_resolves_resource_references():
    """bundle validate leaves ${resources...} unresolved; the deployed name must be resolved."""
    mod = _load(SCRIPTS / "apply_service_tags.py", "apply_service_tags")
    config = _bundle(
        schemas={"project_schema": {"name": "dev_me_proj"}},
        model_services={"llm": {
            "parent": "schemas/cat.${resources.schemas.project_schema.name}",
            "model_service_id": "p-llm",
        }},
    )
    assert list(mod.services(config)) == [("model-services", "cat.dev_me_proj.p-llm")]
    config["resources"]["schemas"]["project_schema"]["name"] = "${var.schema}"
    with pytest.raises(ValueError, match="resolve"):
        list(mod.services(config))


def test_apply_service_tags_reuses_bundle_json(tmp_path, monkeypatch, capsys):
    mod = _load(SCRIPTS / "apply_service_tags.py", "apply_service_tags")
    config = _bundle(model_services={"llm": {"parent": "schemas/cat.sch", "model_service_id": "p-llm"}})
    path = tmp_path / "bundle-staging.json"
    path.write_text(json.dumps(config))
    calls = []
    monkeypatch.setattr(mod, "_cli", lambda *a: calls.append(a) or "[]")
    monkeypatch.setattr(sys, "argv", ["apply_service_tags.py", "-t", "staging", "--bundle-json", str(path), "--dry-run"])
    assert mod.main() == 0
    assert all(c[0] != "bundle" for c in calls)  # no second `bundle validate`
    assert "add project=p" in capsys.readouterr().out


def test_apply_service_tags_plan_is_idempotent():
    mod = _load(SCRIPTS / "apply_service_tags.py", "apply_service_tags")
    desired = {"project": "p", "environment": "prod"}
    assert mod.plan({}, desired) == (desired, {})
    assert mod.plan({"project": "p", "environment": "staging", "owner": "x"}, desired) == ({}, {"environment": "prod"})
    assert mod.plan(desired, desired) == ({}, {})


def test_apply_service_tags_rendered_and_wired_after_deploy(tmp_path):
    p = gen(tmp_path, input_llm_routing="gateway")
    assert file_exists(p, "scripts/apply_service_tags.py")
    for name, content in read_workflow(p).items():
        if "cd-staging" in name or "cd-prod" in name:
            target = "staging" if "staging" in name else "prod"
            deploy = content.index(f"databricks bundle deploy -t {target}")
            tags = content.index(f"python3 scripts/apply_service_tags.py -t {target}")
            assert deploy < tags, name


@pytest.mark.parametrize("platform,ci_glob", [
    ("gitlab", ".gitlab/pipelines/*.yml"),
    ("azure_devops", ".azure/devops-pipelines/*.yml"),
])
def test_apply_service_tags_wired_in_other_ci_platforms(tmp_path, platform, ci_glob):
    p = gen(tmp_path, input_cicd_platform=platform)
    content = "\n".join(f.read_text() for f in p.glob(ci_glob))
    for target in ("staging", "prod"):
        assert f"python3 scripts/apply_service_tags.py -t {target}" in content, target


# ---------------------------------------------------------------------------
# add_agent.py grants the new app EXECUTE on the model service
# ---------------------------------------------------------------------------


def _add_agent(tmp_path, project, name="second_agent"):
    copy = tmp_path / "proj"
    shutil.copytree(project, copy)
    result = subprocess.run(
        [sys.executable, str(ADD_AGENT), "--name", name, "--project-dir", str(copy)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return copy


def test_add_agent_grants_gateway_execute(tmp_path):
    p = _add_agent(tmp_path, gen(tmp_path, input_llm_routing="gateway"))
    service = yaml.safe_load(read_file(p, "resources/unity_gateway.yml"))["resources"]["model_services"]["llm"]
    principals = [g["principal"] for g in service["grants"]]
    assert principals == [
        "${resources.apps.default.service_principal_client_id}",
        "${resources.apps.second_agent.service_principal_client_id}",
    ]


def test_add_agent_grants_execute_despite_trailing_comments(tmp_path):
    project = gen(tmp_path, input_llm_routing="gateway")
    path = Path(project) / "resources" / "unity_gateway.yml"
    path.write_text(path.read_text().rstrip("\n") + "  # app SP\n        # add more grants below\n")
    p = _add_agent(tmp_path, project)
    service = yaml.safe_load(read_file(p, "resources/unity_gateway.yml"))["resources"]["model_services"]["llm"]
    assert len(service["grants"]) == 2


def test_add_agent_relies_on_presets_for_cost_tags(tmp_path):
    p = _add_agent(tmp_path, gen(tmp_path, input_project_tag_key="sk-project"))
    config = yaml.safe_load(read_file(p, "databricks.yml"))
    tags = config["resources"]["experiments"]["second_agent_experiment"]["tags"]
    assert tags == [{"key": "agent", "value": "second_agent"}]


def test_add_agent_direct_project_has_no_gateway_file(tmp_path):
    p = _add_agent(tmp_path, gen(tmp_path))
    assert not file_exists(p, "resources/unity_gateway.yml")
