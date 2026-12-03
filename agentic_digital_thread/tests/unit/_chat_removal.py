# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The chat's removal runs as a background job: helpers to wait for it."""
from __future__ import annotations

import threading


def removal_threads(system_id: str = "") -> list:
    """The chat removal jobs' threads (of ``system_id``, or all)."""
    prefix = f"chat-removal-{system_id}" if system_id else "chat-removal-"
    return [t for t in threading.enumerate() if t.name.startswith(prefix)]


def wait_for_chat_removals(system_id: str = "", timeout: float = 60.0) -> None:
    """Join the chat removal jobs (of ``system_id``, or all)."""
    for t in removal_threads(system_id):
        t.join(timeout)
        assert not t.is_alive(), f"the removal job {t.name} did not end"


#: The signed-in user a test's chat runs as.
CHAT_USER_SUB = "sub-chat-user"


def user_confirmed(chat_tool, system_id: str, sub: str = CHAT_USER_SUB) -> dict:
    """``chat_tool(system_id)`` as the chat calls it, then, when the tool
    waits on the user (security audit 1202, 03/F8), the user's Confirm on the
    card the chat showed: the pending action the chat's hook records
    (``onboard_pending_actions.confirmation_event``) confirmed by the same
    user. Returns what the confirmed action answered, or the tool's own
    answer when it did not wait on the user."""
    from agents import onboard_pending_actions as pa
    answer = chat_tool(system_id)
    if not (isinstance(answer, dict) and answer.get("status") == pa.CONFIRMATION_STATUS):
        return answer
    name = {pa.REMOVE: "reset_system", pa.REPROVISION: "provision_system"}[answer["action"]]
    card = pa.confirmation_event(name, {"system_id": system_id}, answer, sub)
    assert card and card["event"] == "confirmation", card
    status, body = pa.confirm(card["data"]["action_id"], sub)
    assert status == 200, body
    return body["result"]


def removed_by_the_chat(reset_system, system_id: str) -> dict:
    """``reset_system(system_id)`` as the chat calls it, confirmed by the user
    (:func:`user_confirmed`), and, when that started a removal, the answer
    the chat's next check gives once the removal job has ended
    (``onboard.chat_removal_done_answer`` or
    ``onboard.chat_removal_failure_answer``)."""
    from agents import onboard
    started = user_confirmed(reset_system, system_id)
    if started.get("status") != "removing":
        return started
    wait_for_chat_removals(system_id)
    return (onboard.chat_removal_done_answer(system_id)
            or onboard.chat_removal_failure_answer(system_id) or started)
