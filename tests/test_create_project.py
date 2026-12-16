"""Tests for project creation via `databricks bundle init`.

Verifies correct file generation, template substitution, and conditional file
inclusion across input combinations. Mirrors the databricks/mlops-stacks
tests/test_create_project.py pattern, adapted to the agentops-stacks schema.

Grounded against the real output of Databricks CLI v1.1.0.
"""

import io
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import textwrap
import types
import urllib.request
from pathlib import Path

import pytest

from utils import (
    generate,
    paths,
    read_file,
    file_exists,
    has_template_file,
    assert_no_disallowed_strings_in_files,
    assert_no_go_templates,
    read_workflow,
    RESOURCE_TEMPLATE_ROOT_DIRECTORY,
    DEFAULT_PROJECT_NAME,
    DEFAULT_PROJECT_DIRECTORY,
)


def gen(tmp_path, **overrides):
    """Generate a project in a per-test tmp dir with the given overrides."""
    return generate(tmp_path, context=overrides)


# ---------------------------------------------------------------------------
# No residual Go template strings after substitution
# ---------------------------------------------------------------------------

GO_TEMPLATE_COMBOS = [
    ("defaults", {}),
    ("uc_functions=yes", {"input_use_uc_functions": "yes"}),
    ("uc_existing=yes", {"input_use_uc_functions": "yes", "input_uc_functions_exist": "yes"}),
    ("vs=yes", {"input_use_vector_search": "yes"}),
    ("vs+chunked", {"input_use_vector_search": "yes", "input_has_chunked_table": "yes"}),
    ("lakebase=yes", {"input_use_lakebase": "yes"}),
    ("lakebase+short", {"input_use_lakebase": "yes", "input_memory_type": "short_term"}),
    ("lakebase+long", {"input_use_lakebase": "yes", "input_memory_type": "long_term"}),
    ("lakebase+both", {"input_use_lakebase": "yes", "input_memory_type": "both"}),
    ("eval=existing", {"input_eval_dataset_source": "existing"}),
    ("eval=manual", {"input_eval_dataset_source": "manual"}),
    ("eval=production_traces", {"input_eval_dataset_source": "production_traces"}),
    ("cloud=azure", {"input_cloud": "azure"}),
    ("cloud=gcp", {"input_cloud": "gcp"}),
    ("cicd=azure_devops", {"input_cicd_platform": "azure_devops"}),
    ("cicd=gitlab", {"input_cicd_platform": "gitlab"}),
    ("tags=no", {"input_enable_cost_tags": "no"}),
    ("tags+policy", {"input_usage_policy_id": "1a2b3c4d-1234-5678-9abc-0123456789ab"}),
    ("tags+all_components", {
        "input_use_vector_search": "yes",
        "input_use_lakebase": "yes",
        "input_use_uc_functions": "yes",
        "input_usage_policy_id": "1a2b3c4d-1234-5678-9abc-0123456789ab",
    }),
    ("cost_governance_all_on", {
        "input_use_vector_search": "yes",
        "input_use_lakebase": "yes",
        "input_use_uc_functions": "yes",
        "input_extra_cost_tags": "cost_center=1234,owner=ml-platform",
        "input_llm_routing": "gateway",
        "input_enable_spend_alerts": "yes",
    }),
    ("gateway+tags=no", {"input_llm_routing": "gateway", "input_enable_cost_tags": "no"}),
    ("spend_alerts+tags=no", {"input_enable_spend_alerts": "yes", "input_enable_cost_tags": "no"}),
]


@pytest.mark.parametrize("label,params", GO_TEMPLATE_COMBOS, ids=[c[0] for c in GO_TEMPLATE_COMBOS])
def test_no_go_templates_after_substitution(tmp_path, label, params):
    assert_no_go_templates(gen(tmp_path, **params))


# ---------------------------------------------------------------------------
# No hardcoded workspace URLs in template sources
# ---------------------------------------------------------------------------


def test_no_hardcoded_workspace_urls():
    import os
    import pathlib

    template_dir = pathlib.Path(RESOURCE_TEMPLATE_ROOT_DIRECTORY) / "template"
    test_paths = [os.path.join(template_dir, p) for p in paths(template_dir)]
    assert_no_disallowed_strings_in_files(
        file_paths=test_paths,
        disallowed_strings=[
            "azuredatabricks.net",
            "cloud.databricks.com",
            "gcp.databricks.com",
        ],
        exclude_path_matches=[".yml", ".yaml", "docs/", "README"],
    )


# ---------------------------------------------------------------------------
# Default project generation
# ---------------------------------------------------------------------------


def test_default_project_core_files(tmp_path):
    p = gen(tmp_path)
    assert p.exists() and p.name == DEFAULT_PROJECT_DIRECTORY
    assert file_exists(p, "databricks.yml")
    assert file_exists(p, "AGENTS.md")
    assert file_exists(p, "docs/README.md")
    assert file_exists(p, "docs/setup.md")
    assert DEFAULT_PROJECT_NAME in read_file(p, "README.md")


def test_default_base_resources(tmp_path):
    p = gen(tmp_path)
    # These resources are always emitted regardless of component choices.
    for f in ["experiment.yml", "schemas.yml", "volumes.yml"]:
        assert file_exists(p, f"resources/{f}"), f"Missing resources/{f}"


@pytest.mark.parametrize("uc", ["yes", "no"])
def test_uc_registration_job_only_with_uc_functions(tmp_path, uc):
    # The job runs src/components/tools/registry.py, which only exists with UC functions on.
    p = gen(tmp_path, input_use_uc_functions=uc)
    assert file_exists(p, "resources/uc_function_registration.yml") == (uc == "yes")
    assert file_exists(p, "src/components/tools/registry.py") == (uc == "yes")


def test_shared_eval_scorers_present(tmp_path):
    # scorers.py is a shared component, not agent-scoped.
    assert file_exists(gen(tmp_path), "src/components/eval/scorers.py")


# ---------------------------------------------------------------------------
# Agent scaffold
# ---------------------------------------------------------------------------


def test_default_agent_runtime_files(tmp_path):
    p = gen(tmp_path)
    agent = "src/agents/default"
    for f in [
        "agent.py",
        "graph.py",
        "tools.py",
        "pyproject.toml",
        ".env.example",
        "app/start_server.py",
        "app/utils.py",
    ]:
        assert file_exists(p, f"{agent}/{f}"), f"Missing {agent}/{f}"
    # The App's env lives in databricks.yml (resolved per target), not a source app.yaml.
    assert not file_exists(p, f"{agent}/app.yaml")


def test_custom_agent_name(tmp_path):
    p = gen(tmp_path, input_initial_agent_name="rag_bot")
    for f in ["agent.py", "graph.py", "tools.py"]:
        assert file_exists(p, f"src/agents/rag_bot/{f}"), f"Missing rag_bot/{f}"


def test_agent_eval_files_always_present(tmp_path):
    p = gen(tmp_path)
    for f in ["gates.yml", "evaluate_agent.py", "utils.py"]:
        assert file_exists(p, f"src/agents/default/eval/{f}"), f"Missing eval/{f}"


def test_agent_name_in_databricks_yml(tmp_path):
    content = read_file(gen(tmp_path, input_initial_agent_name="my_rag"), "databricks.yml")
    assert "my_rag" in content  # source_code_path
    assert "my-rag" in content  # hyphenated app name


def test_start_server_imports_are_local(tmp_path):
    content = read_file(gen(tmp_path), "src/agents/default/app/start_server.py")
    assert "sys.path" in content
    assert "from src." not in content


def test_graph_imports_are_local(tmp_path):
    content = read_file(gen(tmp_path), "src/agents/default/graph.py")
    assert "from src." not in content


# ---------------------------------------------------------------------------
# databricks.yml content
# ---------------------------------------------------------------------------


def test_databricks_yml_content(tmp_path):
    content = read_file(gen(tmp_path), "databricks.yml")
    assert f"name: {DEFAULT_PROJECT_NAME}" in content
    assert "source_code_path: ./src/agents/default" in content
    assert "app/start_server.py" in content
    # No sync.include: it overrides .gitignore and uploaded .venv/.env/mlflow.db (#61).
    assert "sync:" not in content
    for r in ["experiment.yml", "schemas.yml", "volumes.yml"]:
        assert f"./resources/{r}" in content


# ---------------------------------------------------------------------------
# CICD platform selection — the right directory, and only that one
# ---------------------------------------------------------------------------

