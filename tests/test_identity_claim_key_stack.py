# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The identity-claim signing key is asymmetric and only minters may sign
(audit 04/#4).

The ADR-0049 claim was an HMAC over a shared secret (adt/identity-claim-key)
that every AgentCore runtime could read through the shared runtime role's
``secret:adt*`` grant, so any runtime that could verify a claim could also
mint one for any user and groups. Now:

* the key is a KMS ECC_NIST_P256 SIGN_VERIFY key in ADTAgentCoreStack;
* kms:Sign is granted to the orchestrator's own runtime role only (and, in
  the delegated-token mode, to the app task role and the Quick interceptor);
* the shared runtime role (system agents, query bridge) gets kms:GetPublicKey
  and no kms:Sign, and no role reads the retired secret;
* the orchestrator role carries every grant the shared role gets in its own
  stack, and the app may pass it (only to AgentCore).
"""
from __future__ import annotations

import json

import pytest

from _app_synth import synth_app

_QUICK_OIDC = {"quick_api_enabled": "true",
               "quick_oidc_discovery_url": "https://idp.example.com/.well-known/openid-configuration",
               "quick_oidc_audience": "https://gw.example.com/mcp"}


@pytest.fixture(scope="module")
def default(tmp_path_factory) -> dict[str, dict]:
    return synth_app(tmp_path_factory.mktemp("claim_key_default"), {"edge_auth": "true"})


@pytest.fixture(scope="module")
def delegated(tmp_path_factory) -> dict[str, dict]:
    return synth_app(tmp_path_factory.mktemp("claim_key_delegated"), _QUICK_OIDC)


def _of_type(template: dict, cfn_type: str) -> dict:
    return {lid: r for lid, r in template["Resources"].items() if r["Type"] == cfn_type}


def _statements(template: dict) -> list[tuple[str, dict]]:
    """(role, statement) for every IAM statement in a template: the role is
    its logical id (Ref) in this stack, or the JSON of an imported role."""
    found = []
    for lid, resource in template["Resources"].items():
        props = resource.get("Properties", {})
        if resource["Type"] == "AWS::IAM::Role":
            for policy in props.get("Policies", []) or []:
                found += [(lid, s) for s in policy["PolicyDocument"]["Statement"]]
        elif resource["Type"] in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            roles = props.get("Roles") or [{"Ref": lid}]  # a managed policy names itself
            for role in roles:
                name = role["Ref"] if isinstance(role, dict) and "Ref" in role else json.dumps(role)
                found += [(name, s) for s in props["PolicyDocument"]["Statement"]]
    return found


def _actions(statement: dict) -> list[str]:
    action = statement.get("Action", [])
    return [action] if isinstance(action, str) else action


def _granted(templates: dict, action: str) -> list[str]:
    return [target for template in templates.values()
            for target, s in _statements(template)
            if s.get("Effect") == "Allow" and action in _actions(s)]


def test_the_key_is_an_asymmetric_signing_key(default):
    (key,) = _of_type(default["ADTAgentCoreStack"], "AWS::KMS::Key").values()
    assert key["Properties"]["KeySpec"] == "ECC_NIST_P256"
    assert key["Properties"]["KeyUsage"] == "SIGN_VERIFY"
    (alias,) = _of_type(default["ADTAgentCoreStack"], "AWS::KMS::Alias").values()
    assert alias["Properties"]["AliasName"] == "alias/adt-identity-claim"


def test_only_the_orchestrator_role_may_sign_by_default(default):
    signers = _granted(default, "kms:Sign")
    assert signers and all(t.startswith("OrchestratorRuntimeRole") for t in signers), signers


def test_the_shared_runtime_role_verifies_but_cannot_sign(default):
    agentcore = default["ADTAgentCoreStack"]
    shared = [s for t, s in _statements(agentcore) if t.startswith("RuntimeRole")]
    actions = {a for s in shared for a in _actions(s)}
    assert "kms:GetPublicKey" in actions
    assert "kms:Sign" not in actions and "kms:*" not in actions


def test_no_role_reads_the_retired_hmac_secret(default, delegated):
    for templates in (default, delegated):
        for template in templates.values():
            for _target, statement in _statements(template):
                if "secretsmanager:GetSecretValue" in _actions(statement):
                    text = json.dumps(statement.get("Resource"))
                    assert "identity-claim-key" not in text, text
                    assert not text.rstrip('"]}').endswith(":secret:adt*"), text


def test_delegated_mode_adds_the_app_and_the_interceptor_as_signers(delegated):
    signers = _granted(delegated, "kms:Sign")
    assert any("OrchestratorRuntimeRole" in t for t in signers)
    assert any("QuickGatewayRequestInterceptor" in t for t in signers), signers
    assert any("AdtTaskRole" in t for t in signers), signers
    compute = delegated["ADTComputeStack"]
    (task_def,) = _of_type(compute, "AWS::ECS::TaskDefinition").values()
    env = {e["Name"]: e.get("Value")
           for e in task_def["Properties"]["ContainerDefinitions"][0]["Environment"]}
    assert env["IDENTITY_CLAIM_KEY_READABLE"] == "1"


def test_the_app_holds_no_sign_grant_without_delegated_tokens(default):
    assert not [t for t in _granted(default, "kms:Sign") if "AdtTaskRole" in t]


def test_the_orchestrator_role_has_every_grant_the_shared_role_gets_in_its_stack(default):
    agentcore = default["ADTAgentCoreStack"]

    def grants(prefix: str) -> set[str]:
        """One entry per action (CDK merges statements that share a resource)."""
        return {json.dumps([action, s.get("Resource"), s.get("Condition")], sort_keys=True)
                for t, s in _statements(agentcore) if t.startswith(prefix)
                for action in _actions(s)}

    shared, orchestrator = grants("RuntimeRole"), grants("OrchestratorRuntimeRole")
    assert shared - orchestrator == set()
    extra = orchestrator - shared
    assert len(extra) == 1 and "kms:Sign" in next(iter(extra)), extra


def test_the_app_may_pass_the_orchestrator_role_to_agentcore_only(default):
    compute = default["ADTComputeStack"]
    (statement,) = [s for _t, s in _statements(compute) if "iam:PassRole" in _actions(s)]
    assert statement["Condition"] == {
        "StringEquals": {"iam:PassedToService": "bedrock-agentcore.amazonaws.com"}}
    assert "OrchestratorRuntimeRole" in json.dumps(statement["Resource"])


def test_outputs_name_the_key_and_the_orchestrator_role(default):
    outputs = default["ADTAgentCoreStack"]["Outputs"]
    assert {"IdentityClaimKeyArn", "OrchestratorRuntimeRoleArn", "RuntimeRoleArn"} <= set(outputs)


def test_deploy_creates_the_orchestrator_with_its_own_role():
    from _app_synth import REPO_ROOT
    deploy = (REPO_ROOT / "agentic_digital_thread" / "deploy.sh").read_text()
    assert 'RUNTIME_ROLE=$(cfn_output "ADTAgentCoreStack" "OrchestratorRuntimeRoleArn"' in deploy
    assert 'cfn_output "ADTAgentCoreStack" "IdentityClaimKeyArn"' in deploy
    assert "create-secret --name \"$IDENTITY_CLAIM_SECRET_NAME\"" not in deploy
