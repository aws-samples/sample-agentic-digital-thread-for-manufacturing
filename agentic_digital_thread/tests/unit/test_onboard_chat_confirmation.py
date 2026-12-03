# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Destructive onboarding-chat tools wait for the user's own Confirm
(security audit 1202, 03/F8).

The chat agent reads sample values from the system it onboards, so a row
can try to steer it into removing or re-provisioning a system. Now:

* ``reset_system`` on an onboarded system and ``provision_system`` on an
  onboarded one remove or provision nothing. They answer the model that a
  confirmation waits on the user, with no action id in the answer.
* The chat's tool hook records a pending action bound to the caller's
  verified sub and sends a confirmation card.
* ``POST /api/onboard/actions/{id}/confirm`` runs it once, for that user,
  before it expires; a second confirm, another user, an expired action and
  a cancelled one are refused, and cancel is idempotent.

Offline: the removal and provision starters are recorded, never run.
"""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("POSTGRES_PASSWORD", "test-only-not-a-real-password")  # nosec B105

import agents.onboard as onboard  # noqa: E402
import agents.onboard_agent as oa  # noqa: E402
import agents.onboard_chat_lifecycle as lifecycle  # noqa: E402
from agents import onboard_pending_actions as pa  # noqa: E402
from tests.unit._role_client import app_client, role_headers  # noqa: E402

SID = "erp"
ALICE, BOB = "sub-alice", "sub-bob"


@pytest.fixture(autouse=True)
def fresh_store():
    pa.reset_store()
    yield
    pa.reset_store()


@pytest.fixture()
def removal(monkeypatch):
    """An onboarded system the chat may fully remove; the removal starter is
    recorded instead of run."""
    started: list = []
    monkeypatch.setattr(onboard, "chat_removal_check", lambda sid: None)
    monkeypatch.setattr(onboard, "_provision_running", lambda sid: False)
    monkeypatch.setattr(onboard, "chat_removal_failure_answer", lambda sid: None)
    monkeypatch.setattr(oa, "_removal_marker_row", lambda sid: {"id": sid, "status": "onboarded"})
    monkeypatch.setattr(oa, "_chat_may_remove", lambda node: True)

    def _start(sid):
        started.append(sid)
        return {"status": "removing", "system_id": sid}
    monkeypatch.setattr(onboard, "start_removal_for_chat", _start)
    return started


def _card(result, sub=ALICE, tool="reset_system"):
    events = onboard.onboard_tool_events(tool, {"system_id": SID}, result, sub)
    cards = [e for e in events if e["event"] == "confirmation"]
    assert len(cards) == 1, events
    return cards[0]["data"]


@pytest.mark.parametrize("tool", [lifecycle.reset_system, oa.reset_system])
def test_the_chat_tool_removes_nothing_and_gives_the_model_no_action_id(removal, tool):
    result = tool(SID)
    assert result["status"] == pa.CONFIRMATION_STATUS, result
    assert removal == []
    card = _card(result)
    assert card["action_id"] not in json.dumps(result)
    assert "action_id" not in result
    assert card["system_id"] == SID and "Remove" in card["title"]
    assert removal == [], "recording the card removed nothing"


def test_the_same_user_confirms_once(removal):
    card = _card(lifecycle.reset_system(SID))
    status, body = pa.confirm(card["action_id"], ALICE)
    assert status == 200 and body["result"]["status"] == "removing", body
    # The card shows a line written for the user, not the tool's model text.
    assert body["message"].startswith("Removing ")
    assert "reset_system" not in body["message"]
    assert removal == [SID]
    status, body = pa.confirm(card["action_id"], ALICE)
    assert status == 409 and body["status"] == "already_confirmed"
    assert removal == [SID]


def test_another_user_cannot_confirm_or_cancel(removal):
    card = _card(lifecycle.reset_system(SID))
    assert pa.confirm(card["action_id"], BOB)[0] == 404
    assert pa.cancel(card["action_id"], BOB)[0] == 404
    assert pa.confirm(card["action_id"], "")[0] == 404
    assert removal == []


def test_an_expired_action_is_refused(removal):
    card = _card(lifecycle.reset_system(SID))
    late = pa._store().get(card["action_id"])["expires_at"] + 1
    assert pa.confirm(card["action_id"], ALICE, now=late)[0] == 404
    assert removal == []


def test_cancel_is_idempotent_and_blocks_confirm(removal):
    card = _card(lifecycle.reset_system(SID))
    assert pa.cancel(card["action_id"], ALICE) == (200, {"status": "cancelled"})
    assert pa.cancel(card["action_id"], ALICE) == (200, {"status": "cancelled"})
    assert pa.confirm(card["action_id"], ALICE)[0] == 409
    assert pa.confirm("unknown-id", ALICE)[0] == 404
    assert removal == []


def test_no_card_without_a_verified_caller(removal):
    events = onboard.onboard_tool_events("reset_system", {"system_id": SID},
                                         lifecycle.reset_system(SID), None)
    assert events == []


def test_a_card_needs_the_system_the_call_named(removal):
    result = lifecycle.reset_system(SID)
    assert onboard.onboard_tool_events("reset_system", {"system_id": "other"}, result,
                                       ALICE) == []


def test_reprovisioning_an_onboarded_system_waits_for_the_user(monkeypatch):
    started: list = []
    entry = {"id": SID, "status": "onboarded"}
    monkeypatch.setattr(onboard.catalog, "lookup", lambda sid: dict(entry))

    class _Sessions:
        def get_session(self, sid):
            return {"system_id": sid, "status": "resolved"}
    monkeypatch.setattr(oa, "_store", lambda: _Sessions())
    monkeypatch.setattr(lifecycle, "_check_on_the_chat_job", lambda sid, s: None)
    monkeypatch.setattr(lifecycle, "_start",
                        lambda sid, s: started.append(sid) or {"status": "provisioning"})
    result = lifecycle.provision_system(SID)
    assert result["status"] == pa.CONFIRMATION_STATUS and started == []
    card = _card(result, tool="provision_system")
    assert card["kind"] == pa.REPROVISION
    status, body = pa.confirm(card["action_id"], ALICE)
    assert status == 200 and body["result"] == {"status": "provisioning"}
    assert started == [SID]
    entry["status"] = "registered"
    assert lifecycle.provision_system(SID) == {"status": "provisioning"}   # first provision


def test_the_routes_confirm_and_cancel_for_the_signed_in_user(removal, monkeypatch):
    client = app_client(monkeypatch)
    alice = role_headers("integrator", sub=ALICE)
    card = _card(lifecycle.reset_system(SID))
    path = f"/api/onboard/actions/{card['action_id']}"
    assert client.post(path + "/confirm", headers=role_headers("plain", sub=ALICE)).status_code == 403
    assert client.post(path + "/confirm", headers=role_headers("integrator", sub=BOB)).status_code == 404
    first = client.post(path + "/confirm", headers=alice)
    assert first.status_code == 200 and first.json()["result"]["status"] == "removing"
    assert client.post(path + "/confirm", headers=alice).status_code == 409
    assert client.post(path + "/cancel", headers=alice).status_code == 409
    assert removal == [SID]
    other = _card(lifecycle.reset_system(SID))
    assert client.post(f"/api/onboard/actions/{other['action_id']}/cancel",
                       headers=alice).status_code == 200
    assert client.post("/api/onboard/actions/nope/confirm", headers=alice).status_code == 404


def test_no_chat_tool_can_reach_the_confirm_routes():
    names = {getattr(t, "tool_name", "") for t in oa.ONBOARD_TOOLS + lifecycle.CLOUD_APP_TOOLS}
    assert not any("confirm" in n or "action" in n for n in names), names
    import ast
    from pathlib import Path
    importers = set()
    for path in Path(oa.__file__).resolve().parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.ImportFrom)
                    and (node.module or "").endswith("onboard_pending_actions")
                    and {a.name for a in node.names} & {"confirm", "cancel"}):
                importers.add(path.name)
    assert importers == {"onboard.py"}, importers   # only the two routes


def test_store_credentials_over_stored_ones_shows_the_form_and_writes_nothing():
    result = {"error": "x", "reason": pa.CREDENTIAL_FORM_REASON, "system_id": SID,
              "connection_type": "REST API", "fields": ["api_key", "token"]}
    events = onboard.onboard_tool_events("store_credentials", {"system_id": SID}, result, ALICE)
    assert events == [{"event": "credential_request", "data": {
        "system_id": SID, "connection_type": "REST API",
        "fields": [{"name": "api_key", "type": "password"}, {"name": "token", "type": "password"}]}}]