CICD_MATRIX = {
    "github_actions": (".github", [".azure", ".gitlab"]),
    "github_actions_for_github_enterprise_servers": (".github", [".azure", ".gitlab"]),
    "azure_devops": (".azure", [".github", ".gitlab"]),
    "gitlab": (".gitlab", [".github", ".azure"]),
}


@pytest.mark.parametrize("platform,expected,excluded", [
    (k, v[0], v[1]) for k, v in CICD_MATRIX.items()
], ids=list(CICD_MATRIX.keys()))
def test_cicd_platform_selection(tmp_path, platform, expected, excluded):
    p = gen(tmp_path, input_cicd_platform=platform)
    assert file_exists(p, expected), f"{expected} should exist for {platform}"
    for d in excluded:
        assert not file_exists(p, d), f"{d} should not exist for {platform}"


def test_github_workflow_files_contain_project_name(tmp_path):
    p = gen(tmp_path, input_cicd_platform="github_actions")
    github_files = [f for f in paths(p) if ".github" in f]
    assert any(DEFAULT_PROJECT_NAME in f for f in github_files)


# ---------------------------------------------------------------------------
# CI Databricks CLI pin. CI must read bundle state written by any CLI that can
# scaffold this template, so its pin is never older than the schema minimum.
# ---------------------------------------------------------------------------

SETUP_CLI_SHA = re.compile(r"databricks/setup-cli[@/]([0-9a-f]{40})")
SETUP_CLI_TAG = re.compile(r"databricks/setup-cli@[0-9a-f]{40} # (v\d+\.\d+\.\d+)")


def _version(tag):
    return tuple(int(part) for part in tag.lstrip("v").split("."))


def _ci_text(project):
    ci_dirs = (".github/", ".gitlab/", ".azure/")
    return "\n".join(read_file(project, f) for f in sorted(paths(project)) if f.startswith(ci_dirs))


def test_ci_cli_pin_meets_template_minimum(tmp_path):
    minimum = json.loads(
        (Path(RESOURCE_TEMPLATE_ROOT_DIRECTORY) / "databricks_template_schema.json").read_text()
    )["min_databricks_cli_version"]
    tags = SETUP_CLI_TAG.findall(_ci_text(gen(tmp_path, input_cicd_platform="github_actions")))
    assert tags, "setup-cli steps must pin a commit SHA with a vX.Y.Z version comment"
    for tag in tags:
        assert _version(tag) >= _version(minimum), f"CI pins setup-cli {tag} < template minimum {minimum}"


@pytest.mark.parametrize("platform", list(CICD_MATRIX))
def test_ci_cli_pin_is_one_sha_across_platforms(tmp_path, platform):
    (tmp_path / "github").mkdir()
    (tmp_path / "other").mkdir()
    github = set(SETUP_CLI_SHA.findall(_ci_text(gen(tmp_path / "github", input_cicd_platform="github_actions"))))
    pinned = set(SETUP_CLI_SHA.findall(_ci_text(gen(tmp_path / "other", input_cicd_platform=platform))))
    assert pinned, f"no pinned setup-cli found for {platform}"
    assert pinned == github, f"{platform} pins {pinned}, GitHub pins {github}"


# ---------------------------------------------------------------------------
# UC Functions conditional output
# ---------------------------------------------------------------------------


def test_uc_functions_enabled_emits_components(tmp_path):
    p = gen(tmp_path, input_use_uc_functions="yes")
    assert file_exists(p, "src/components/tools/registry.py")
    assert file_exists(p, "src/components/tools/definitions/example_function.sql")


def test_uc_functions_enabled_adds_toolkit(tmp_path):
    content = read_file(gen(tmp_path, input_use_uc_functions="yes"), "src/agents/default/tools.py")
    assert "UCFunctionToolkit" in content


def test_uc_functions_disabled_omits_components(tmp_path):
    p = gen(tmp_path)
    assert not file_exists(p, "src/components/tools")
    assert "UCFunctionToolkit" not in read_file(p, "src/agents/default/tools.py")


def test_uc_functions_existing_skips_definitions(tmp_path):
    p = gen(tmp_path, input_use_uc_functions="yes", input_uc_functions_exist="yes")
    assert file_exists(p, "src/components/tools/registry.py")
    assert not file_exists(p, "src/components/tools/definitions")


# ---------------------------------------------------------------------------
# Vector Search conditional output
# ---------------------------------------------------------------------------


def test_vector_search_enabled_emits_resources(tmp_path):
    p = gen(tmp_path, input_use_vector_search="yes")
    assert file_exists(p, "resources/vector_search.yml")
    assert file_exists(p, "resources/data_pipeline.yml")
    assert file_exists(p, "src/components/retriever/data_pipeline.py")


@pytest.mark.parametrize("cost_tags", ["yes", "no"])
def test_data_pipeline_is_serverless(tmp_path, cost_tags):
    """Serverless-only workspaces reject classic pipelines; dev mode comes from the target."""
    p = gen(tmp_path, input_use_vector_search="yes", input_enable_cost_tags=cost_tags)
    pipeline = read_file(p, "resources/data_pipeline.yml")
    assert "serverless: true" in pipeline
    assert "development:" not in pipeline


@pytest.mark.parametrize("cost_tags", ["yes", "no"])
def test_uc_registration_job_defaults_to_serverless(tmp_path, cost_tags):
    """No live cluster setting: the task runs on serverless (tagged via the usage policy)."""
    p = gen(tmp_path, input_use_uc_functions="yes", input_enable_cost_tags=cost_tags)
    job = read_file(p, "resources/uc_function_registration.yml")
    live = [l.strip() for l in job.splitlines() if not l.strip().startswith("#")]
    assert not any(l.startswith(("existing_cluster_id:", "job_clusters:", "job_cluster_key:")) for l in live)
    assert "# job_clusters:" in job


def test_uc_registration_job_classic_example_tags_cluster(tmp_path):
    """Classic compute bills under cluster tags; the job's presets tags are forwarded to job clusters."""
    p = gen(tmp_path, input_use_uc_functions="yes")
    job = read_file(p, "resources/uc_function_registration.yml")
    assert "#   - job_cluster_key: main" in job
    assert "forwarded to job clusters" in job
    assert "#       custom_tags:" not in job


def test_vector_search_disabled_omits_resources(tmp_path):
    p = gen(tmp_path)
    assert not file_exists(p, "resources/vector_search.yml")
    assert not file_exists(p, "src/components/retriever")


# ---------------------------------------------------------------------------
# Lakebase conditional output
# ---------------------------------------------------------------------------


def test_lakebase_enabled_emits_resource(tmp_path):
    assert file_exists(gen(tmp_path, input_use_lakebase="yes"), "resources/lakebase.yml")


def test_lakebase_disabled_omits_resource(tmp_path):
    assert not file_exists(gen(tmp_path), "resources/lakebase.yml")


def test_lakebase_resource_is_autoscaling(tmp_path):
    """The Lakebase resource uses Autoscaling (postgres_projects), not Provisioned."""
    content = read_file(gen(tmp_path, input_use_lakebase="yes"), "resources/lakebase.yml")
    assert "postgres_projects" in content
    assert "autoscaling_limit_max_cu" in content
    # No leftover Provisioned resource types / fields.
    assert "database_instances" not in content
    assert "database_catalogs" not in content
    assert "capacity: CU_" not in content


def test_lakebase_app_resource_uses_postgres_key(tmp_path):
    """The app binds the memory via the `postgres` resource key, not the Provisioned `database` key."""
    content = read_file(gen(tmp_path, input_use_lakebase="yes"), "databricks.yml")
    assert "postgres:" in content
    assert "branches/production" in content
    assert "instance_name:" not in content
    # The database *resource id* is hyphenated (databricks-postgres); using the
    # underscore Postgres db name here fails deploy with a 404. Guard against it.
    assert "databases/databricks-postgres" in content
    assert "databases/databricks_postgres" not in content


def test_lakebase_checkpointer_uses_databricks_langchain(tmp_path):
    """graph.py connects via databricks-langchain AsyncCheckpointSaver, not w.database."""
    content = read_file(
        gen(tmp_path, input_use_lakebase="yes"), "src/agents/default/graph.py"
    )
    assert "AsyncCheckpointSaver" in content
    assert "databricks_langchain" in content
    assert "LAKEBASE_ENDPOINT" in content
    # No leftover Provisioned SDK calls / env vars.
    assert "w.database.generate_database_credential" not in content
    assert "instance_names" not in content
    assert "LAKEBASE_INSTANCE" not in content


