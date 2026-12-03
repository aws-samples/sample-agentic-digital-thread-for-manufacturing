# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Destructive onboarding-chat actions wait for the signed-in user to confirm
them (security audit 1202, 03/F8).

The onboarding chat agent reads schemas and sample values from the system it
is onboarding, so text in a source row can try to steer it. A chat tool that
would delete or overwrite a system therefore no longer acts. It answers the
model that a confirmation is waiting on the user (:func:`needs_confirmation`)
and nothing the model could use to confirm it. The chat's tool hook
(``onboard._make_onboard_tool_hook``) then records a pending action here,
bound to the chat caller's verified ``sub``, and sends the browser a
confirmation card (:func:`confirmation_event`). Only the user's own click
reaches ``POST /api/onboard/actions/{id}/confirm``; no tool calls it.

The chat tools that delete or overwrite something, and what happens to each:

* ``reset_system`` on an onboarded system (the full removal: graph data,
  agent runtime and gateway target, registration, scheduled deletion of a
  user's own secret): waits for confirmation (:data:`REMOVE`).
* ``provision_system`` on a system that is already onboarded (its schema,
  mappings and identity rules are rewritten and its agent restarted): waits
  for confirmation (:data:`REPROVISION`).
* ``store_credentials`` over credentials already stored for the system: the
  chat never writes them; the browser gets the secure credential form
  instead, which the user fills in (``store_credentials`` refusal with reason
  :data:`CREDENTIAL_FORM_REASON`).
* ``reset_system`` on a system that is not onboarded only clears the chat's
  own half-done onboarding session (no graph data, runtime or credentials),
  and every other chat tool writes only the onboarding session or proposals;
  they are unchanged.

A pending action is one item in the shared onboarding-sessions table
(:class:`job_store.JobStore`, kind ``onboard-action``): its kind, system id,
the caller's sub, and an expiry :data:`ACTION_TTL_SECONDS` after it was made.
It is used once: the confirm marks it used with one atomic, revision-checked
write (``JobStore.mutate``) before the action runs, so a second confirm, a
replay on another replica, or a confirm after a cancel never runs it again.
Both the tools and the confirm route run in the app process: the onboarding
runtime exports neither tool to the gateway (``NOT_ON_GATEWAY``).
"""
from __future__ import annotations

import logging
import time
import uuid

logger = logging.getLogger(__name__)

#: How long a confirmation card stays usable.
ACTION_TTL_SECONDS = 600

REMOVE = "remove_system"
REPROVISION = "reprovision_system"
KINDS = frozenset({REMOVE, REPROVISION})

#: ``store_credentials``'s refusal reason for credentials that would replace
#: stored ones; the chat's hook answers it with the secure credential form.
CREDENTIAL_FORM_REASON = "replace_in_credential_form"

#: The model-facing status of a tool that waits on the user.
CONFIRMATION_STATUS = "confirmation_required"

PENDING, USED, CANCELLED = "pending", "used", "cancelled"

_STORE = None


def _store():
    global _STORE
    if _STORE is None:
        from .job_store import JobStore
        _STORE = JobStore("onboard-action", ttl_seconds=ACTION_TTL_SECONDS + 300,
                          memory_cap=1000, memory_evictable=lambda state: True)
    return _STORE


def reset_store() -> None:
    """Test seam: drop the process's store (a fresh one is built on next use)."""
    global _STORE
    _STORE = None


_MODEL_TEXT = {
    REMOVE: ("Nothing was removed. Removing '{sid}' deletes its knowledge-graph data, its "
             "agent and its registration, so the user must confirm it with the Confirm button "
             "on the card shown in the chat. Tell the user that. You cannot confirm it, and "
             "calling reset_system again does not confirm it."),
    REPROVISION: ("Nothing was provisioned. '{sid}' is already onboarded, and provisioning it "
                  "again rewrites its schema, field mappings and identity rules and restarts "
                  "its agent, so the user must confirm it with the Confirm button on the card "
                  "shown in the chat. Tell the user that. You cannot confirm it, and calling "
                  "provision_system again does not confirm it."),
}


def needs_confirmation(kind: str, system_id: str) -> dict:
    """The model-facing answer of a tool that waits on the user. It carries no
    action id or anything else that could confirm the action."""
    return {"status": CONFIRMATION_STATUS, "action": kind, "system_id": system_id,
            "message": _MODEL_TEXT[kind].format(sid=system_id)}


_CARD_TEXT = {
    REMOVE: ("Remove {name}",
             "Removes {name} completely: its knowledge-graph data, its agent runtime and "
             "gateway target, and its registration. A system you connected has its stored "
             "credentials scheduled for deletion after 7 days. This takes a few minutes.",
             "Remove"),
    REPROVISION: ("Provision {name} again",
                  "{name} is already onboarded. Provisioning it again rewrites its schema, "
                  "field mappings and identity rules in the knowledge graph and restarts its "
                  "agent.",
                  "Provision again"),
}


def _system_name(system_id: str) -> str:
    try:
        from .catalog import catalog
        entry = catalog.lookup(system_id) or {}
        return str(entry.get("name") or system_id)
    except Exception:  # noqa: BLE001 - the name is a label only
        return system_id


def create(kind: str, system_id: str, sub: str, *, now: "float | None" = None) -> str:
    """Record a pending action for ``sub`` and return its id."""
    if kind not in KINDS or not system_id or not sub:
        raise ValueError("a pending action needs a known kind, a system and a caller")
    action_id = uuid.uuid4().hex
    created = time.time() if now is None else now
    state = {"kind": kind, "system_id": system_id, "sub": sub, "status": PENDING,
             "created_at": created, "expires_at": created + ACTION_TTL_SECONDS}
    if not _store().mutate(action_id, lambda current: state if current is None else None):
        raise RuntimeError("the pending action could not be recorded")
    return action_id


def confirmation_event(tool_name: str, tool_input, result, caller_sub) -> "dict | None":
    """The SSE event a finished chat tool call adds for the user, or None.

    A tool that waits on the user (``status == confirmation_required`` for
    the system the call named) gets a pending action bound to
    ``caller_sub`` and a ``confirmation`` card. A ``store_credentials``
    refusal over stored credentials gets the secure credential form
    (``credential_request``), with field names only. Nothing without a
    verified caller."""
    if not isinstance(result, dict):
        return None
    bare = str(tool_name or "").rsplit("___", 1)[-1]
    system_id = str((tool_input or {}).get("system_id") or "")
    if not system_id or result.get("system_id") != system_id:
        return None
    if bare == "store_credentials" and result.get("reason") == CREDENTIAL_FORM_REASON:
        return {"event": "credential_request", "data": {
            "system_id": system_id, "connection_type": str(result.get("connection_type") or ""),
            "fields": [{"name": n, "type": "password"} for n in result.get("fields") or []]}}
    kind = {"reset_system": REMOVE, "provision_system": REPROVISION}.get(bare)
    if kind is None or result.get("status") != CONFIRMATION_STATUS or result.get("action") != kind:
        return None
    if not caller_sub:
        return None
    action_id = create(kind, system_id, str(caller_sub))
    name = _system_name(system_id)
    title, detail, label = _CARD_TEXT[kind]
    return {"event": "confirmation", "data": {
        "action_id": action_id, "kind": kind, "system_id": system_id, "system_name": name,
        "title": title.format(name=name), "detail": detail.format(name=name),
        "confirm_label": label, "expires_in_seconds": ACTION_TTL_SECONDS}}


def _run(kind: str, system_id: str) -> dict:
    from . import onboard_agent as oa
    from . import onboard_chat_lifecycle as lifecycle
    if kind == REMOVE:
        return oa._reset_in_app(system_id, confirmed=True)
    return lifecycle.provision_for_chat(system_id, confirmed=True)


def _visible(state, sub: str, now: float) -> bool:
    return (isinstance(state, dict) and state.get("sub") == sub
            and float(state.get("expires_at") or 0) > now)


def confirm(action_id: str, sub: str, *, now: "float | None" = None) -> "tuple[int, dict]":
    """Run a pending action for its own user, once: ``(http_status, body)``.
    404 for an unknown, expired or other user's action; 409 once it was used
    or cancelled."""
    now = time.time() if now is None else now
    seen: dict = {}

    def _take(current):
        seen["state"] = current
        if not _visible(current, sub, now) or current.get("status") != PENDING:
            return None
        return {**current, "status": USED, "used_at": now}

    if not sub or not _store().mutate(action_id, _take):
        state = seen.get("state")
        if not sub or not _visible(state, sub, now):
            return 404, {"status": "not_found",
                         "detail": "This confirmation is unknown or has expired. Ask again in "
                                   "the chat."}
        done = state.get("status")
        return 409, {"status": "already_confirmed" if done == USED else "cancelled",
                     "detail": "This confirmation was already used." if done == USED
                     else "This confirmation was cancelled."}
    state = seen["state"]
    logger.info("onboard action %s confirmed: %s %s", action_id, state["kind"],
                state["system_id"])
    result = _run(state["kind"], state["system_id"])
    return 200, {"status": "confirmed", "action": state["kind"],
                 "system_id": state["system_id"], "result": result,
                 "message": user_message(state["kind"], state["system_id"], result)}


def user_message(kind: str, system_id: str, result) -> str:
    """The line the confirmation card shows the user. The tool result's own
    ``message`` is written for the model (it tells it what to do next), so the
    card never shows it."""
    name = _system_name(system_id)
    error = (result or {}).get("error") if isinstance(result, dict) else None
    if error:
        return str(error)
    if kind == REMOVE:
        return (f"Removing {name}. This takes a few minutes; the Onboard page shows "
                "when it is done.")
    return f"Provisioning {name} started. The Onboard page shows its progress."


def cancel(action_id: str, sub: str, *, now: "float | None" = None) -> "tuple[int, dict]":
    """Cancel a pending action for its own user (idempotent): 200 cancelled,
    409 when it was already used, 404 when unknown, expired or another user's."""
    now = time.time() if now is None else now
    seen: dict = {}

    def _cancel(current):
        seen["state"] = current
        if not _visible(current, sub, now) or current.get("status") != PENDING:
            return None
        return {**current, "status": CANCELLED, "cancelled_at": now}

    if sub and _store().mutate(action_id, _cancel):
        return 200, {"status": "cancelled"}
    state = seen.get("state")
    if not sub or not _visible(state, sub, now):
        return 404, {"status": "not_found", "detail": "This confirmation is unknown or has expired."}
    if state.get("status") == CANCELLED:
        return 200, {"status": "cancelled"}
    return 409, {"status": "already_confirmed", "detail": "This confirmation was already used."}
