# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""SSRF guard rules for a deployed app (security audit 1202, 03/F5).

- Loopback is refused when deployed (the app has a Cognito pool); local
  development keeps it for local probes.
- The VPC resolver (each VPC CIDR's base + 2, from ADT_VPC_CIDRS) is refused
  when deployed.
- RFC1918 stays allowed: the workshop onboards in-VPC databases and the
  HighByte hub behind an internal load balancer.
- Plain http goes only to an in-VPC address, never a public one.
"""
from __future__ import annotations

import socket

import httpx
import pytest

from agents import connection_security as cs
from agents import pinned_http


@pytest.fixture()
def dns(monkeypatch):
    table = {"hub.internal.example": "10.0.12.7", "public.example.com": "52.0.0.10",
             "localhost": "127.0.0.1"}

    def _gai(host, port, *a, **k):
        ip = table.get(host, host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))]
    monkeypatch.setattr(cs.socket, "getaddrinfo", _gai)
    return table


@pytest.fixture()
def deployed(monkeypatch):
    monkeypatch.setenv("COGNITO_USER_POOL_ID", "us-east-1_EXAMPLE")
    monkeypatch.setenv("ADT_VPC_CIDRS", "10.0.0.0/16, 172.31.0.0/16")


@pytest.mark.parametrize("target", [
    "https://127.0.0.1:8000/", "https://localhost/", "https://[::1]/",
    "https://10.0.0.2/", "https://172.31.0.2/",
])
def test_deployed_app_refuses_loopback_and_the_vpc_resolver(dns, deployed, target):
    with pytest.raises(cs.ConnectionTargetError):
        cs.validated_addresses(target, connection_type="REST API")


@pytest.mark.parametrize("target", [
    "https://10.0.0.5/", "https://10.0.1.2/", "https://192.168.1.10/",
    "https://hub.internal.example/", "postgresql://u:p@10.0.3.4:5432/db",
])
def test_deployed_app_keeps_in_vpc_targets(dns, deployed, target):
    assert cs.validated_addresses(target, connection_type="REST API")


def test_local_development_keeps_loopback(dns, monkeypatch):
    monkeypatch.delenv("COGNITO_USER_POOL_ID", raising=False)
    monkeypatch.delenv("ADT_DENY_LOCAL_TARGETS", raising=False)
    assert cs.validated_addresses("https://127.0.0.1:8000/", connection_type="REST API")


def test_plain_http_only_to_an_in_vpc_address(dns, deployed):
    req = httpx.Request("GET", "http://hub.internal.example:45345/mcp")
    assert pinned_http.pin_request(req, "MCP Server") == ["10.0.12.7"]
    with pytest.raises(cs.ConnectionTargetError):
        pinned_http.pin_request(httpx.Request("GET", "http://public.example.com/x"), "REST API")
    with pytest.raises(cs.ConnectionTargetError):
        pinned_http.pin_request(httpx.Request("GET", "http://127.0.0.1:8000/api/admin/x"),
                                "REST API")
    assert pinned_http.pin_request(httpx.Request("GET", "https://public.example.com/x"),
                                   "REST API") == ["52.0.0.10"]
