# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The graph view, node details and the chat's explore_graph never return a
System node's connection_config, secret_arn or connection_origin; they keep
connection_type (security audit 1202, 02/A4). Graph snapshots keep them,
since a restore must rebuild working connections."""
from __future__ import annotations

import json

import pytest

from agents import graph_tools, server
from agents.graph_snapshot import without_internal_properties as snapshot_strip
from tests.unit._role_client import app_client, role_headers

SYSTEM_NODE = {"~id": "sys-erp", "~labels": ["System"], "~properties": {
    "id": "erp", "name": "ERP", "connection_type": "PostgreSQL",
    "connection_config": '{"host": "erp-db.internal.example", "port": 5432}',
    "secret_arn": "arn:aws:secretsmanager:us-east-1:111122223333:secret:adt/erp-AbCdEf",
    "connection_origin": "registered",
}}
HIDDEN = ("connection_config", "secret_arn", "connection_origin")


@pytest.fixture()
def client(monkeypatch):
    return app_client(monkeypatch)


def test_graph_view_hides_connection_details(client, monkeypatch):
    def _nq(cypher, params=None):
        if "n:System OR n:Plant" in cypher:
            return [{"n": SYSTEM_NODE}]
        if "field_count" in cypher:
            return [{"field_count": 0, "property_count": 0, "onboarding_log_count": 0}]
        return []
    monkeypatch.setattr(server, "neptune_query", _nq)
    r = client.get("/api/neptune/graph", headers=role_headers("plain"))
    assert r.status_code == 200
    props = r.json()["nodes"][0]["props"]
    assert props["connection_type"] == "PostgreSQL"
    for key in HIDDEN:
        assert key not in props
    assert "erp-db.internal.example" not in r.text


def test_node_neighbors_hide_connection_details(client, monkeypatch):
    def _nq(cypher, params=None):
        if cypher.startswith("MATCH (n) WHERE id(n) = $nid RETURN n"):
            return [{"n": SYSTEM_NODE}]
        return []
    monkeypatch.setattr(server, "neptune_query", _nq)
    r = client.get("/api/neptune/node/sys-erp/neighbors", headers=role_headers("plain"))
    assert r.status_code == 200
    props = r.json()["node"]["properties"]
    assert props["connection_type"] == "PostgreSQL"
    for key in HIDDEN:
        assert key not in props


def test_explore_graph_strips_and_refuses_connection_properties(monkeypatch):
    monkeypatch.setattr(graph_tools, "neptune_query_checked",
                        lambda cypher: [{"s": dict(SYSTEM_NODE["~properties"])}])
    monkeypatch.setattr(graph_tools._inactive_joins, "withhold", lambda c, r, q: (r, {}))
    monkeypatch.setattr(graph_tools, "container_contents", lambda r, q: None)
    out = json.loads(graph_tools.explore_graph("MATCH (s:System) RETURN properties(s) AS s"))
    row = out["results"][0]["s"]
    assert row["connection_type"] == "PostgreSQL"
    for key in HIDDEN:
        assert key not in row
    refused = json.loads(graph_tools.explore_graph(
        "MATCH (s:System) RETURN s.secret_arn AS a"))
    assert refused.get("query_failed") is True


def test_snapshot_keeps_connection_details():
    kept = snapshot_strip(dict(SYSTEM_NODE["~properties"]))
    for key in HIDDEN:
        assert key in kept
