# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Who an ask turn runs as comes from the admitted request, never the body
(security audit 1202, 01/F2 and 02/A6).

- /api/ask/async, /api/ask/sync and interactive /api/ask ignore the body's
  ``user_id``.
- A ``session_id`` containing "briefing" keeps memory off and the lower
  admission priority, but no longer drops the caller's token: a body value
  must never pick the gateway principal.
"""
from __future__ import annotations

import asyncio
import types

from agents import server
from agents.auth.cognito import UserInfo
from agents.models import AskRequest


def test_ask_async_ignores_body_user_id(monkeypatch):
    started = {}
    jobs: dict = {}
    monkeypatch.setattr(server, "get_config", lambda: types.SimpleNamespace(has_runtime=True))
    monkeypatch.setattr(server, "_prepare_question", lambda body: "q")
    monkeypatch.setattr(server, "_ask_jobs", lambda: jobs)
    monkeypatch.setattr(server, "_claim_ask_slot", lambda *a: None)
    monkeypatch.setattr(server, "_start_ask_worker",
                        lambda job_id, q, sid, user_id, actor, *a: started.update(user_id=user_id))
    out = server.ask_async(AskRequest(question="q", user_id="victim-sub"),
                           actor=None, principal="sub-mallory")
    assert out["status"] == "running"
    assert started["user_id"] == "sub-mallory"


def test_ask_sync_ignores_body_user_id(monkeypatch):
    seen = {}
    monkeypatch.setattr(server, "get_config", lambda: types.SimpleNamespace(has_runtime=True))
    monkeypatch.setattr(server, "_prepare_question", lambda body: "q")

    async def _offload(fn, question, session_id, user_id):
        seen["user_id"] = user_id
        return {"answer": "a"}
    monkeypatch.setattr(server, "offload", _offload)
    request = types.SimpleNamespace(state=types.SimpleNamespace(
        user=UserInfo(user_id="sub-mallory")))
    asyncio.run(server.ask_sync(AskRequest(question="q", user_id="victim-sub"), request))
    assert seen["user_id"] == "sub-mallory"


def _request():
    return types.SimpleNamespace(state=types.SimpleNamespace(
        user=UserInfo(user_id="sub-plain", username="plain"),
        session={"access_token": "user-token", "username": "plain"}))


def test_interactive_ask_ignores_body_user_id():
    _u, user_id, _m, _t = server._ask_stream_identity(
        AskRequest(question="q", user_id="victim-sub"), _request(), False)
    assert user_id == "sub-plain"


def test_briefing_session_id_keeps_the_callers_token():
    body = AskRequest(question="q", session_id="my-BRIEFING-1")
    _u, user_id, write_memory, token = server._ask_stream_identity(body, _request(), True)
    assert token == "user-token"
    assert write_memory is False
    assert user_id == "sub-plain"