def test_lakebase_pyproject_adds_databricks_langchain_memory(tmp_path):
    content = read_file(
        gen(tmp_path, input_use_lakebase="yes"), "src/agents/default/pyproject.toml"
    )
    assert "databricks-langchain[memory]" in content


# ---------------------------------------------------------------------------
# Lakebase memory type — short-term (checkpointer) vs long-term (store + tools)
# ---------------------------------------------------------------------------


def test_lakebase_short_term_has_checkpointer_only(tmp_path):
    p = gen(tmp_path, input_use_lakebase="yes", input_memory_type="short_term")
    graph = read_file(p, "src/agents/default/graph.py")
    tools = read_file(p, "src/agents/default/tools.py")
    # Short-term checkpointer present, long-term store absent.
    assert "get_async_checkpointer" in graph
    assert "AsyncDatabricksStore" not in graph
    assert "get_async_store" not in graph
    assert "save_user_memory" not in tools
    assert "memory_tools" not in tools


def test_lakebase_long_term_has_store_and_tools(tmp_path):
    p = gen(tmp_path, input_use_lakebase="yes", input_memory_type="long_term")
    graph = read_file(p, "src/agents/default/graph.py")
    tools = read_file(p, "src/agents/default/tools.py")
    agent = read_file(p, "src/agents/default/agent.py")
    # Long-term store + tools present.
    assert "AsyncDatabricksStore" in graph
    assert "get_async_store" in graph
    assert "def memory_tools" in tools
    assert "save_user_memory" in tools
    assert "get_user_memory" in tools
    assert "delete_user_memory" in tools
    # user_id is wired into the request config.
    assert "get_user_id" in agent
    # long-term only → no short-term checkpointer.
    assert "get_async_checkpointer" not in graph


def test_lakebase_both_has_checkpointer_and_store(tmp_path):
    p = gen(tmp_path, input_use_lakebase="yes", input_memory_type="both")
    graph = read_file(p, "src/agents/default/graph.py")
    tools = read_file(p, "src/agents/default/tools.py")
    assert "get_async_checkpointer" in graph
    assert "AsyncCheckpointSaver" in graph
    assert "get_async_store" in graph
    assert "AsyncDatabricksStore" in graph
    assert "memory_tools" in tools


def test_lakebase_long_term_adds_embedding_env(tmp_path):
    p = gen(tmp_path, input_use_lakebase="yes", input_memory_type="long_term")
    app_env = read_file(p, "databricks.yml")
    assert "DATABRICKS_EMBEDDING_ENDPOINT" in app_env
    assert "databricks-gte-large-en" in app_env


def test_lakebase_short_term_omits_embedding_env(tmp_path):
    p = gen(tmp_path, input_use_lakebase="yes", input_memory_type="short_term")
    app_env = read_file(p, "databricks.yml")
    assert "DATABRICKS_EMBEDDING_ENDPOINT" not in app_env


def test_lakebase_disabled_omits_all_memory_wiring(tmp_path):
    """input_memory_type defaults exist, but no lakebase → no memory code at all."""
    p = gen(tmp_path)
    graph = read_file(p, "src/agents/default/graph.py")
    tools = read_file(p, "src/agents/default/tools.py")
    assert "AsyncCheckpointSaver" not in graph
    assert "AsyncDatabricksStore" not in graph
    assert "memory_tools" not in tools


# ---------------------------------------------------------------------------
# Eval dataset source conditional output
# ---------------------------------------------------------------------------


def test_eval_synthetic_uses_generate_evals_df(tmp_path):
    content = read_file(
        gen(tmp_path, input_eval_dataset_source="synthetic"),
        "src/agents/default/eval/create_dataset.py",
    )
    assert "generate_evals_df" in content
    # databricks-agents makes eval_per_x_tokens a required keyword; without it the
    # default (synthetic) dataset build raises TypeError before saving anything.
    assert "estimate_synthetic_num_evals(docs, eval_per_x_tokens=" in content


def test_eval_production_traces_uses_search_traces(tmp_path):
    content = read_file(
        gen(tmp_path, input_eval_dataset_source="production_traces"),
        "src/agents/default/eval/create_dataset.py",
    )
    assert "search_traces" in content


def test_eval_existing_skips_create_dataset(tmp_path):
    p = gen(tmp_path, input_eval_dataset_source="existing")
    assert not file_exists(p, "src/agents/default/eval/create_dataset.py")
    # But the rest of the eval scaffold remains.
    for f in ["gates.yml", "evaluate_agent.py", "utils.py"]:
        assert file_exists(p, f"src/agents/default/eval/{f}")


# ---------------------------------------------------------------------------
# gates.yml — scorers are conditional on enabled components
# ---------------------------------------------------------------------------


def test_gates_safety_and_fluency_always_present(tmp_path):
    content = read_file(gen(tmp_path), "src/agents/default/eval/gates.yml")
    assert "safety" in content
    assert "fluency" in content


def test_gates_vs_adds_relevance_groundedness(tmp_path):
    content = read_file(
        gen(tmp_path, input_use_vector_search="yes"), "src/agents/default/eval/gates.yml"
    )
    assert "relevance" in content
    assert "groundedness" in content


def test_gates_no_vs_omits_relevance_groundedness(tmp_path):
    content = read_file(gen(tmp_path), "src/agents/default/eval/gates.yml")
    assert "relevance" not in content
    assert "groundedness" not in content


def test_gates_uc_adds_tool_call_correctness(tmp_path):
    content = read_file(
        gen(tmp_path, input_use_uc_functions="yes"), "src/agents/default/eval/gates.yml"
    )
    assert "tool_call_correctness" in content


def test_gates_no_uc_omits_tool_call_correctness(tmp_path):
    content = read_file(gen(tmp_path), "src/agents/default/eval/gates.yml")
    assert "tool_call_correctness" not in content


@pytest.mark.parametrize("uc", ["yes", "no"])
def test_gate_floors_are_on_the_judge_scale(tmp_path, uc):
    # Built-in judges report a 0-1 pass rate; a floor above 1 can never pass.
    content = read_file(gen(tmp_path, input_use_uc_functions=uc), "src/agents/default/eval/gates.yml")
    floors = [float(v) for v in re.findall(r"floor:\s*([0-9.]+)", content)]
    assert floors and all(0 < f <= 1 for f in floors), floors


def test_eval_gate_never_scores_sample_data_silently(tmp_path):
    script = read_file(gen(tmp_path), "src/agents/default/eval/evaluate_agent.py")
    # mlflow.genai.evaluate passes inputs as kwargs, so the parameter is the inputs key.
    assert "def predict_fn(messages)" in script
    # The inline set is opt-in only, and tracking defaults to Databricks (hosted judges).
    assert "EVAL_ALLOW_INLINE_DATASET" in script
    assert 'os.environ.get("MLFLOW_TRACKING_URI", "databricks")' in script


def test_eval_gate_unit_tests_generated(tmp_path):
    assert file_exists(gen(tmp_path), "tests/test_eval_gates.py")


@pytest.mark.parametrize("workflow,target", [("ci", "staging"), ("cd-staging", "staging"), ("cd-prod", "prod")])
def test_github_eval_gate_reads_target_settings_from_bundle(tmp_path, workflow, target):
    content = read_file(gen(tmp_path), f".github/workflows/{DEFAULT_PROJECT_NAME}-bundle-{workflow}.yml")
    gate = content[content.index("  eval_gate:"):]
    assert f"databricks bundle summary -t {target} -o json" in gate
    for var in ("DATABRICKS_HOST", "CATALOG", "SCHEMA", "MLFLOW_TRACKING_URI", "MLFLOW_EXPERIMENT_ID"):
        assert var in gate, f"{var} not set for the {workflow} eval gate"
    assert "databricks/setup-cli@" in gate


def _bundle_summary(form):
    """A two-agent `bundle summary -o json`: the scaffold's agent plus one added with /add-agent.

    Each App links its own experiment through its resource named "experiment". Before
    deploy no experiment has an id. Once deployed, CLIs before v1.29 still print the link
    as a reference; v1.29+ print the resolved id.
    """
    ids = {} if form == "not_deployed" else {"experiment": "111", "support_experiment": "222"}
    link = (lambda key: ids[key]) if form == "deployed_cli_1_29_plus" else (lambda key: f"${{resources.experiments.{key}.id}}")
    agents = {"default": "experiment", "support": "support_experiment"}
    return {
        "workspace": {"host": "https://example.cloud.databricks.com"},
        "resources": {
            "schemas": {"project_schema": {"name": "proj", "catalog_name": "cat"}},
            "experiments": {key: {"id": ids[key]} if key in ids else {} for key in agents.values()},
            "apps": {
                agent: {"resources": [{"name": "experiment", "experiment": {"experiment_id": link(key)}}]}
                for agent, key in agents.items()
            },
        },
    }


