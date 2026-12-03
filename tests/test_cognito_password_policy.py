# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The adt-app sign-in pool and its login client (security audit 04/#8, 01/F3).

The adt-app pool accepted 8-character passwords with no other rule, and its
password client told an unknown user apart from a wrong password and kept
refresh tokens for Cognito's 30-day default. The pool now requires
DEMO_PASSWORD_MIN_LENGTH characters with upper and lower case and a digit
(the generated 16-character demo password always meets it), and the client
hides user existence and keeps refresh tokens for the edge clients' 10 hours.
"""
from __future__ import annotations

import pytest

from _app_synth import synth_app
from stacks._demo_credentials import DEMO_PASSWORD_MIN_LENGTH

_ALL_OPTIONS = {"with_seed": "true", "with_simulator": "true",
                "highbyte_enabled": "true", "highbyte_accept_eula": "true"}


@pytest.fixture(scope="module", params=["defaults", "all_options"])
def templates(request, tmp_path_factory):
    context = {} if request.param == "defaults" else _ALL_OPTIONS
    return synth_app(tmp_path_factory.mktemp(f"cognito_{request.param}"), context)


def _pools(templates):
    for stack, template in templates.items():
        for lid, res in template.get("Resources", {}).items():
            if res["Type"] == "AWS::Cognito::UserPool":
                yield stack, lid, res["Properties"]


def _adt_app_pool(templates) -> dict:
    (props,) = [props for stack, lid, props in _pools(templates)
                if props.get("UserPoolName") == "adt-app"]
    return props


def test_adt_app_pool_requires_length_mixed_case_and_a_digit(templates):
    """Audit 04/#8: the adt-app pool requires the minimum length, upper and
    lower case and a digit, which the generated demo password always has (no
    punctuation: GenerateSecretString excludes it)."""
    policy = _adt_app_pool(templates)["Policies"]["PasswordPolicy"]
    assert policy["MinimumLength"] >= DEMO_PASSWORD_MIN_LENGTH
    assert policy["RequireUppercase"] and policy["RequireLowercase"] and policy["RequireNumbers"]
    assert not policy["RequireSymbols"]


def test_generated_demo_password_meets_the_pool_policy(templates):
    """The policy above holds for the generated password only while the
    generator keeps every other character type (RequireEachIncludedType's
    default) and makes at least the minimum length."""
    (secret,) = [res["Properties"] for template in templates.values()
                 for res in template.get("Resources", {}).values()
                 if res["Type"] == "AWS::SecretsManager::Secret"
                 and res["Properties"].get("Name") == "adt-demo-password"]
    generator = secret["GenerateSecretString"]
    assert generator["ExcludePunctuation"] is True
    for key in ("ExcludeUppercase", "ExcludeLowercase", "ExcludeNumbers"):
        assert not generator.get(key), key
    assert generator.get("RequireEachIncludedType", True) is True
    assert generator["PasswordLength"] >= DEMO_PASSWORD_MIN_LENGTH


def _clients(templates) -> dict[str, dict]:
    return {res["Properties"].get("ClientName", lid): res["Properties"]
            for template in templates.values()
            for lid, res in template.get("Resources", {}).items()
            if res["Type"] == "AWS::Cognito::UserPoolClient"}


def test_login_client_hides_user_existence_and_has_a_short_refresh_token(templates):
    """Audit 04/#8 and 01/F3: no user-existence oracle on the password
    client, and a 10-hour refresh token (the edge clients' value) instead of
    Cognito's 30-day default."""
    client = _clients(templates)["adt-app-client"]
    assert client["PreventUserExistenceErrors"] == "ENABLED"
    assert client["RefreshTokenValidity"] == 600  # minutes
    assert client["TokenValidityUnits"]["RefreshToken"] == "minutes"


@pytest.mark.parametrize("value", ["abcdefghijklmnop", "ABCDEFGHIJKLMNOP1", "Abcdefghijklmnop"])
def test_a_demo_password_override_without_the_classes_is_refused(value):
    import aws_cdk as cdk

    from stacks._demo_credentials import get_demo_password

    app = cdk.App(context={"demo_password": value})
    with pytest.raises(ValueError, match="upper-case"):
        get_demo_password(app)
