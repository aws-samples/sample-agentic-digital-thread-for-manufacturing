# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Session hardening from security audit 1202, surface 1.

- 01/F3: logout revokes the refresh token (Cognito RevokeToken), best-effort,
  then deletes the cookies.
- 01/F4: AUTH_LOCAL_LOGIN_DISABLED=true closes POST /api/auth/login with a
  generic 403, before any Cognito call.
- 01/F5: an id token's email is used only when the token is this client's,
  this pool's, unexpired, an id token, and for the same ``sub`` as the
  verified access token; the per-request email and group lookups are cached
  for a short time.

Offline: a local RSA key stands in for the pool JWKS; Cognito is stubbed.
"""
from __future__ import annotations

import time
import types

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agents.auth.cognito as cognito_mod
import agents.auth.routes as routes_mod
from agents.auth.cognito import CognitoAuth
from agents.auth.middleware import _encode_cookie

REGION = "us-east-1"
POOL = "us-east-1_TESTPOOL"
CLIENT = "app-client-id"
ISS = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}"
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_JWK = {**jwt.algorithms.RSAAlgorithm.to_jwk(_KEY.public_key(), as_dict=True),
        "kid": "k1", "use": "sig", "alg": "RS256"}


def _sign(claims: dict) -> str:
    return jwt.encode(claims, _KEY, algorithm="RS256", headers={"kid": "k1"})


def _access(sub, username):
    now = int(time.time())
    return _sign({"sub": sub, "username": username, "client_id": CLIENT,
                  "token_use": "access", "iss": ISS, "iat": now, "exp": now + 3600})


def _id_token(sub, email, aud=CLIENT, token_use="id", iss=ISS, exp_in=3600):
    now = int(time.time())
    return _sign({"sub": sub, "email": email, "aud": aud, "token_use": token_use,
                  "iss": iss, "iat": now, "exp": now + exp_in})


class _Idp:
    def __init__(self):
        self.calls = []

    class exceptions:  # noqa: N801 - mirrors boto3 shape
        NotAuthorizedException = type("NotAuthorizedException", (Exception,), {})

    def admin_get_user(self, UserPoolId, Username):  # noqa: N803
        self.calls.append(("admin_get_user", Username))
        return {"UserAttributes": [{"Name": "email", "Value": f"{Username}@pool.example"}]}

    def admin_list_groups_for_user(self, Username, UserPoolId):  # noqa: N803
        self.calls.append(("groups", Username))
        return {"Groups": [{"GroupName": "ops"}]}

    def revoke_token(self, **kwargs):
        self.calls.append(("revoke_token", kwargs))
        return {}


@pytest.fixture()
def idp(monkeypatch):
    stub = _Idp()
    monkeypatch.setattr(cognito_mod, "get_config", lambda: types.SimpleNamespace(
        cognito_user_pool_id=POOL, cognito_client_id=CLIENT,
        cognito_client_secret=None, aws_region=REGION))
    monkeypatch.setattr(cognito_mod.boto3, "client", lambda *a, **k: stub)
    monkeypatch.setattr(CognitoAuth, "_get_jwks", lambda self: [_JWK])
    _clear_cache()
    return stub


def _clear_cache():
    getattr(cognito_mod, "clear_identity_cache", lambda: None)()


# --- 01/F5 -----------------------------------------------------------------

def test_own_id_token_supplies_email_without_an_admin_call(idp):
    user = CognitoAuth().validate_token(_access("sub-a", "alice"),
                                        id_token=_id_token("sub-a", "alice@corp.example"))
    assert user.email == "alice@corp.example"
    assert not [c for c in idp.calls if c[0] == "admin_get_user"]


@pytest.mark.parametrize("bad", [
    _id_token("sub-bob", "bob@victim.example"),                 # another user's token
    _id_token("sub-a", "x@evil.example", aud="other-client"),   # another client
    _id_token("sub-a", "x@evil.example", token_use="access"),   # not an id token
    _id_token("sub-a", "x@evil.example", iss="https://evil.example"),
    _id_token("sub-a", "x@evil.example", exp_in=-60),           # expired
], ids=["other-user", "other-client", "not-id-token", "other-issuer", "expired"])
def test_foreign_or_unbound_id_token_never_supplies_email(idp, bad):
    user = CognitoAuth().validate_token(_access("sub-a", "alice"), id_token=bad)
    assert user.email == "alice@pool.example"


def test_email_and_group_lookups_are_cached_per_user(idp):
    auth = CognitoAuth()
    for _ in range(3):
        auth.validate_token(_access("sub-a", "alice"))
        assert auth.get_user_groups("alice") == ["ops"]
    assert [c[0] for c in idp.calls].count("admin_get_user") == 1
    assert [c[0] for c in idp.calls].count("groups") == 1
    _clear_cache()
    auth.get_user_groups("alice")
    assert [c[0] for c in idp.calls].count("groups") == 2


def test_group_cache_expires(idp, monkeypatch):
    auth = CognitoAuth()
    auth.get_user_groups("alice")
    monkeypatch.setattr(cognito_mod, "IDENTITY_CACHE_TTL_SECONDS", 0.0)
    _clear_cache()
    auth.get_user_groups("alice")
    auth.get_user_groups("alice")
    assert [c[0] for c in idp.calls].count("groups") == 3


# --- 01/F3 and 01/F4 ---------------------------------------------------------

def _auth_app(monkeypatch, has_cognito=True):
    monkeypatch.setattr(routes_mod, "get_config",
                        lambda: types.SimpleNamespace(has_cognito=has_cognito))
    monkeypatch.delenv("EDGE_AUTH_ENABLED", raising=False)
    app = FastAPI()
    app.include_router(routes_mod.router)
    return TestClient(app)


def test_logout_revokes_the_refresh_token(idp, monkeypatch):
    c = _auth_app(monkeypatch)
    cookies = {routes_mod._REFRESH_COOKIE: _encode_cookie({"refresh_token": "rt-1"})}
    r = c.post("/api/auth/logout", cookies=cookies)
    assert r.status_code == 200
    assert ("revoke_token", {"Token": "rt-1", "ClientId": CLIENT}) in idp.calls
    assert "adt_session=" in r.headers.get("set-cookie", "")


def test_logout_still_clears_cookies_when_revocation_fails(idp, monkeypatch):
    def _fail(**kwargs):
        raise RuntimeError("cognito down")
    monkeypatch.setattr(idp, "revoke_token", _fail)
    c = _auth_app(monkeypatch)
    cookies = {routes_mod._REFRESH_COOKIE: _encode_cookie({"refresh_token": "rt-1"})}
    r = c.post("/api/auth/logout", cookies=cookies)
    assert r.status_code == 200
    assert "adt_session_refresh=" in r.headers.get("set-cookie", "")


def test_login_refused_when_local_login_is_disabled(monkeypatch):
    called = []

    class _NoAuth:
        def __init__(self, *a, **k):
            called.append("constructed")
    monkeypatch.setattr(routes_mod, "CognitoAuth", _NoAuth)
    monkeypatch.setenv(routes_mod.LOCAL_LOGIN_DISABLED_ENV, "true")
    c = _auth_app(monkeypatch)
    r = c.post("/api/auth/login", json={"email": "ADT", "password": "pw"})
    assert r.status_code == 403
    assert "ADT" not in r.text
    assert called == []


def test_login_open_when_the_setting_is_absent(monkeypatch):
    monkeypatch.delenv(routes_mod.LOCAL_LOGIN_DISABLED_ENV, raising=False)
    c = _auth_app(monkeypatch, has_cognito=False)
    assert c.post("/api/auth/login", json={"email": "a", "password": "b"}).status_code == 200
