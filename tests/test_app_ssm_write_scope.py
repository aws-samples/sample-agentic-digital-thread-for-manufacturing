# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The app task may write only the SSM parameters the app writes (audit 04/#3).

The sticky deploy-time settings under /adt/ (edge auth, the external OIDC
IdP, the Quick OIDC issuer, the cross-account role, the custom domain) are
read back by app.py and deploy.sh on a flag-less deploy, so a role that can
write them can change identity configuration the operator's next deploy
applies. The app writes a fixed set of Admin-tab settings: the task role's
ssm:PutParameter names exactly those, and no role in any template may write
a sticky name or a /adt/ wildcard.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from _app_synth import synth_app

REPO_ROOT = Path(__file__).resolve().parents[1]
AGENTS = REPO_ROOT / "agentic_digital_thread" / "agents"

#: Sticky deploy-time settings app.py / deploy.sh read back (never app-written).
STICKY_DEPLOY_SETTINGS = (
    "/adt/edge-auth-enabled", "/adt/oidc-issuer-url", "/adt/oidc-client-id",
    "/adt/oidc-client-secret-arn", "/adt/oidc-provider-name", "/adt/oidc-only",
    "/adt/quick-oidc-discovery-url", "/adt/quick-oidc-audience",
    "/adt/cross-account-data-role-arn", "/adt/custom-domain", "/adt/highbyte-enabled",
    "/adt/sfc-enabled", "/adt/observability-enabled", "/adt/orchestrator-runtime-arn",
    "/adt/system-query-mode",
)


def _module_constants(tree: ast.Module) -> dict[str, str]:
    return {target.id: node.value.value for node in tree.body
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            for target in node.targets if isinstance(target, ast.Name)}


def _value(node, constants: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    return None


def app_written_parameters() -> set[str]:
    """Every parameter name agents/ passes to put_parameter(Name=...) or to
    SsmSettingsStore(name, interval_param_name=...). An argument this scan
    cannot resolve to a literal fails the test (a new dynamic name needs a
    decision, not a wildcard)."""
    names: set[str] = set()
    unresolved: list[str] = []
    for path in AGENTS.rglob("*.py"):
        if "tests" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        constants = _module_constants(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            fname = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            args: list = []
            if fname == "put_parameter":
                args = [k.value for k in node.keywords if k.arg == "Name"]
            elif fname == "SsmSettingsStore":
                args = node.args[:1] + [k.value for k in node.keywords
                                        if k.arg in ("param_name", "interval_param_name")]
            for arg in args:
                value = _value(arg, constants)
                if value is None:
                    # self.param_name / self.interval_param_name inside the
                    # store itself carry the constructor's names.
                    if isinstance(arg, ast.Attribute) and arg.attr.endswith("param_name"):
                        continue
                    unresolved.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}")
                else:
                    names.add(value)
    assert not unresolved, f"parameter names the scan cannot resolve: {unresolved}"
    return names


def test_the_stack_list_is_exactly_what_the_app_writes():
    from stacks.adt_compute_stack import APP_WRITTEN_SSM_PARAMETERS
    assert set(APP_WRITTEN_SSM_PARAMETERS) == app_written_parameters()


def test_no_sticky_deploy_setting_is_app_written():
    assert not app_written_parameters() & set(STICKY_DEPLOY_SETTINGS)


@pytest.fixture(scope="module")
def templates(tmp_path_factory) -> dict[str, dict]:
    return synth_app(tmp_path_factory.mktemp("ssm_write"), {"edge_auth": "true"})


_IAM_TYPES = {"AWS::IAM::Policy", "AWS::IAM::ManagedPolicy", "AWS::IAM::Role"}


def _put_parameter_resources(template: dict) -> list[str]:
    found = []
    for resource in template.get("Resources", {}).values():
        if resource.get("Type") not in _IAM_TYPES:
            continue
        props = resource.get("Properties", {})
        documents = [props.get("PolicyDocument")] + [
            p.get("PolicyDocument") for p in props.get("Policies", [])]
        for document in filter(None, documents):
            for statement in document.get("Statement", []):
                actions = statement.get("Action")
                actions = [actions] if isinstance(actions, str) else actions or []
                if statement.get("Effect") == "Allow" and any(
                        a in ("ssm:PutParameter", "ssm:*") for a in actions):
                    resources = statement.get("Resource")
                    resources = resources if isinstance(resources, list) else [resources]
                    found.extend(json.dumps(r) for r in resources)
    return found


def test_task_role_writes_exactly_the_app_parameters(templates):
    written = _put_parameter_resources(templates["ADTComputeStack"])
    expected = app_written_parameters()
    assert len(written) == len(expected), written
    for name in expected:
        assert any(f":parameter{name}\"" in arn for arn in written), (name, written)


def test_no_role_may_write_a_sticky_setting_or_an_adt_wildcard(templates):
    for stack, template in templates.items():
        for arn in _put_parameter_resources(template):
            assert "parameter/adt/*" not in arn and "parameter/*" not in arn, (stack, arn)
            for name in STICKY_DEPLOY_SETTINGS:
                assert f":parameter{name}\"" not in arn, (stack, arn)
