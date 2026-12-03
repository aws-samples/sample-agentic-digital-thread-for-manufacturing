# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Roles and identity come from the verified access token, never a cookie.

The ``adt_session`` cookie is unsigned base64 JSON, and the edge path's
``LastAuthUser`` cookie is plain text, so a signed-in user controls the
``username`` either one carries. ``AuthMiddleware`` must look up Cognito
groups with the identity ``CognitoAuth.validate_token`` returned, the same
lookup ``/api/auth/login`` uses. A user who keeps their own valid token and
renames the cookie's username to an administrator stays a plain user.
"""
from __future__ import annotations

import base64
import json
import sys
import types
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

_ADT_ROOT = Path(__file__).resolve().parents[2]
if str(_ADT_ROOT) not in sys.path:
    sys.path.insert(0, str(_ADT_ROOT))

import agents.auth.middleware as middleware_mod  # noqa: E402
from agents.auth.cognito import TokenValidationError, UserInfo  # noqa: E402
from agents.auth.middleware import SESSION_COOKIE_NAME, AuthMiddleware  # noqa: E402

_EDGE_CLIENT = "edgeclient123"
_PREFIX = f"CognitoIdentityServiceProvider.{_EDGE_CLIENT}"

# token -> the identity its verified claims carry
_TOKENS = {
    "alice-token": UserInfo(user_id="sub-alice", email="alice@example.com", username="alice"),
    "admin-token": UserInfo(user_id="sub-admin", email="admin@example.com", username="ADT"),
    # A verified token with no email claim (email arrives some other way).
    "noemail-token": UserInfo(user_id="sub-noemail", email=None, username="carol"),
}
_GROUPS = {"ADT": ["Admin"], "alice": ["analyst"], "carol": ["analyst"]}


class _StubAuth:
    def __init__(self, client_id=None, **_kwargs):
        self.client_id = client_id

    def validate_token(self, token, id_token=None, **_kwargs):
        try:
            return _TOKENS[token]
        except KeyError:
            raise TokenValidationError("bad token") from None

    def get_user_groups(self, username):
        return _GROUPS.get(username, [])

    @staticmethod
    def is_admin(groups):
        return "Admin" in groups

    @staticmethod
    def is_integrator(groups):
        return "integrator" in groups or "Admin" in groups


def _session_cookie(access_token, username):
    raw = json.dumps({"access_token": access_token, "id_token": "", "username": username})
    return {SESSION_COOKIE_NAME: base64.urlsafe_b64encode(raw.encode()).decode()}


def _edge_cookies(cookie_user, access_token):
    return {
        f"{_PREFIX}.LastAuthUser": cookie_user,
        f"{_PREFIX}.{cookie_user}.accessToken": access_token,
        f"{_PREFIX}.{cookie_user}.idToken": "edge-id-token",
    }


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(middleware_mod, "CognitoAuth", _StubAuth)
    monkeypatch.setattr(
        middleware_mod, "get_config", lambda: types.SimpleNamespace(has_cognito=True))
    app = FastAPI()
    app.add_middleware(AuthMiddleware)

    @app.get("/api/whoami")
    async def whoami(request: Request):
        user = request.state.user
        return {
            "user_id": user.user_id, "email": user.email, "username": user.username,
            "is_admin": request.state.is_admin,
            "is_integrator": request.state.is_integrator,
        }

    @app.get("/api/admin/feedback")
    async def admin_feedback():
        return {"ok": True}

    return TestClient(app, follow_redirects=False)


# --- password path: adt_session cookie ------------------------------------

def test_renamed_session_username_does_not_grant_admin(client):
    cookies = _session_cookie("alice-token", "ADT")
    assert client.get("/api/admin/feedback", cookies=cookies).status_code == 403
    me = client.get("/api/whoami", cookies=cookies).json()
    assert me["user_id"] == "sub-alice"
    assert me["is_admin"] is False
    assert me["is_integrator"] is False


def test_own_session_username_is_still_a_plain_user(client):
    cookies = _session_cookie("alice-token", "alice")
    assert client.get("/api/admin/feedback", cookies=cookies).status_code == 403


def test_real_admin_session_still_admin(client):
    cookies = _session_cookie("admin-token", "ADT")
    assert client.get("/api/admin/feedback", cookies=cookies).status_code == 200


def test_real_admin_keeps_admin_whatever_the_cookie_says(client):
    # The role follows the token, so a stale or odd cookie username can't
    # demote the real administrator either.
    cookies = _session_cookie("admin-token", "someone-else")
    assert client.get("/api/admin/feedback", cookies=cookies).status_code == 200


def test_cookie_username_is_not_copied_into_email(client):
    # Email is an audit actor across admin routes; it must not be settable
    # from the cookie when the verified token carries none.
    cookies = _session_cookie("noemail-token", "admin@example.com")
    me = client.get("/api/whoami", cookies=cookies).json()
    assert me["email"] is None
    assert me["username"] == "carol"


def test_invalid_token_with_admin_username_is_unauthorized(client):
    cookies = _session_cookie("forged", "ADT")
    assert client.get("/api/admin/feedback", cookies=cookies).status_code == 401


# --- edge path: LastAuthUser cookie ----------------------------------------

def test_renamed_last_auth_user_does_not_grant_admin(client, monkeypatch):
    monkeypatch.setenv("EDGE_AUTH_CLIENT_ID", _EDGE_CLIENT)
    cookies = _edge_cookies("ADT", "alice-token")
    assert client.get("/api/admin/feedback", cookies=cookies).status_code == 403
    me = client.get("/api/whoami", cookies=cookies).json()
    assert me["user_id"] == "sub-alice"
    assert me["is_admin"] is False


def test_real_admin_edge_session_still_admin(client, monkeypatch):
    monkeypatch.setenv("EDGE_AUTH_CLIENT_ID", _EDGE_CLIENT)
    cookies = _edge_cookies("ADT", "admin-token")
    assert client.get("/api/admin/feedback", cookies=cookies).status_code == 200
