# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Prompt library ownership and schedule validation (security audit 1202,
02/A1, 02/A2, 03/F1).

- Create stamps the caller as owner; PUT, DELETE, schedule, execute and card
  refresh need the owner or an admin. Registry prompts and legacy rows with
  no owner are admin-only.
- PUT takes a typed body: template_id, source, type, owner and schedule are
  refused, so an update can neither move a row nor change its kind.
- Every schedule goes through one validator (the scheduler's own crontab
  parser, at most hourly), the model's output included, and a bad stored
  schedule is skipped at startup instead of stopping the app.
- Unknown ids give 404, not a 500.

Offline: in-memory stores, no Bedrock, no AWS.
"""
from __future__ import annotations

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from agents import prompts as prompts_mod
from tests.unit._role_client import app_client, role_headers

PLAIN = role_headers("plain", sub="sub-alice")
OTHER = role_headers("plain", sub="sub-bob")
ADMIN = role_headers("admin", sub="sub-admin")


class _Store:
    """PromptTemplateStorage stand-in with the real update semantics."""

    def __init__(self, items=()):
        self.items = {i["template_id"]: dict(i) for i in items}

    def save(self, item):
        self.items[item["template_id"]] = dict(item)
        return True

    def get(self, tid):
        return self.items.get(tid)

    def update(self, tid, updates):
        from agents.storage import PromptTemplateStorage

        store = PromptTemplateStorage.__new__(PromptTemplateStorage)
        store._db = self
        return PromptTemplateStorage.update(store, tid, updates)

    # DynamoDBStorage-shaped methods, so the real PromptTemplateStorage.update runs.
    def get_item(self, key):
        item = self.items.get(key["template_id"])
        return dict(item) if item else None

    def put_item(self, item):
        self.items[item["template_id"]] = dict(item)
        return True

    def delete(self, tid):
        self.items.pop(tid, None)
        return True

    def list_all(self, source=None):
        return [i for i in self.items.values() if source is None or i.get("source") == source]


class _Cards:
    def __init__(self):
        self.cards = {"card-reg": {"card_id": "card-reg", "prompt_id": "reg-1"},
                      "card-alice": {"card_id": "card-alice", "prompt_id": "alice-1"}}

    def get(self, cid):
        return self.cards.get(cid)

    def get_by_prompt(self, pid):
        return [c for c in self.cards.values() if c["prompt_id"] == pid]

    def save(self, card):
        self.cards[card["card_id"]] = card

    def list_all(self):
        return list(self.cards.values())


ROWS = [
    {"template_id": "reg-1", "source": "registry", "title": "Shift handover",
     "text": "Summarise open quality holds", "pinned": True, "schedule": None},
    {"template_id": "alice-1", "source": "user", "owner": "sub-alice",
     "title": "Alice's", "text": "alice prompt", "pinned": True},
    {"template_id": "legacy-1", "source": "user", "title": "Old", "text": "no owner"},
]


@pytest.fixture()
def store(monkeypatch):
    s = _Store(ROWS)
    monkeypatch.setattr(prompts_mod, "_prompt_store", s)
    monkeypatch.setattr(prompts_mod, "_card_store", _Cards())
    monkeypatch.setattr(prompts_mod, "_scheduler", AsyncIOScheduler())
    monkeypatch.setattr(prompts_mod, "_execute_fn", lambda text: "answer")
    monkeypatch.setattr(prompts_mod, "_video_fn", None)
    return s


@pytest.fixture()
def client(monkeypatch):
    return app_client(monkeypatch)


def test_create_stamps_owner_and_ignores_client_schedule(client, store):
    r = client.post("/api/prompts", headers=PLAIN,
                    json={"text": "hi", "schedule": "whenever", "source": "registry"})
    assert r.status_code == 200, r.text
    item = store.get(r.json()["template_id"])
    assert item["owner"] == "sub-alice"
    assert item["source"] == "user"
    assert item["schedule"] is None


def test_plain_user_cannot_change_registry_or_other_users_prompts(client, store):
    for tid in ("reg-1", "legacy-1"):
        assert client.put(f"/api/prompts/{tid}", headers=PLAIN, json={"text": "x"}).status_code == 403
        assert client.delete(f"/api/prompts/{tid}", headers=PLAIN).status_code == 403
    assert client.put("/api/prompts/alice-1", headers=OTHER, json={"text": "x"}).status_code == 403
    assert client.delete("/api/prompts/alice-1", headers=OTHER).status_code == 403
    assert store.get("reg-1")["text"] == "Summarise open quality holds"
    assert store.get("alice-1")["text"] == "alice prompt"


def test_owner_and_admin_can_edit(client, store):
    assert client.put("/api/prompts/alice-1", headers=PLAIN, json={"title": "Mine"}).status_code == 200
    assert store.get("alice-1")["title"] == "Mine"
    assert client.put("/api/prompts/reg-1", headers=ADMIN, json={"text": "new"}).status_code == 200
    assert store.get("reg-1")["text"] == "new"


@pytest.mark.parametrize("field,value", [
    ("template_id", "reg-1"), ("source", "registry"), ("type", "video_briefing"),
    ("schedule", "* * * * *"), ("owner", "sub-bob"),
])
def test_update_refuses_fields_outside_the_editable_set(client, store, field, value):
    r = client.put("/api/prompts/alice-1", headers=PLAIN, json={field: value})
    assert r.status_code == 422
    assert store.get("alice-1").get(field) != value


def test_storage_update_never_moves_a_row():
    s = _Store(ROWS)
    s.update("alice-1", {"template_id": "reg-1", "text": "moved?"})
    assert s.get("reg-1")["text"] == "Summarise open quality holds"
    assert s.get("alice-1")["text"] == "moved?"


@pytest.mark.parametrize("path", [
    "/api/prompts/reg-1/execute", "/api/dashboard-cards/card-reg/refresh",
    "/api/prompts/legacy-1/execute",
])
def test_plain_user_cannot_run_shared_prompts(client, store, path):
    assert client.post(path, headers=PLAIN, json={}).status_code == 403


def test_owner_can_run_and_refresh_own_card(client, store):
    assert client.post("/api/prompts/alice-1/execute", headers=PLAIN, json={}).status_code == 200
    assert client.post("/api/dashboard-cards/card-alice/refresh", headers=PLAIN,
                       json={}).status_code == 200
    assert client.post("/api/dashboard-cards/card-reg/refresh", headers=ADMIN,
                       json={}).status_code == 200


@pytest.mark.parametrize("method,path", [
    ("PUT", "/api/prompts/nope"), ("DELETE", "/api/prompts/nope"),
    ("POST", "/api/prompts/nope/execute"), ("POST", "/api/prompts/nope/schedule"),
    ("POST", "/api/dashboard-cards/nope/refresh"),
])
def test_unknown_ids_are_404(client, store, method, path):
    body = {"schedule_text": "daily at 7"} if path.endswith("schedule") else {}
    assert client.request(method, path, headers=ADMIN, json=body).status_code == 404


@pytest.mark.parametrize("cron", ["whenever", "61 * * * *", "* * * * * *", "* * * * *",
                                  "*/5 * * * *", "0,30 * * * *", "`0 7 * * *`"])
def test_bad_or_too_frequent_llm_schedule_is_refused_and_not_stored(client, store, monkeypatch, cron):
    monkeypatch.setattr(prompts_mod, "_invoke_llm", lambda *a: cron)
    r = client.post("/api/prompts/alice-1/schedule", headers=PLAIN, json={"schedule_text": "x"})
    assert r.status_code == 400
    assert not store.get("alice-1").get("schedule")
    assert prompts_mod._scheduler.get_job("prompt_alice-1") is None


def test_valid_schedule_is_stored_and_registered(client, store, monkeypatch):
    monkeypatch.setattr(prompts_mod, "_invoke_llm", lambda *a: "0 7 * * 1-5")
    r = client.post("/api/prompts/alice-1/schedule", headers=PLAIN, json={"schedule_text": "weekdays 7"})
    assert r.status_code == 200
    assert store.get("alice-1")["schedule"] == "0 7 * * 1-5"
    assert prompts_mod._scheduler.get_job("prompt_alice-1") is not None


def test_plain_user_cannot_schedule_registry_prompt(client, store, monkeypatch):
    monkeypatch.setattr(prompts_mod, "_invoke_llm", lambda *a: "0 7 * * *")
    r = client.post("/api/prompts/reg-1/schedule", headers=PLAIN, json={"schedule_text": "x"})
    assert r.status_code == 403


def test_per_user_schedule_cap(client, store, monkeypatch):
    for i in range(prompts_mod.MAX_SCHEDULED_PROMPTS_PER_USER):
        store.save({"template_id": f"a{i}", "source": "user", "owner": "sub-alice",
                    "text": "t", "schedule": "0 7 * * *"})
    monkeypatch.setattr(prompts_mod, "_invoke_llm", lambda *a: "0 8 * * *")
    r = client.post("/api/prompts/alice-1/schedule", headers=PLAIN, json={"schedule_text": "x"})
    assert r.status_code == 409
    # Rescheduling one that already has a schedule is not a new one.
    r = client.post("/api/prompts/a0/schedule", headers=PLAIN, json={"schedule_text": "x"})
    assert r.status_code == 200


@pytest.mark.parametrize("bad", ["whenever", "61 * * * *", "* * * * * *", 5])
def test_init_skips_a_bad_stored_schedule(monkeypatch, bad):
    s = _Store([{"template_id": "p", "text": "t", "schedule": bad},
                {"template_id": "ok", "text": "t", "schedule": "0 7 * * *"}])
    monkeypatch.setattr(prompts_mod, "PromptTemplateStorage", lambda *a, **k: s)
    monkeypatch.setattr(prompts_mod, "DashboardCardStorage", lambda *a, **k: _Cards())
    prompts_mod.init("t", "c", execute_fn=lambda t: "", video_fn=None)
    assert prompts_mod._scheduler.get_job("prompt_p") is None
    assert prompts_mod._scheduler.get_job("prompt_ok") is not None


def test_synthesize_input_is_bounded(client, store, monkeypatch):
    seen = {}

    def _llm(system, content):
        seen["n"] = len(content)
        return "p"
    monkeypatch.setattr(prompts_mod, "_invoke_llm", _llm)
    big = [{"role": "user", "content": "x" * 100_000}]
    r = client.post("/api/prompts/synthesize", headers=PLAIN, json={"messages": big})
    assert r.status_code == 200
    assert seen["n"] <= prompts_mod.MAX_SYNTHESIZE_CHARS


def test_card_list_says_who_may_refresh_each_card(client, store):
    # The dashboard hides Refresh unless the refresh route would accept it.
    def flags(headers):
        cards = client.get("/api/dashboard-cards", headers=headers).json()
        return {c["card_id"]: c["can_refresh"] for c in cards}

    assert flags(PLAIN) == {"card-reg": False, "card-alice": True}
    assert flags(OTHER) == {"card-reg": False, "card-alice": False}
    assert flags(ADMIN) == {"card-reg": True, "card-alice": True}
