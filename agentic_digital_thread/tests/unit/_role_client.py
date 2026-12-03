# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""A TestClient for the real app behind the real AuthMiddleware, where a
test header picks who is calling (security audit 1202 regression tests).

Only token validation is replaced: ``x-test-role: plain|integrator|admin``
(optionally ``x-test-sub`` and ``x-test-groups``, comma separated) becomes
the verified identity. Everything after "who is this and which groups do
they hold" is the real code: the /api/admin prefix gate, router
dependencies, inline checks and handlers. No lifespan runs.
"""
from __future__ import annotations

import types

from fastapi.testclient import TestClient

ROLE_HEADER = "x-test-role"
SUB_HEADER = "x-test-sub"
GROUPS_HEADER = "x-test-groups"


def role_headers(role: str, sub: str | None = None, groups: str | None = None) -> dict:
    h = {ROLE_HEADER: role}
    if sub:
        h[SUB_HEADER] = sub
    if groups is not None:
        h[GROUPS_HEADER] = groups
    return h


def install(monkeypatch):
    """Patch the middleware so the role header is the verified identity."""
    import agents.auth.middleware as mw
    from agents.auth.cognito import UserInfo
    from agents.auth.middleware import AuthMiddleware

    monkeypatch.setattr(mw, "get_config", lambda: types.SimpleNamespace(has_cognito=True))

    def _resolve(self, request):
        role = request.headers.get(ROLE_HEADER)
        if not role:
            return None, None, False
        sub = request.headers.get(SUB_HEADER) or f"sub-{role}"
        raw_groups = request.headers.get(GROUPS_HEADER)
        if raw_groups is None:
            groups = {"admin": ["Admin"], "integrator": ["integrator"]}.get(role, [])
        else:
            groups = [g for g in raw_groups.split(",") if g]
        user = UserInfo(user_id=sub, email=f"{role}@example.com", username=role, groups=groups)
        return object(), (user, {"access_token": f"tok-{role}", "username": role}), False

    def _roles(auth, user):
        return user, "Admin" in user.groups, ("integrator" in user.groups or "Admin" in user.groups)

    monkeypatch.setattr(AuthMiddleware, "_resolve_cookie_session", _resolve)
    monkeypatch.setattr(AuthMiddleware, "_identity_roles", staticmethod(_roles))
    monkeypatch.setattr(AuthMiddleware, "_validate_edge_session", staticmethod(lambda r: None))


def app_client(monkeypatch, app=None) -> TestClient:
    install(monkeypatch)
    if app is None:
        from agents import server
        app = server.app
    return TestClient(app, raise_server_exceptions=False)