def _eval_loops(ci_text):
    """Each per-agent eval loop in a CI file: from its bundle summary call to the loop's `done`."""
    lines = ci_text.splitlines()
    loops = []
    for i, line in enumerate(lines):
        if "databricks bundle summary -t" in line and not line.lstrip().startswith("for app in"):
            end = next(j for j in range(i, len(lines)) if lines[j].strip() == "done")
            block = "\n".join(lines[i:end + 1])
            if "for gates_file in" in block:
                loops.append(textwrap.dedent(block))
    return loops


def _run_eval_gate(run_dir, script, summary, shell):
    """Run an eval loop with stand-ins for `databricks` and `uv`.

    Returns {agent: MLFLOW_EXPERIMENT_ID it ran with, or None if unset}.
    """
    work, bin_dir, log = run_dir / "work", run_dir / "bin", run_dir / "uv.log"
    for agent in ("default", "support", "no_app"):  # no_app: a gates.yml with no App behind it
        (work / "src/agents" / agent / "eval").mkdir(parents=True)
        (work / "src/agents" / agent / "eval/gates.yml").write_text("block: []\n")
    bin_dir.mkdir()
    (run_dir / "summary.json").write_text(json.dumps(summary))
    (bin_dir / "databricks").write_text(f'#!/bin/sh\ncat "{run_dir / "summary.json"}"\n')
    (bin_dir / "uv").write_text(
        f'#!/bin/sh\n[ "$1" = run ] && echo "$(basename "$PWD") ${{MLFLOW_EXPERIMENT_ID-unset}}" >> "{log}"\nexit 0\n'
    )
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MLFLOW_", "DATABRICKS_"))}
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    subprocess.run([*shell, "-c", script], cwd=work, env=env, check=True)
    ran = dict(line.split(" ", 1) for line in log.read_text().splitlines())
    return {agent: None if value == "unset" else value for agent, value in ran.items()}


# GitHub Actions and Azure DevOps run these steps in bash; GitLab may use plain sh.
EVAL_SHELL = {"github_actions": ["bash", "-eo", "pipefail"], "gitlab": ["sh", "-e"], "azure_devops": ["bash"]}


@pytest.mark.parametrize("form", ["not_deployed", "deployed_cli_pre_1_29", "deployed_cli_1_29_plus"])
@pytest.mark.parametrize("platform", ["github_actions", "gitlab", "azure_devops"])
def test_eval_gate_scores_each_agent_in_its_own_experiment(tmp_path, platform, form):
    # The champion is the experiment's latest passing run, so agents sharing one
    # experiment would be gated against each other's scores.
    if platform != "gitlab" and shutil.which("jq") is None:
        pytest.skip("this platform's eval gate uses jq")
    p = gen(tmp_path, input_cicd_platform=platform)
    loops = [loop for f in CI_FILES[platform] for loop in _eval_loops(read_file(p, f))]
    assert len(loops) == 3  # PR check, staging CD, prod CD
    for i, loop in enumerate(loops):
        ran = _run_eval_gate(tmp_path / f"run{i}", loop, _bundle_summary(form), EVAL_SHELL[platform])
        if form == "not_deployed":
            assert ran == {"default": None, "support": None, "no_app": None}  # named fallback experiment
        else:
            assert ran == {"default": "111", "support": "222", "no_app": None}


# ---------------------------------------------------------------------------
# Manifest content
# ---------------------------------------------------------------------------


def test_manifest_records_choices(tmp_path):
    content = read_file(gen(tmp_path, input_cloud="gcp"), ".agentops-stacks/manifest.yml")
    assert f"project_name: {DEFAULT_PROJECT_NAME}" in content
    assert "cloud: gcp" in content
    assert "cicd_platform: github_actions" in content


def test_manifest_records_component_choices(tmp_path):
    content = read_file(
        gen(tmp_path, input_use_uc_functions="yes"), ".agentops-stacks/manifest.yml"
    )
    assert "uc_functions: yes" in content


# ---------------------------------------------------------------------------
# Usage tracking / cost-attribution tags
# ---------------------------------------------------------------------------

POLICY_ID = "1a2b3c4d-1234-5678-9abc-0123456789ab"
ALL_COMPONENTS = {
    "input_use_vector_search": "yes",
    "input_use_lakebase": "yes",
    "input_use_uc_functions": "yes",
}
LIVE_POLICY_LINE = "budget_policy_id: ${var.usage_policy_id}"
COMMENTED_POLICY_LINE = "# budget_policy_id: ${var.usage_policy_id}"
POLICY_RESOURCE_FILES = [
    "databricks.yml",
    "resources/lakebase.yml",
    "resources/vector_search.yml",
    "resources/data_pipeline.yml",
    "resources/uc_function_registration.yml",
]


def _live_policy_lines(content):
    return [l for l in content.splitlines() if l.strip() == LIVE_POLICY_LINE]


def test_tags_disabled_renders_no_tagging(tmp_path):
    """Opting out renders nothing tag-related: no tags, policy, docs, or script."""
    p = gen(tmp_path, input_enable_cost_tags="no", **ALL_COMPONENTS)
    for f in [
        "databricks.yml",
        "resources/experiment.yml",
        "resources/lakebase.yml",
        "resources/vector_search.yml",
        "resources/data_pipeline.yml",
        "resources/uc_function_registration.yml",
    ]:
        content = read_file(p, f)
        for s in ["tags:", "custom_tags:", "budget_policy_id", "usage_policy_id"]:
            assert s not in content, f"{s!r} unexpectedly in {f}"
    assert not file_exists(p, "docs/usage-tracking.md")
    assert not file_exists(p, "scripts/create_usage_policy.sh")
    assert not file_exists(p, "scripts/check_tags.py")
    assert not file_exists(p, "scripts/apply_service_tags.py")


def _presets_tags(project):
    import yaml

    return yaml.safe_load(read_file(project, "databricks.yml"))["presets"]["tags"]


def test_tags_enabled_tags_every_taggable_resource(tmp_path):
    p = gen(tmp_path, **ALL_COMPONENTS)
    # One tag map for the bundle: presets.tags reaches jobs, pipelines, experiments.
    assert _presets_tags(p) == {"project": DEFAULT_PROJECT_NAME, "environment": "${bundle.target}"}
    for f in ["resources/uc_function_registration.yml", "resources/data_pipeline.yml"]:
        assert "tags:" not in read_file(p, f).replace("custom_tags", ""), f"{f} should rely on presets.tags"
    # presets.tags doesn't reach Lakebase, so it sets the same tags explicitly.
    import yaml

    lakebase = yaml.safe_load(read_file(p, "resources/lakebase.yml"))
    tags = lakebase["resources"]["postgres_projects"]["memory"]["custom_tags"]
    assert {t["key"]: t["value"] for t in tags} == _presets_tags(p)
    assert "budget_policy_id" in read_file(p, "resources/lakebase.yml")
    experiment = read_file(p, "resources/experiment.yml")
    assert "key: agent" in experiment
    assert "value: default" in experiment
    assert file_exists(p, "docs/usage-tracking.md")
    assert file_exists(p, "scripts/create_usage_policy.sh")


def test_tags_without_policy_comments_out_policy_lines(tmp_path):
    """A blank policy ID must never render a live budget_policy_id (empty ID breaks deploy)."""
    p = gen(tmp_path, **ALL_COMPONENTS)
    for f in POLICY_RESOURCE_FILES:
        content = read_file(p, f)
        assert COMMENTED_POLICY_LINE in content, f
        assert not _live_policy_lines(content), f
    assert 'default: ""' in read_file(p, "databricks.yml")


def test_tags_with_policy_wires_policy_everywhere(tmp_path):
    p = gen(tmp_path, input_usage_policy_id=POLICY_ID, **ALL_COMPONENTS)
    for f in POLICY_RESOURCE_FILES:
        assert _live_policy_lines(read_file(p, f)), f"No live policy line in {f}"
    assert f'default: "{POLICY_ID}"' in read_file(p, "databricks.yml")


