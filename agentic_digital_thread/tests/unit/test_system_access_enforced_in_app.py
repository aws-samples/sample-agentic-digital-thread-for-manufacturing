# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Per-system group enforcement in the app's own data routes (security
audit 1202, 02/A3).

A system restricted with SYSTEM_REQUIRED_GROUP on its runtime used to be
refused only in chat; the Digital Thread resolve, the entity picker, metric
resolves, dashboard panels and the MQTT feed read it for any signed-in user.
Now one source (the runtime's own SYSTEM_REQUIRED_GROUP) decides for both,
the app fails closed when it cannot read it, and background work never reads
a restricted system.
"""
from __future__ import annotations

import types

import pytest

from agents import system_access as sa
from agents.auth.cognito import UserInfo
from tests.unit._role_client import app_client, role_headers

RESTRICTED = {"erp": "erp-readers"}
MEMBER = role_headers("plain", sub="sub-m", groups="erp-readers")
OUTSIDER = role_headers("plain", sub="sub-o", groups="")


@pytest.fixture()
def restricted():
    sa.configure(lambda: dict(RESTRICTED))
    yield
    sa.configure(None)


def _request(groups):
    return types.SimpleNamespace(state=types.SimpleNamespace(
        user=UserInfo(user_id="u", groups=list(groups))))


# --- the decision itself ------------------------------------------------------

def test_service_caller_never_reads_a_restricted_system(restricted):
    assert sa.permits("mes") is True
    assert sa.permits("erp") is False
    assert [s["id"] for s in sa.filter_systems([{"id": "erp"}, {"id": "mes"}])] == ["mes"]


def test_member_reads_it_outsider_does_not(restricted):
    with sa.caller(_request(["erp-readers"])):
        assert sa.permits("erp") is True
        assert sa.cache_scope() == ("erp",)
    with sa.caller(_request(["other"])):
        assert sa.permits("erp") is False
        assert sa.cache_scope() == ()


def test_unreadable_group_map_fails_closed():
    def _boom():
        raise RuntimeError("control plane down")
    sa.configure(_boom)
    try:
        assert sa.permits("mes") is False
        assert sa.filter_systems([{"id": "mes"}]) == []
        assert sa.cache_scope() == ("unknown",)
    finally:
        sa.configure(None)


def test_last_good_map_survives_a_short_outage(monkeypatch):
    calls = {"n": 0}

    def _reader():
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("blip")
        return dict(RESTRICTED)
    sa.configure(_reader)
    try:
        assert sa.permits("mes") is True
        monkeypatch.setattr(sa, "REFRESH_SECONDS", 0.0)
        assert sa.permits("mes") is True      # stale but within STALE_LIMIT_SECONDS
        assert sa.permits("erp") is False
    finally:
        sa.configure(None)


def test_local_mode_restricts_nothing():
    sa.configure(None)
    assert sa.permits("erp") is True


def test_allowed_system_ids_for_a_request(restricted, monkeypatch):
    from agents import catalog as catalog_mod
    monkeypatch.setattr(catalog_mod.catalog, "get_onboarded",
                        lambda: [{"id": "erp"}, {"id": "mes"}])
    assert sa.allowed_system_ids(_request([])) == frozenset({"mes"})
    assert sa.allowed_system_ids(_request(["erp-readers"])) == frozenset({"erp", "mes"})
    assert sa.allowed_system_ids(None) == frozenset({"mes"})


def test_runtime_env_reader_reads_system_required_group(monkeypatch):
    class _Control:
        def get_agent_runtime(self, agentRuntimeId):  # noqa: N803
            env = {"rt-erp": {"SYSTEM_REQUIRED_GROUP": "erp-readers"}, "rt-mes": {}}
            return {"environmentVariables": env[agentRuntimeId]}
    import boto3

    from agents import runtime_provision_helpers as rph
    monkeypatch.setattr(boto3, "client", lambda *a, **k: _Control())
    monkeypatch.setattr(rph, "list_all_agent_runtimes", lambda c: [
        {"agentRuntimeName": "adt_erp", "agentRuntimeId": "rt-erp"},
        {"agentRuntimeName": "adt_mes", "agentRuntimeId": "rt-mes"}])
    read = sa.runtime_env_reader(lambda s: f"adt_{s}", lambda: ["erp", "mes", "new"])
    assert read() == {"erp": "erp-readers"}


# --- the routes bind the caller and the work honours it ------------------------

@pytest.fixture()
def client(monkeypatch):
    return app_client(monkeypatch)


@pytest.mark.parametrize("module,attr,method,path,body", [
    ("agents.resolve", "thread_resolve", "POST", "/api/thread/resolve",
     {"entity_type": "batch", "identifier": "B-1"}),
    ("agents.resolve", "thread_entities", "GET", "/api/thread/entities", None),
    ("agents.metric_resolver", "_resolve_metric_payload", "POST", "/api/metrics/resolve",
     {"metric_id": "m"}),
    ("agents.metric_resolver", "_cached_resolve_by_dimension_payload", "POST",
     "/api/metrics/resolve-by-dimension", {"metric_id": "m", "dimension_concept": "d"}),
    ("agents.metric_resolver", "_cached_resolve_heatmap_payload", "POST",
     "/api/metrics/resolve-heatmap",
     {"metric_id": "m", "dimension_concept_x": "x", "dimension_concept_y": "y"}),
    ("agents.dashboard", "_cached_sections_payload", "GET", "/api/dashboard/sections", None),
    ("agents.dashboard", "_cached_active_issues_payload", "GET",
     "/api/dashboard/active-issues", None),
])
def test_route_work_sees_the_callers_groups(client, restricted, monkeypatch,
                                            module, attr, method, path, body):
    import importlib
    mod = importlib.import_module(module)
    seen = []

    def _probe(*a, **k):
        seen.append(sa.permits("erp"))
        return {}
    monkeypatch.setattr(mod, attr, _probe)
    for headers in (MEMBER, OUTSIDER):
        r = client.request(method, path, headers=headers, json=body)
        assert r.status_code == 200, (path, r.text[:300])
    assert seen == [True, False]


def test_line_state_routes_bind_the_caller(client, restricted, monkeypatch):
    from agents import dashboard, dashboard_drill
    seen = []

    def _probe(key, compute, *args):
        seen.append(sa.permits("erp"))
        return {}
    monkeypatch.setattr(dashboard, "line_state_cached", _probe)
    monkeypatch.setattr(dashboard_drill, "line_state_cached", _probe)
    for path in ("/api/dashboard/line-state", "/api/dashboard/line-state/machines"):
        assert client.get(path, headers=OUTSIDER).status_code == 200
        assert client.get(path, headers=MEMBER).status_code == 200
    assert seen == [False, True, False, True]


def test_dashboard_systems_leave_out_restricted_for_outsiders(restricted, monkeypatch):
    from agents import dashboard
    monkeypatch.setattr(dashboard.catalog, "get_onboarded",
                        lambda: [{"id": "erp", "system_type": "ERP"},
                                 {"id": "mes", "system_type": "MES"}])
    assert [s["id"] for s in dashboard._onboarded_for_plant()] == ["mes"]
    with sa.caller(_request(["erp-readers"])):
        assert [s["id"] for s in dashboard._onboarded_for_plant()] == ["erp", "mes"]


def test_shared_cache_never_serves_a_members_read_to_an_outsider(restricted, monkeypatch):
    from agents import dashboard
    monkeypatch.setattr(dashboard, "_panel_read_ttl_seconds", lambda: 60.0)
    dashboard.invalidate_dashboard_read_cache()

    def _compute():
        return {"erp_visible": sa.permits("erp")}
    with sa.caller(_request(["erp-readers"])):
        assert dashboard.dashboard_read_cached(("k",), _compute) == {"erp_visible": True}
    with sa.caller(_request([])):
        assert dashboard.dashboard_read_cached(("k",), _compute) == {"erp_visible": False}
    dashboard.invalidate_dashboard_read_cache()


def test_metric_authority_on_a_restricted_system_is_refused(restricted):
    from agents import metric_resolver as mr
    with pytest.raises(mr.RestrictedSystemError):
        mr._resolve_authority("c", mr.PinnedAuthority("erp"))
    with sa.caller(_request(["erp-readers"])):
        assert mr._resolve_authority("c", mr.PinnedAuthority("erp")).system_id == "erp"


def test_resolve_skips_restricted_systems(restricted):
    from agents import resolve
    assert resolve._skip("erp", set()) is True
    assert resolve._skip("mes", set()) is False
    with sa.caller(_request(["erp-readers"])):
        assert resolve._skip("erp", set()) is False


def test_mqtt_feed_tied_to_a_restricted_system(client, restricted, monkeypatch):
    from agents import mqtt_subscriber
    monkeypatch.setattr(mqtt_subscriber, "get_recent_messages",
                        lambda limit=20: [{"topic": "t", "payload": 1}])
    monkeypatch.setenv(sa.MQTT_SYSTEM_ENV, "erp")
    assert client.get("/api/iot/recent", headers=OUTSIDER).json() == {"messages": []}
    assert client.get("/api/iot/recent", headers=MEMBER).json()["messages"]
    monkeypatch.delenv(sa.MQTT_SYSTEM_ENV)
    assert client.get("/api/iot/recent", headers=OUTSIDER).json()["messages"]


def test_middleware_puts_the_looked_up_groups_on_the_user():
    from agents.auth.middleware import AuthMiddleware

    class _Auth:
        def get_user_groups(self, name):
            return ["erp-readers"]
        is_admin = staticmethod(lambda g: "Admin" in g)
        is_integrator = staticmethod(lambda g: "integrator" in g)
    user, is_admin, _ = AuthMiddleware._identity_roles(_Auth(), UserInfo(user_id="u", username="n"))
    assert user.groups == ["erp-readers"] and is_admin is False

    class _Down(_Auth):
        def get_user_groups(self, name):
            raise RuntimeError("cognito down")
    user, is_admin, _ = AuthMiddleware._identity_roles(
        _Down(), UserInfo(user_id="u", username="n", groups=["erp-readers"]))
    assert user.groups == [] and is_admin is False
