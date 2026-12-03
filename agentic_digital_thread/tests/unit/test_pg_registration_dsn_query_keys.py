# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""A PostgreSQL registration DSN cannot steer the connection past the target
check (security audit 1202, 03/F4).

The driver, like libpq, reads host, hostaddr, port, sslrootcert and more
from a URI's query string, and the query value wins. The target check reads only
the authority part. So:

- registration refuses every query key except ``options`` (search_path only)
  and ``sslmode``, and stores a DSN rebuilt from the parsed parts;
- discover, verify, the probes and preflight connect with keyword arguments
  taken from the URI's own parts, pinned (``hostaddr``) to the validated
  address, so even a DSN stored before this check cannot redirect them.
"""
from __future__ import annotations

import pytest

from agents import connection_resolver as cr
from agents.pgdriver import parse_dsn

BAD = ("postgresql://u:p@db.example.com:5432/db?options=-csearch_path%3Dsales"
       "&hostaddr=169.254.170.2&port=80&sslkey=/proc/self/environ")
GOOD = "postgresql://u:p%40ss@db.example.com:5433/plant?options=-csearch_path%3Dsales"


@pytest.mark.parametrize("query", [
    "options=-csearch_path%3Dsales&hostaddr=169.254.170.2",
    "options=-csearch_path%3Dsales&port=80",
    "options=-csearch_path%3Dsales&sslkey=/proc/self/environ",
    "options=-csearch_path%3Dsales&host=10.0.0.9",
    "options=-csearch_path%3Dsales&service=x",
    "options=-csearch_path%3Dsales%20-crole%3Dadmin",
    "options=-csearch_path%3Dsales&options=-csearch_path%3Dother",
    "options=-csearch_path%3Dsales&sslmode=bogus",
])
def test_registration_refuses_query_keys_that_steer_libpq(query):
    with pytest.raises(ValueError):
        cr.parse_pg_registration_dsn(f"postgresql://u:p@db.example.com:5432/db?{query}")


def test_registration_stores_a_rebuilt_dsn():
    non_secret, secret = cr.parse_pg_registration_dsn(GOOD + "&sslmode=require")
    assert non_secret == {"host": "db.example.com", "port": "5433", "dbname": "plant",
                          "schema": "sales"}
    libpq = parse_dsn(secret["connection_string"])
    assert {k: libpq[k] for k in ("host", "port", "dbname", "user", "password", "sslmode")} == {
        "host": "db.example.com", "port": "5433", "dbname": "plant", "user": "u",
        "password": "p@ss", "sslmode": "require"}
    assert libpq["options"] == "-csearch_path=sales"


def test_a_legacy_stored_dsn_still_reads():
    non_secret, _secret = cr.parse_pg_registration_dsn(BAD, strict=False)
    assert non_secret["host"] == "db.example.com"


def test_connect_kwargs_take_only_the_uri_parts():
    kwargs = cr.pg_connect_kwargs(BAD)
    assert kwargs == {"host": "db.example.com", "port": "5432", "dbname": "db",
                      "user": "u", "password": "p", "options": "-csearch_path=sales"}
    assert cr.pg_params_from_dsn(BAD)["port"] == "5432"


def test_pinned_connect_uses_keywords_and_the_validated_address(monkeypatch):
    seen = {}
    monkeypatch.setattr("agents.pgdriver.connect",
                        lambda *a, **k: seen.update(args=a, kwargs=k))
    monkeypatch.setattr("agents.connection_security.validate_connection_target",
                        lambda target, **k: "10.0.0.7")
    cr.pg_connect_pinned(BAD)
    assert seen["args"] == ()
    assert seen["kwargs"]["hostaddr"] == "10.0.0.7"
    assert seen["kwargs"]["port"] == "5432"
    assert "sslkey" not in seen["kwargs"]


def test_discover_and_verify_go_through_the_pinned_connect(monkeypatch):
    from agents import onboard, onboard_agent
    calls = []

    def _pinned(dsn, **extra):
        calls.append(dsn)
        raise RuntimeError("stop")
    monkeypatch.setattr(cr, "pg_connect_pinned", _pinned)
    monkeypatch.setattr(onboard_agent, "_discover_postgres_dsn", lambda e, r: (BAD, "sales"))
    out = onboard_agent._discover_postgres({"id": "x"}, {})
    assert "error" in out
    _t, _n, err = onboard._verify_pg_reachability(BAD, "sales")
    assert err
    assert calls == [BAD, BAD]