def test_usage_tracking_doc_and_script_reference_project(tmp_path):
    p = gen(tmp_path)
    assert DEFAULT_PROJECT_NAME in read_file(p, "docs/usage-tracking.md")
    script = read_file(p, "scripts/create_usage_policy.sh")
    assert f'PROJECT="{DEFAULT_PROJECT_NAME}"' in script
    assert "databricks account budget-policy create" in script
    assert "enable_usage_policy.py" in script


EXTRA_TAGS = "cost_center=1234,owner=ml-platform"


def test_extra_cost_tags_reach_every_channel(tmp_path):
    import yaml

    p = gen(tmp_path, input_extra_cost_tags=EXTRA_TAGS, **ALL_COMPONENTS)
    expected = {
        "project": DEFAULT_PROJECT_NAME,
        "environment": "${bundle.target}",
        "cost_center": "1234",
        "owner": "ml-platform",
    }
    assert _presets_tags(p) == expected
    lakebase = yaml.safe_load(read_file(p, "resources/lakebase.yml"))
    tags = lakebase["resources"]["postgres_projects"]["memory"]["custom_tags"]
    assert {t["key"]: t["value"] for t in tags} == expected
    script = read_file(p, "scripts/create_usage_policy.sh")
    assert '{"key": "cost_center", "value": "1234"}' in script
    assert '{"key": "owner", "value": "ml-platform"}' in script


@pytest.mark.parametrize(
    "extra",
    ["project=x", "agent=x", "cost center=1", "no_value", "a=1,,b=2", "owner="],
    ids=["reserved_project", "reserved_agent", "space", "no_equals", "empty_pair", "empty_value"],
)
def test_invalid_extra_cost_tags_rejected(tmp_path, extra):
    with pytest.raises(RuntimeError):
        gen(tmp_path, input_extra_cost_tags=extra)


def test_custom_project_tag_key_used_everywhere(tmp_path):
    """Accounts that govern 'project' need a team-owned key; it must replace 'project' on every channel."""
    import yaml

    p = gen(tmp_path, input_project_tag_key="sk-project", input_extra_cost_tags="project=legacy",
            input_enable_spend_alerts="yes", **ALL_COMPONENTS)
    assert _presets_tags(p) == {
        "sk-project": DEFAULT_PROJECT_NAME, "environment": "${bundle.target}", "project": "legacy",
    }
    lakebase = yaml.safe_load(read_file(p, "resources/lakebase.yml"))
    keys = [t["key"] for t in lakebase["resources"]["postgres_projects"]["memory"]["custom_tags"]]
    assert keys == ["sk-project", "environment", "project"]
    assert '{"key": "sk-project", "value": "${PROJECT}"}' in read_file(p, "scripts/create_usage_policy.sh")
    assert "custom_tags['sk-project'] = :project" in read_file(p, "src/cost/spend_monitor.py")
    assert "custom_tags['sk-project']" in read_file(p, "docs/usage-tracking.md")
    assert "  project_tag_key: sk-project" in read_file(p, ".agentops-stacks/manifest.yml")


@pytest.mark.parametrize("params", [
    {"input_project_tag_key": "environment"},
    {"input_project_tag_key": "agent"},
    {"input_project_tag_key": "bad key"},
    {"input_project_tag_key": "sk-project", "input_extra_cost_tags": "sk-project=x"},
], ids=["environment", "agent", "space", "extra_repeats_key"])
def test_invalid_project_tag_key_rejected(tmp_path, params):
    with pytest.raises(RuntimeError):
        gen(tmp_path, **params)


def test_check_tags_script_rendered_and_wired_in_ci(tmp_path):
    p = gen(tmp_path)
    assert file_exists(p, "scripts/check_tags.py")
    workflows = read_workflow(p)
    for name, content in workflows.items():
        if "bundle-c" in name:
            assert "scripts/check_tags.py" in content, name


@pytest.mark.parametrize("platform,ci_glob", [
    ("gitlab", ".gitlab/pipelines/*.yml"),
    ("azure_devops", ".azure/devops-pipelines/*.yml"),
])
def test_check_tags_wired_in_other_ci_platforms(tmp_path, platform, ci_glob):
    p = gen(tmp_path, input_cicd_platform=platform)
    content = "\n".join(f.read_text() for f in p.glob(ci_glob))
    for target in ("staging", "prod"):
        assert f"python3 scripts/check_tags.py < bundle-{target}.json" in content, target


def _check_tags_module():
    import importlib.util

    path = Path(RESOURCE_TEMPLATE_ROOT_DIRECTORY) / "template/{{.input_root_dir}}/scripts/check_tags.py"
    spec = importlib.util.spec_from_file_location("check_tags", path)
    mod = importlib.util.module_from_spec(spec)
    # Don't write __pycache__ into the template tree (it would be rendered into projects).
    previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = previous
    return mod


def _bundle(resources, mode="production", tags=None, target="prod"):
    return {
        "bundle": {"mode": mode, "target": target},
        "presets": {"tags": tags or {"project": "p", "environment": "staging"}},
        "resources": resources,
    }


def test_check_tags_passes_tagged_bundle():
    errors, warnings, _ = _check_tags_module().check(_bundle({
        "jobs": {"j": {"tags": {"project": "p", "environment": "staging"},
                       "budget_policy_id": "id", "tasks": [{"notebook_task": {}}]}},
        "apps": {"a": {"budget_policy_id": "id"}},
        "postgres_projects": {"m": {"custom_tags": [
            {"key": "project", "value": "p"}, {"key": "environment", "value": "staging"}]}},
    }))
    assert errors == [] and warnings == []


def test_check_tags_flags_missing_tags_and_policy():
    errors, _, notes = _check_tags_module().check(_bundle({
        "model_serving_endpoints": {"e": {"tags": [{"key": "project", "value": "p"}]}},
        "apps": {"a": {}},
        "pipelines": {"pl": {"serverless": True, "tags": {"project": "p", "environment": "s"}}},
        "model_services": {"ms": {}},
    }))
    assert any("model_serving_endpoints.e" in e and "environment" in e for e in errors)
    assert any("apps.a" in e for e in errors)
    assert any("pipelines.pl" in e for e in errors)
    assert any("model_services.ms" in n for n in notes)


@pytest.mark.parametrize("target,mode", [("dev", "development"), ("staging", "production")])
def test_check_tags_missing_policy_only_warns_outside_prod(target, mode):
    """A fresh scaffold (no usage policy yet) keeps PR CI and staging green; prod is gated."""
    errors, warnings, _ = _check_tags_module().check(_bundle({"apps": {"a": {}}}, mode=mode, target=target))
    assert errors == []
    assert any("apps.a" in w for w in warnings)


def test_check_tags_policy_targets_are_configurable():
    errors, _, _ = _check_tags_module().check(
        _bundle({"apps": {"a": {}}}, target="staging"), policy_required_targets=("staging", "prod"))
    assert any("apps.a" in e for e in errors)


def test_check_tags_classic_job_needs_no_policy():
    errors, _, _ = _check_tags_module().check(_bundle({
        "jobs": {"j": {"tags": {"project": "p", "environment": "s"},
                       "job_clusters": [{"job_cluster_key": "main"}], "tasks": []}},
    }))
    assert errors == []


def test_check_tags_job_without_tasks_needs_no_policy():
    errors, warnings, _ = _check_tags_module().check(_bundle({
        "jobs": {"j": {"tags": {"project": "p", "environment": "s"}, "tasks": []}},
    }))
    assert errors == [] and warnings == []


def test_check_tags_warns_when_spend_alerts_notify_no_one():
    job = {"spend_monitor": {"tags": {"project": "p", "environment": "s"}, "budget_policy_id": "id",
                             "email_notifications": {"on_failure": []}, "tasks": [{"notebook_task": {}}]}}
    errors, warnings, _ = _check_tags_module().check(_bundle({"jobs": job}))
    assert errors == [] and any("spend_alert_emails" in w for w in warnings)
    job["spend_monitor"]["email_notifications"]["on_failure"] = ["oncall@example.com"]
    _, warnings, _ = _check_tags_module().check(_bundle({"jobs": job}))
    assert warnings == []


def test_spend_monitor_rejects_zero_budget(tmp_path):
    notebook = read_file(gen(tmp_path, input_enable_spend_alerts="yes"), "src/cost/spend_monitor.py")
    assert "if budget_usd <= 0:" in notebook


