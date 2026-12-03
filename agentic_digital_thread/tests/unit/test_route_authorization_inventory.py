# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Every route outside /api/admin and /api/onboard is listed here on purpose
(security audit 1202, 02 hardening).

The audit found routes that were never given a gate (the prompt library,
and a spec upload route that has since been removed). This inventory is generated from ``app.routes``: a new
route outside the two gated prefixes fails CI until it is added to
:data:`ANY_SIGNED_IN_USER` (meant for every signed-in user) or
:data:`GATED_OUTSIDE_ADMIN` (refused to a plain user by a route dependency
or an inline check). The gated list is also checked by calling each route as
a plain user, with the graph made to fail if it is touched first.
"""
from __future__ import annotations

import re

import pytest

from agents import server
from tests.unit._role_client import app_client, role_headers

#: Public, or open to any signed-in user (their own data, shared reads, or
#: an owner check inside the handler).
ANY_SIGNED_IN_USER = frozenset({
    ("GET", "/health"), ("GET", "/api/branding"), ("GET", "/api/version"),
    ("POST", "/api/auth/login"), ("POST", "/api/auth/logout"), ("GET", "/api/auth/me"),
    ("POST", "/api/ask"), ("POST", "/api/ask/async"), ("GET", "/api/ask/result/{job_id}"),
    ("POST", "/api/ask/sync"),
    ("GET", "/api/affinity/{system_id}"), ("GET", "/api/coverage"),
    ("GET", "/api/dashboard"), ("GET", "/api/dashboard/active-issues"),
    ("GET", "/api/dashboard/line-state"), ("GET", "/api/dashboard/line-state/machines"),
    ("GET", "/api/dashboard/sections"), ("GET", "/api/dashboard/stream"),
    ("GET", "/api/dashboard-cards"),
    ("POST", "/api/dashboard-cards/{card_id}/refresh"),           # owner or admin inside
    ("DELETE", "/api/debug/stream-capture/{capture_id}"),         # own session or admin
    ("GET", "/api/debug/stream-capture/{capture_id}"),
    ("GET", "/api/debug/stream-captures"),
    ("GET", "/api/demo/status"), ("POST", "/api/feedback"),
    ("GET", "/api/iot/recent"), ("GET", "/api/iot/stats"), ("GET", "/api/iot/topics"),
    ("POST", "/api/kg/analyze"),
    ("GET", "/api/memory/events"), ("DELETE", "/api/memory/record"),
    ("GET", "/api/memory/semantic"), ("GET", "/api/memory/sessions"),
    ("POST", "/api/metrics/correct-mapping"),     # files a proposal for a non-steward
    ("POST", "/api/metrics/retire-mapping"),      # files a proposal for a non-steward
    ("POST", "/api/metrics/resolve"), ("POST", "/api/metrics/resolve-by-dimension"),
    ("POST", "/api/metrics/resolve-heatmap"),
    ("GET", "/api/neptune/graph"), ("GET", "/api/neptune/node/{node_id}/neighbors"),
    ("GET", "/api/notifications"),
    ("GET", "/api/prompts"), ("POST", "/api/prompts"), ("POST", "/api/prompts/synthesize"),
    ("DELETE", "/api/prompts/{template_id}"),                     # owner or admin inside
    ("PUT", "/api/prompts/{template_id}"),
    ("POST", "/api/prompts/{template_id}/execute"),
    ("POST", "/api/prompts/{template_id}/schedule"),
    ("GET", "/api/proposed-mappings"),
    ("POST", "/api/proposed-mappings/user-define"),  # files a proposal for a non-steward
    ("GET", "/api/query-guidance"), ("GET", "/api/systems"),
    ("GET", "/api/thread/analytics/concept-coverage"),
    ("GET", "/api/thread/analytics/impact/{concept_id}"),
    ("GET", "/api/thread/analytics/paths"), ("GET", "/api/thread/analytics/vocabulary"),
    ("GET", "/api/thread/boundaries"), ("GET", "/api/thread/correlations"),
    ("GET", "/api/thread/entities"), ("GET", "/api/thread/graph-summary"),
    ("POST", "/api/thread/resolve"),
})

#: Outside the gated prefixes but refused to a plain user.
GATED_OUTSIDE_ADMIN = frozenset({
    ("POST", "/api/metrics/set-authority"),
    ("POST", "/api/neptune/graph/backfill-concepts"), ("POST", "/api/neptune/graph/repair"),
    ("POST", "/api/neptune/graph/repair-schema"),
    ("POST", "/api/proposed-mappings/accept-all"),
    ("POST", "/api/proposed-mappings/accept-high-confidence"),
    ("POST", "/api/proposed-mappings/adjudicate-batch"),
    ("POST", "/api/proposed-mappings/clear-all"),
    ("POST", "/api/proposed-mappings/clear-rejected"),
    ("POST", "/api/proposed-mappings/promote-values"),
    ("POST", "/api/proposed-mappings/reconcile-blocked"),
    ("POST", "/api/proposed-mappings/reject-degenerate"),
    ("POST", "/api/proposed-mappings/reset"),
    ("POST", "/api/proposed-mappings/{mapping_id}/accept"),
    ("POST", "/api/proposed-mappings/{mapping_id}/edit"),
    ("GET", "/api/proposed-mappings/{mapping_id}/guidance-preview"),
    ("POST", "/api/proposed-mappings/{mapping_id}/reject"),
    ("POST", "/api/proposed-mappings/{mapping_id}/reopen"),
    ("POST", "/api/proposed-mappings/{mapping_id}/requeue"),
    ("GET", "/api/query-guidance/reconciliation"),
    ("POST", "/api/query-guidance/{system_id}/clear"),
    ("POST", "/api/query-guidance/{system_id}/prune"),
    ("POST", "/api/thread/learn"),
    ("POST", "/api/thread/rules/{rule_id}/deactivate"),
    ("POST", "/api/thread/rules/{rule_id}/reactivate"),
})

#: FastAPI's own pages, served only in local development (server._api_docs_urls).
_FASTAPI_DOCS = {"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}


def _flat(routes, prefix=""):
    for r in routes:
        orig = getattr(r, "original_router", None)
        if orig is not None:
            p = getattr(getattr(r, "include_context", None), "prefix", "") or ""
            yield from _flat(orig.routes, prefix + p)
        elif getattr(r, "endpoint", None) is not None and getattr(r, "methods", None):
            for m in sorted(r.methods - {"HEAD"}):
                yield m, prefix + r.path


ROUTES = sorted({(m, p) for m, p in _flat(server.app.routes)
                 if not p.startswith(("/api/admin", "/api/onboard")) and p not in _FASTAPI_DOCS})


def test_every_route_outside_the_gated_prefixes_is_listed_on_purpose():
    unlisted = sorted(set(ROUTES) - ANY_SIGNED_IN_USER - GATED_OUTSIDE_ADMIN)
    assert not unlisted, (
        f"route(s) {unlisted} are outside /api/admin and /api/onboard: gate them, or add "
        "them to ANY_SIGNED_IN_USER on purpose")
    gone = sorted((ANY_SIGNED_IN_USER | GATED_OUTSIDE_ADMIN) - set(ROUTES))
    assert not gone, f"listed routes no longer exist: {gone}"
    assert not ANY_SIGNED_IN_USER & GATED_OUTSIDE_ADMIN


@pytest.mark.parametrize("method,path", sorted(GATED_OUTSIDE_ADMIN))
def test_gated_routes_refuse_a_plain_user_before_touching_the_graph(monkeypatch, method, path):
    client = app_client(monkeypatch)

    def _boom(*a, **k):
        raise AssertionError(f"graph touched before the gate: {method} {path}")
    monkeypatch.setattr(server, "neptune_query", _boom)
    r = client.request(method, re.sub(r"\{[^}]+\}", "x", path),
                       headers=role_headers("plain"), json={})
    assert r.status_code == 403, (method, path, r.status_code, r.text[:200])


def test_api_docs_are_off_when_deployed(monkeypatch):
    monkeypatch.setenv("COGNITO_USER_POOL_ID", "us-east-1_EXAMPLE")
    assert server._api_docs_urls() == {"docs_url": None, "redoc_url": None, "openapi_url": None}
    monkeypatch.delenv("COGNITO_USER_POOL_ID")
    assert server._api_docs_urls() == {}


#: The onboarding chat's confirmation routes (audit 1202, 03/F8): onboard-
#: gated by the router dependency (integrator or Admin), and further bound to
#: the user each pending action was recorded for.
ONBOARD_GATED_ACTION_ROUTES = frozenset({
    ("POST", "/api/onboard/actions/{action_id}/confirm"),
    ("POST", "/api/onboard/actions/{action_id}/cancel"),
})


def test_the_confirmation_routes_exist_and_are_onboard_gated(monkeypatch):
    all_routes = {(m, p) for m, p in _flat(server.app.routes)}
    assert ONBOARD_GATED_ACTION_ROUTES <= all_routes
    client = app_client(monkeypatch)
    for method, path in sorted(ONBOARD_GATED_ACTION_ROUTES):
        r = client.request(method, re.sub(r"\{[^}]+\}", "x", path), headers=role_headers("plain"))
        assert r.status_code == 403, (method, path, r.status_code)
