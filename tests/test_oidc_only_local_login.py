# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""--oidc-only closes the ADT app's own password sign-in (audit 01/F4).

oidc_only removed the local directory from the hosted UI, but the app's
POST /api/auth/login, the adt-app-client USER_PASSWORD_AUTH flow and the
shared ADT Admin user stayed. With oidc_only on and allow_local_login off
(the default): no ADT demo user, no password flow on the login client, and
AUTH_LOCAL_LOGIN_DISABLED=true on the app task (the app answers 403).
allow_local_login=true keeps all three for the CLI eval and smoke lanes.
Without oidc_only nothing changes.
"""
from __future__ import annotations

import pytest

from _app_synth import synth_app

_OIDC = {"edge_auth": "true", "oidc_issuer_url": "https://idp.example.com",
         "oidc_client_id": "adt-client",
         "oidc_client_secret_arn": "arn:aws:secretsmanager:us-east-1:111122223333:secret:adt-oidc-AbCdEf",
         "oidc_provider_name": "CorporateIdP"}

_CASES = {
    "oidc_only": ({**_OIDC, "oidc_only": "true"}, False),
    "oidc_only_allow_local": ({**_OIDC, "oidc_only": "true", "allow_local_login": "true"}, True),
    "two_button": (_OIDC, True),
    # Edge auth off: no hosted UI reaches the external provider, so local
    # sign-in must stay on or nobody can sign in at all.
    "oidc_only_edge_off": ({**_OIDC, "edge_auth": "false", "oidc_only": "true"}, True),
    "default": ({}, True),
}


@pytest.fixture(scope="module", params=sorted(_CASES))
def case(request, tmp_path_factory):
    context, local = _CASES[request.param]
    return synth_app(tmp_path_factory.mktemp(request.param), context), local


def _login_client(agentcore: dict) -> dict:
    (props,) = [r["Properties"] for r in agentcore["Resources"].values()
                if r["Type"] == "AWS::Cognito::UserPoolClient"
                and r["Properties"].get("ClientName") == "adt-app-client"]
    return props


def _app_env(compute: dict) -> dict:
    (task_def,) = [r for r in compute["Resources"].values()
                   if r["Type"] == "AWS::ECS::TaskDefinition"]
    return {e["Name"]: e.get("Value")
            for e in task_def["Properties"]["ContainerDefinitions"][0]["Environment"]}


def test_local_sign_in_follows_oidc_only_and_allow_local_login(case):
    templates, local = case
    agentcore, compute = templates["ADTAgentCoreStack"], templates["ADTComputeStack"]
    flows = _login_client(agentcore)["ExplicitAuthFlows"]
    demo_user = [lid for lid in agentcore["Resources"] if lid.startswith("AdtDemoUser")]
    env = _app_env(compute)
    if local:
        assert "ALLOW_USER_PASSWORD_AUTH" in flows
        assert demo_user
        assert "AUTH_LOCAL_LOGIN_DISABLED" not in env
    else:
        assert flows == ["ALLOW_REFRESH_TOKEN_AUTH"]
        assert demo_user == []
        assert env["AUTH_LOCAL_LOGIN_DISABLED"] == "true"


def test_deploy_sh_offers_the_sticky_flag():
    from _app_synth import REPO_ROOT
    deploy = (REPO_ROOT / "agentic_digital_thread" / "deploy.sh").read_text()
    assert "--allow-local-login) ALLOW_LOCAL_LOGIN_MODE=" in deploy
    assert '"/adt/allow-local-login"' in deploy
    assert "-c allow_local_login=$ALLOW_LOCAL_LOGIN_VALUE" in deploy