def test_ci_gates_fail_closed_and_reuse_bundle_json(tmp_path):
    for platform, pattern in [("gitlab", ".gitlab/pipelines/*.yml"), ("azure_devops", ".azure/devops-pipelines/*.yml"),
                              ("github_actions", ".github/workflows/*.yml")]:
        (tmp_path / platform).mkdir()
        content = "\n".join(f.read_text() for f in gen(tmp_path / platform, input_cicd_platform=platform).glob(pattern))
        for target in ("staging", "prod"):
            assert f"apply_service_tags.py -t {target} --bundle-json bundle-{target}.json" in content, platform
        if platform != "github_actions":
            assert "&& python3 scripts/check_tags.py" not in content, platform  # `&&` in `if` swallows failures


def test_check_tags_requires_presets():
    errors, _, _ = _check_tags_module().check({"resources": {}})
    assert errors and "presets.tags" in errors[0]


def test_spend_monitor_is_opt_in(tmp_path):
    p = gen(tmp_path)
    assert not file_exists(p, "resources/spend_monitor.yml")
    assert not file_exists(p, "src/cost")
    assert "spend_monitor" not in read_file(p, "databricks.yml")
    assert "spend_alerts: no" in read_file(p, ".agentops-stacks/manifest.yml")


def test_spend_monitor_renders_serverless_alert_job(tmp_path):
    import yaml

    p = gen(tmp_path, input_enable_spend_alerts="yes")
    assert "  - ./resources/spend_monitor.yml" in read_file(p, "databricks.yml")
    config = yaml.safe_load(read_file(p, "resources/spend_monitor.yml"))
    job = config["resources"]["jobs"]["spend_monitor"]
    assert "job_clusters" not in job and "new_cluster" not in job["tasks"][0]  # serverless
    assert job["email_notifications"]["on_failure"] == "${var.spend_alert_emails}"
    params = job["tasks"][0]["notebook_task"]["base_parameters"]
    assert params["environment"] == "${bundle.target}"
    assert config["variables"]["spend_alert_emails"]["type"] == "complex"
    notebook = read_file(p, "src/cost/spend_monitor.py")
    assert notebook.startswith("# Databricks notebook source")
    assert "custom_tags['project'] = :project" in notebook
    assert "pricing.effective_list.default" in notebook
    compile(notebook, "spend_monitor.py", "exec")
    assert "spend_alerts: yes" in read_file(p, ".agentops-stacks/manifest.yml")


def test_spend_monitor_needs_cost_tags(tmp_path):
    p = gen(tmp_path, input_enable_spend_alerts="yes", input_enable_cost_tags="no")
    assert not file_exists(p, "resources/spend_monitor.yml")
    assert "spend_monitor" not in read_file(p, "databricks.yml")
    assert not file_exists(p, "docs/cost-runbook.md")


def test_cost_runbook_rendered_with_tags(tmp_path):
    p = gen(tmp_path)
    runbook = read_file(p, "docs/cost-runbook.md")
    assert "budget-ops" in runbook
    assert "can't attribute or block its LLM spend" in runbook  # direct routing note
    (tmp_path / "gw").mkdir()
    gateway = read_file(gen(tmp_path / "gw", input_llm_routing="gateway"), "docs/cost-runbook.md")
    assert "Gateway rate limits" in gateway
    assert "can't attribute or block" not in gateway


def test_prod_cd_warns_without_budget(tmp_path):
    prod = read_workflow(gen(tmp_path), "cd-prod")
    assert "has_budget=true" in prod and "budget_check:" in prod
    assert "::warning::No governance/budgets.yml" in prod
    for platform, glob in [("gitlab", ".gitlab/pipelines/*cd-prod.yml"), ("azure_devops", ".azure/devops-pipelines/*.yml")]:
        (tmp_path / platform).mkdir()
        content = "\n".join(f.read_text() for f in gen(tmp_path / platform, input_cicd_platform=platform).glob(glob))
        assert "No governance/budgets.yml" in content, platform


def _wire(tmp_path, *args):
    """Copy a tags-on, blank-policy project (generated projects are cached) and run the wiring script."""
    project = tmp_path / "wired"
    shutil.copytree(gen(tmp_path, **ALL_COMPONENTS), project)
    result = subprocess.run(
        [sys.executable, "scripts/enable_usage_policy.py", *args],
        cwd=project, capture_output=True, text=True,
    )
    return project, result


def test_enable_usage_policy_wires_every_target(tmp_path):
    other = "aaaaaaaa-1234-5678-9abc-0123456789ab"
    p, result = _wire(tmp_path, f"dev={POLICY_ID}", f"staging={other}", f"prod={other}")
    assert result.returncode == 0, result.stderr
    assert "  usage_policy: set" in read_file(p, ".agentops-stacks/manifest.yml")
    databricks_yml = read_file(p, "databricks.yml")
    assert f"      usage_policy_id: {POLICY_ID}" in databricks_yml
    assert databricks_yml.count(f"      usage_policy_id: {other}") == 2
    for f in POLICY_RESOURCE_FILES:
        content = read_file(p, f)
        assert _live_policy_lines(content), f"No live policy line in {f}"
        assert COMMENTED_POLICY_LINE not in content, f


def test_enable_usage_policy_shared_default(tmp_path):
    p, result = _wire(tmp_path, "--default", POLICY_ID)
    assert result.returncode == 0, result.stderr
    assert f'default: "{POLICY_ID}"' in read_file(p, "databricks.yml")
    for f in POLICY_RESOURCE_FILES:
        assert _live_policy_lines(read_file(p, f)), f


def test_enable_usage_policy_refuses_when_a_target_has_no_id(tmp_path):
    """A target without an ID would deploy an empty budget_policy_id, so nothing may change."""
    p, result = _wire(tmp_path, f"dev={POLICY_ID}", f"prod={POLICY_ID}")
    assert result.returncode != 0
    assert "staging" in result.stderr
    original = gen(tmp_path, **ALL_COMPONENTS)
    for f in POLICY_RESOURCE_FILES:
        assert read_file(p, f) == read_file(original, f), f


@pytest.mark.parametrize("args", [["dev=not-a-uuid"], [f"qa={POLICY_ID}"]], ids=["bad_id", "unknown_target"])
def test_enable_usage_policy_rejects_bad_input(tmp_path, args):
    _, result = _wire(tmp_path, *args)
    assert result.returncode != 0


# ---------------------------------------------------------------------------
# Cloud x CICD matrix — every combination generates cleanly
# ---------------------------------------------------------------------------

MATRIX = [
    (platform, cloud)
    for platform in ["github_actions", "azure_devops", "gitlab"]
    for cloud in ["aws", "azure", "gcp"]
]


@pytest.mark.large
@pytest.mark.parametrize("platform,cloud", MATRIX, ids=[f"{p}-{c}" for p, c in MATRIX])
def test_cloud_cicd_matrix(tmp_path, platform, cloud):
    p = gen(tmp_path, input_cicd_platform=platform, input_cloud=cloud)
    assert p.exists()
    assert file_exists(p, "databricks.yml")
    assert_no_go_templates(p)


# ---------------------------------------------------------------------------
# Invalid params are rejected
# ---------------------------------------------------------------------------

INVALID = [
    ("name_too_short", {"input_project_name": "ab", "input_root_dir": "ab"}),
    ("name_uppercase", {"input_project_name": "MyProject", "input_root_dir": "MyProject"}),
    ("name_starts_digit", {"input_project_name": "1bad", "input_root_dir": "1bad"}),
    ("agent_name_too_short", {"input_initial_agent_name": "ab"}),
    ("usage_policy_id_not_uuid", {"input_usage_policy_id": "not-a-policy-id"}),
]


@pytest.mark.parametrize("label,params", INVALID, ids=[c[0] for c in INVALID])
def test_invalid_params_rejected(tmp_path, label, params):
    with pytest.raises(RuntimeError):
        gen(tmp_path, **params)


# ---------------------------------------------------------------------------
# validate_inputs.py usage-tracking checks
# ---------------------------------------------------------------------------

_VALIDATOR = Path(__file__).resolve().parents[1] / "plugin/skills/agentops-stacks/scripts/validate_inputs.py"


def _validate(**overrides):
    import importlib.util

    spec = importlib.util.spec_from_file_location("validate_inputs", _VALIDATOR)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    config = {"input_project_name": "my_project", "input_root_dir": "my_project", **overrides}
    return mod.validate(config)


def test_validator_defaults_cost_tags_to_yes():
    _, warnings = _validate()
    assert any("No usage policy ID" in w for w in warnings)


@pytest.mark.parametrize("policy_id", [12345, f"{POLICY_ID}\n"], ids=["not_str", "trailing_newline"])
def test_validator_rejects_malformed_policy_id(policy_id):
    errors, _ = _validate(input_usage_policy_id=policy_id)
    assert any("usage_policy_id" in e for e in errors)


@pytest.mark.parametrize(
    "extra,needle",
    [("project=x", "reserved"), ("a=1,a=2", "duplicate"), ("bad tag=1", "extra_cost_tags")],
    ids=["reserved", "duplicate", "pattern"],
)
def test_validator_rejects_bad_extra_cost_tags(extra, needle):
    errors, _ = _validate(input_extra_cost_tags=extra)
    assert any(needle in e for e in errors), errors


def test_validator_accepts_extra_cost_tags():
    errors, _ = _validate(input_extra_cost_tags=EXTRA_TAGS)
    assert not any("extra_cost_tags" in e for e in errors)


def test_validator_checks_routing_and_spend_alerts():
    errors, _ = _validate(input_llm_routing="proxy")
    assert any("input_llm_routing" in e for e in errors)
    _, warnings = _validate(input_llm_routing="gateway")
    assert any("Beta" in w for w in warnings)
    _, warnings = _validate(input_enable_spend_alerts="yes", input_enable_cost_tags="no")
    assert any("spend monitor" in w for w in warnings)


def test_validator_checks_project_tag_key():
    errors, _ = _validate(input_project_tag_key="environment")
    assert any("project_tag_key" in e for e in errors)
    errors, _ = _validate(input_project_tag_key="sk-project", input_extra_cost_tags="sk-project=x")
    assert any("reserved" in e for e in errors)
    errors, _ = _validate(input_extra_cost_tags="owner=")
    assert any("extra_cost_tags" in e for e in errors)
    errors, _ = _validate(input_project_tag_key="sk-project", input_extra_cost_tags="project=x")
    assert not any("extra_cost_tags" in e for e in errors)


def test_validator_accepts_null_policy_id():
    errors, _ = _validate(input_usage_policy_id=None)
    assert not any("usage_policy_id" in e for e in errors)


def test_databricks_yml_has_single_blank_line_before_include(tmp_path):
    for tags in ["yes", "no"]:
        p = gen(tmp_path / tags, input_enable_cost_tags=tags)
        assert "\n\n\ninclude:" not in read_file(p, "databricks.yml")
        assert "\n\ninclude:" in read_file(p, "databricks.yml")


# ---------------------------------------------------------------------------
# Deployed App: env resolved per target, UC grants, schema references, CD starts it
# ---------------------------------------------------------------------------

BUNDLE_SCHEMA = "${resources.schemas.project_schema.name}"


def _app_block(databricks_yml, app="default"):
    """The `resources.apps.<app>` block: from its key to the next 4-space key (or EOF)."""
    start = databricks_yml.index(f"\n    {app}:\n", databricks_yml.index("\n  apps:\n"))
    nxt = re.search(r"\n {0,4}\S", databricks_yml[start + 1:])
    return databricks_yml[start: start + 1 + nxt.start()] if nxt else databricks_yml[start:]


def test_app_env_is_resolved_per_target(tmp_path):
    app = _app_block(read_file(gen(tmp_path), "databricks.yml"))
    assert '["uv", "run", "--frozen", "--no-dev", "python", "app/start_server.py"]' in app
    assert "- name: CATALOG\n            value: ${var.catalog}" in app
    assert f"value: {BUNDLE_SCHEMA}" in app  # dev-prefixed schema, not the raw variable
    assert "- name: MLFLOW_TRACKING_URI\n            value: \"databricks\"" in app
    assert 'value_from: "experiment"' in app


def test_app_attaches_the_artifacts_volume(tmp_path):
    app = _app_block(read_file(gen(tmp_path), "databricks.yml"))
    assert f"securable_full_name: ${{var.catalog}}.{BUNDLE_SCHEMA}.${{resources.volumes.artifacts.name}}" in app
    assert 'securable_type: "VOLUME"' in app and 'permission: "WRITE_VOLUME"' in app


@pytest.mark.parametrize("chunked", ["no", "yes"])
def test_bundle_created_assets_reference_the_bundle_schema(tmp_path, chunked):
    p = gen(tmp_path, **ALL_COMPONENTS, input_has_chunked_table=chunked)
    files = ["resources/experiment.yml", "resources/volumes.yml", "resources/uc_function_registration.yml",
             "resources/vector_search.yml"] + (["resources/data_pipeline.yml"] if chunked == "no" else [])
    for f in files:
        for line in read_file(p, f).splitlines():
            if "${var.schema}" in line:
                # Only a pre-existing, user-owned chunked table stays in the raw schema.
                assert chunked == "yes" and "source_table:" in line, f"{f}: {line.strip()}"
    vs = read_file(p, "resources/vector_search.yml")
    expected = "${var.schema}" if chunked == "yes" else BUNDLE_SCHEMA
    assert f"source_table: ${{var.catalog}}.{expected}." in vs


@pytest.mark.parametrize("platform,files", [
    ("github_actions", [f".github/workflows/{DEFAULT_PROJECT_NAME}-bundle-cd-staging.yml",
                        f".github/workflows/{DEFAULT_PROJECT_NAME}-bundle-cd-prod.yml"]),
    ("gitlab", [f".gitlab/pipelines/{DEFAULT_PROJECT_NAME}-bundle-cd-staging.yml",
                f".gitlab/pipelines/{DEFAULT_PROJECT_NAME}-bundle-cd-prod.yml"]),
    ("azure_devops", [f".azure/devops-pipelines/{DEFAULT_PROJECT_NAME}-bundle-cicd.yml"]),
])
def test_cd_starts_every_app_after_deploy(tmp_path, platform, files):
    p = gen(tmp_path, input_cicd_platform=platform)
    for f in files:
        content = read_file(p, f)
        for target in ("staging", "prod"):
            deploy = f"databricks bundle deploy -t {target}"
            if deploy not in content:
                continue
            run = content.index(f'databricks bundle run "$app" -t {target}')
            assert content.index(deploy) < run, f"{f}: bundle run must follow deploy for {target}"


def test_add_agent_inherits_the_source_app_env(tmp_path):
    """/add-agent: the new App gets the source agent's env, the volume resource, and the bundle schema."""
    project = tmp_path / "copy"
    shutil.copytree(gen(tmp_path, input_use_lakebase="yes"), project)  # don't mutate the cached render
    script = Path(RESOURCE_TEMPLATE_ROOT_DIRECTORY) / "plugin/skills/agentops-stacks/scripts/add_agent.py"
    subprocess.run([sys.executable, str(script), "--name", "support_bot", "--from", "default",
                    "--project-dir", str(project)], check=True, capture_output=True, text=True)
    yml = read_file(project, "databricks.yml")
    app = _app_block(yml, "support_bot")
    assert "LAKEBASE_ENDPOINT" in app and 'value_from: "experiment"' in app
    assert 'permission: "WRITE_VOLUME"' in app and "--no-dev" in app
    assert f"artifact_location: dbfs:/Volumes/${{var.catalog}}/{BUNDLE_SCHEMA}/artifacts" in yml


# ---------------------------------------------------------------------------
# Deploy hygiene and CI auth
# ---------------------------------------------------------------------------


def test_gitignore_keeps_local_artifacts_out_of_deploys(tmp_path):
    gitignore = read_file(gen(tmp_path), ".gitignore")
    for pattern in (".venv/", ".env", "*.db", "mlruns", "__pycache__/"):
        assert pattern in gitignore, pattern


CI_FILES = {
    "github_actions": [f".github/workflows/{DEFAULT_PROJECT_NAME}-bundle-{w}.yml" for w in ("ci", "cd-staging", "cd-prod")],
    "gitlab": [f".gitlab/pipelines/{DEFAULT_PROJECT_NAME}-bundle-{w}.yml" for w in ("ci", "cd-staging", "cd-prod")],
    "azure_devops": [f".azure/devops-pipelines/{DEFAULT_PROJECT_NAME}-bundle-cicd.yml"],
}


@pytest.mark.parametrize("platform", list(CI_FILES))
@pytest.mark.parametrize("cloud", ["aws", "gcp", "azure"])
def test_ci_authenticates_with_sp_oauth_not_a_token(tmp_path, platform, cloud):
    p = gen(tmp_path, input_cicd_platform=platform, input_cloud=cloud)
    for f in CI_FILES[platform]:
        content = read_file(p, f)
        assert "DATABRICKS_TOKEN" not in content, f
        if cloud == "azure":
            assert "ARM_CLIENT_SECRET" in content, f
        else:
            assert "DATABRICKS_CLIENT_ID" in content and "DATABRICKS_CLIENT_SECRET" in content, f
            assert "_SP_CLIENT_SECRET" in content, f


@pytest.mark.parametrize("platform", list(CI_FILES))
def test_ci_runs_the_committed_lock(tmp_path, platform):
    p = gen(tmp_path, input_cicd_platform=platform)
    for f in CI_FILES[platform]:
        content = read_file(p, f)
        assert re.search(r'UV_FROZEN\b[":\s]+(value: )?"1"', content), f"{f}: UV_FROZEN not set"


# ---------------------------------------------------------------------------
# Every CI platform runs the same per-agent eval gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("platform", list(CI_FILES))
def test_every_platform_gates_on_the_per_agent_eval_layout(tmp_path, platform):
    p = gen(tmp_path, input_cicd_platform=platform)
    text = "\n".join(read_file(p, f) for f in CI_FILES[platform])
    assert "evaluation/" not in text  # the pre-migration layout the scaffold never generates
    assert "eval/gates.yml" in text and "eval/evaluate_agent.py" in text
    assert "databricks bundle summary -t staging -o json" in text
    for var in ("DATABRICKS_HOST", "CATALOG", "SCHEMA", "MLFLOW_TRACKING_URI", "MLFLOW_EXPERIMENT_ID"):
        assert var in text, f"{platform}: {var} not set for the eval gate"


@pytest.mark.parametrize("platform", ["gitlab", "azure_devops"])
def test_unit_tests_run_in_the_agent_folder(tmp_path, platform):
    # Each agent has its own pyproject.toml; there's none at the project root.
    ci = read_file(gen(tmp_path, input_cicd_platform=platform), CI_FILES[platform][0])
    assert "cd src/agents/default" in ci
    assert "pytest ../../../tests/" in ci


@pytest.mark.parametrize("platform", ["gitlab", "azure_devops"])
def test_agent_loops_fail_when_any_agent_fails(tmp_path, platform):
    # Without -e, a for-loop's status is its last iteration's: a failing agent could be masked.
    text = "\n".join(read_file(gen(tmp_path, input_cicd_platform=platform), f) for f in CI_FILES[platform])
    assert text.count("eval/evaluate_agent.py) || exit 1") == 3
    assert "bundle run \"$app\" -t staging || exit 1" in text


@pytest.mark.parametrize("cloud", ["aws", "azure"])
def test_azure_devops_eval_steps_have_credentials(tmp_path, cloud):
    ci = read_file(gen(tmp_path, input_cicd_platform="azure_devops", input_cloud=cloud), CI_FILES["azure_devops"][0])
    steps = ci.split("displayName: 'Run eval gate (conditional)'")[1:]
    assert len(steps) == 3
    for step in steps:
        env = step.split("- script:")[0]
        assert ("ARM_CLIENT_SECRET" if cloud == "azure" else "DATABRICKS_CLIENT_SECRET") in env


# ---------------------------------------------------------------------------
# Docs and the API-only App
# ---------------------------------------------------------------------------


def test_agent_server_validates_as_a_responses_agent(tmp_path):
    # AgentServer's first argument is the agent *type*; any other value skips request
    # validation (bad payloads get a 500, not a 400) and the OpenAI trace format.
    content = read_file(gen(tmp_path), "src/agents/default/app/start_server.py")
    assert 'AgentServer("ResponsesAgent")' in content
    # No chat UI is bundled, so the chat proxy would 503 every GET /.
    assert "enable_chat_proxy=True" not in content


def test_readme_local_eval_command_exists(tmp_path):
    readme = read_file(gen(tmp_path), "README.md")
    assert "agent-evaluate" not in readme  # there's no such console script
    assert "uv run --env-file .env python eval/evaluate_agent.py" in readme


@pytest.mark.parametrize("platform", list(CI_FILES))
def test_governance_check_is_described_where_it_runs(tmp_path, platform):
    # Every platform's prod CD fails on an empty governance/posture.md, and the docs say so.
    p = gen(tmp_path, input_cicd_platform=platform)
    assert "governance/posture.md exists but is empty" in "".join(read_file(p, f) for f in CI_FILES[platform])
    for f in ("AGENTS.md", "README.md"):
        line = next(l for l in read_file(p, f).splitlines() if "**Governance posture**" in l)
        assert "prod CD fails if it's empty" in line, f"{f}: {line}"


# ---------------------------------------------------------------------------
# Plugin: installer
# ---------------------------------------------------------------------------


def test_generated_readme_points_at_the_plugin_repo(tmp_path):
    # plugin/ isn't part of a generated project, so a relative installer path can't work.
    readme = read_file(gen(tmp_path), "README.md")
    assert "`./plugin/skills/install_skills.sh`" not in readme
    assert "https://github.com/databricks-solutions/agentops-stacks" in readme


def test_installer_copies_whole_skills_and_commands(tmp_path):
    installer = Path(RESOURCE_TEMPLATE_ROOT_DIRECTORY) / "plugin/skills/install_skills.sh"
    (tmp_path / "databricks.yml").write_text("")  # looks like a project root, so no prompt
    subprocess.run(["bash", str(installer)], cwd=tmp_path, check=True, capture_output=True, text=True,
                   env={**os.environ, "HOME": str(tmp_path)})
    plugin = Path(RESOURCE_TEMPLATE_ROOT_DIRECTORY) / "plugin"
    for skill in ("agentops-stacks", "agentops-bigbook"):
        expected = {f.relative_to(plugin / "skills" / skill) for f in (plugin / "skills" / skill).rglob("*")
                    if f.is_file() and "__pycache__" not in f.parts}
        installed = {f.relative_to(tmp_path / ".claude/skills" / skill)
                     for f in (tmp_path / ".claude/skills" / skill).rglob("*") if f.is_file()}
        assert installed == expected, skill
    commands = {f.name for f in (tmp_path / ".claude/commands").glob("*.md")}
    assert commands == {f.name for f in (plugin / "commands").glob("*.md")}
    assert "add-agent.md" in commands


def test_genie_notebook_uploads_every_skill_file(monkeypatch):
    # The notebook names each skill's files by hand (it can't list a GitHub ref), so this
    # fails when that list drifts from plugin/skills/, the way #49 lost the scripts.
    plugin = Path(RESOURCE_TEMPLATE_ROOT_DIRECTORY) / "plugin/skills"
    uploaded = set()
    workspace = types.SimpleNamespace(mkdirs=lambda path: None, list=lambda path: [],
                                      import_=lambda path, **_: uploaded.add(path))
    me = types.SimpleNamespace(user_name="u")
    client = types.SimpleNamespace(workspace=workspace, current_user=types.SimpleNamespace(me=lambda: me))
    sdk = types.ModuleType("databricks.sdk")
    sdk.WorkspaceClient = lambda: client
    service = types.ModuleType("databricks.sdk.service.workspace")
    service.ImportFormat = types.SimpleNamespace(AUTO="AUTO")
    for name, module in {"databricks": types.ModuleType("databricks"), "databricks.sdk": sdk,
                         "databricks.sdk.service": types.ModuleType("databricks.sdk.service"),
                         "databricks.sdk.service.workspace": service}.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout: io.BytesIO(b"x"))
    runpy.run_path(str(plugin / "install_genie_code_skills.py"), run_name="__main__")
    on_disk = {f"/Users/u/.assistant/skills/{f.relative_to(plugin)}" for f in plugin.glob("*/**/*")
               if f.is_file() and "__pycache__" not in f.parts and (plugin / f.relative_to(plugin).parts[0] / "SKILL.md").exists()}
    assert uploaded == on_disk


def test_genie_notebook_installs_the_same_skills_as_the_installer():
    plugin = Path(RESOURCE_TEMPLATE_ROOT_DIRECTORY) / "plugin/skills"
    shell = re.search(r"^SKILL_NAMES=\((.*)\)$", (plugin / "install_skills.sh").read_text(), re.M).group(1)
    notebook = re.search(r"^SKILLS = \[(.*)\]$", (plugin / "install_genie_code_skills.py").read_text(), re.M).group(1)
    names = lambda s: re.findall(r'"([a-z-]+)"', s)
    on_disk = {d.name for d in plugin.iterdir() if (d / "SKILL.md").exists()}
    assert set(names(shell)) == set(names(notebook)) == on_disk
