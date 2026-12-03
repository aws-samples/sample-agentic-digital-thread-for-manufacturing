# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Per-system group enforcement for the app's own data routes (security
audit 1202, 02/A3).

An operator can restrict a connected system to one Cognito group by setting
``SYSTEM_REQUIRED_GROUP`` on that system's agent runtime (ADR-0049). The
runtime refuses chat tool calls from anyone outside the group. The app also
reads the same source systems directly (Digital Thread resolve, the entity
picker, metric resolves, dashboard cards, the live MQTT feed), so it must
apply the same rule or the restriction can be walked around.

ONE source of truth: the ``SYSTEM_REQUIRED_GROUP`` environment variable on
each system's runtime, the value the runtime itself enforces. The app reads
it through the AgentCore control plane (``GetAgentRuntime``, which the app
task already uses to manage runtimes), caches the whole map for
:data:`REFRESH_SECONDS`, and keeps the last good map for
:data:`STALE_LIMIT_SECONDS` if a refresh fails. With no good map at all the
answer is "unknown", and every onboarded system is refused (fail closed).
Local mode has no runtimes, so nothing is restricted there.

Who is asking is a context variable, set per request with :func:`caller`.
Code that runs with no caller bound (scheduled prompts, cache warmers, live
card drivers, the shared dashboard snapshot) is a service caller and holds
no groups, so it never reads a restricted system. Shared caches add
:func:`cache_scope` to their keys so a result computed for a group member is
never served to someone outside the group.

The MQTT feed belongs to no system unless the deployment names one with
``ADT_MQTT_SYSTEM_ID`` (see :func:`feed_permitted`).
"""
from __future__ import annotations

import contextvars
import logging
import os
import threading
import time
from contextlib import contextmanager
from typing import Callable

from fastapi import Request

logger = logging.getLogger(__name__)

REQUIRED_GROUP_ENV = "SYSTEM_REQUIRED_GROUP"
#: The onboarded system whose data the app's MQTT feed carries, when there
#: is one; unset means the feed is not tied to a system.
MQTT_SYSTEM_ENV = "ADT_MQTT_SYSTEM_ID"
REFRESH_SECONDS = 60.0
#: A failed refresh keeps the last good map this long, then fails closed.
STALE_LIMIT_SECONDS = 15 * 60.0
#: After a failed refresh, wait this long before trying again.
RETRY_SECONDS = 10.0

#: The caller's groups for this request; None means a service caller.
_CALLER: contextvars.ContextVar[frozenset | None] = contextvars.ContextVar(
    "adt_system_access_caller", default=None)


class _Unknown:
    """The required-group map could not be read."""


UNKNOWN = _Unknown()

_lock = threading.Lock()
_reader: "Callable[[], dict[str, str]] | None" = None
_cached: "dict[str, str] | None" = None
_cached_at = 0.0
_failed_at = 0.0


def configure(reader: "Callable[[], dict[str, str]] | None") -> None:
    """Set the function that reads ``{system_id: required_group}`` for every
    system whose runtime sets one. ``None`` means no system can be
    restricted (local mode). Clears the cache."""
    global _reader, _cached, _cached_at, _failed_at
    with _lock:
        _reader = reader
        _cached, _cached_at, _failed_at = None, 0.0, 0.0


def runtime_env_reader(runtime_name_for: Callable[[str], str],
                       system_ids: Callable[[], list[str]],
                       region: str | None = None) -> Callable[[], dict[str, str]]:
    """A reader that takes each system's group from its AgentCore runtime
    environment. One runtime listing, then one ``GetAgentRuntime`` per
    onboarded system that has a runtime. Raises on any control-plane error,
    so the caller can fail closed."""
    def _read() -> dict[str, str]:
        import boto3

        from .runtime_provision_helpers import list_all_agent_runtimes
        control = boto3.client("bedrock-agentcore-control",
                               region_name=region or os.environ.get("AWS_REGION", "us-east-1"))
        by_name = {rt.get("agentRuntimeName"): rt.get("agentRuntimeId")
                   for rt in list_all_agent_runtimes(control)}
        groups: dict[str, str] = {}
        for sid in system_ids():
            rid = by_name.get(runtime_name_for(sid))
            if not rid:
                continue
            env = control.get_agent_runtime(agentRuntimeId=rid).get("environmentVariables") or {}
            group = str(env.get(REQUIRED_GROUP_ENV) or "").strip()
            if group:
                groups[sid] = group
        return groups
    return _read


def required_groups() -> "dict[str, str] | _Unknown":
    """``{system_id: group}`` for every restricted system, or :data:`UNKNOWN`."""
    global _cached, _cached_at, _failed_at
    now = time.monotonic()
    with _lock:
        reader = _reader
        if reader is None:
            return {}
        if _cached is not None and now - _cached_at < REFRESH_SECONDS:
            return _cached
        if _failed_at and now - _failed_at < RETRY_SECONDS:
            return _fallback(now)
        try:
            fresh = dict(reader())
        except Exception as exc:  # noqa: BLE001 - any failure: keep last good, else fail closed
            _failed_at = now
            logger.warning("system access: could not read required groups (%s)",
                           type(exc).__name__)
            return _fallback(now)
        _cached, _cached_at, _failed_at = fresh, now, 0.0
        return fresh


def _fallback(now: float) -> "dict[str, str] | _Unknown":
    if _cached is not None and now - _cached_at < STALE_LIMIT_SECONDS:
        return _cached
    return UNKNOWN


def groups_of(request) -> frozenset:
    """The verified caller's group memberships (set by the auth middleware
    on ``request.state.user.groups``). Empty when there is none."""
    state = getattr(request, "state", None)
    user = getattr(state, "user", None)
    groups = getattr(user, "groups", None) or ()
    return frozenset(str(g) for g in groups)


@contextmanager
def caller(request):
    """Bind ``request``'s caller for the block. Work offloaded from inside
    the block (``agents.offload`` copies the context) sees the same caller."""
    token = _CALLER.set(groups_of(request))
    try:
        yield
    finally:
        _CALLER.reset(token)


async def bind_caller(request: "Request") -> None:
    """Route dependency (``dependencies=[Depends(bind_caller)]``): binds the
    request's caller for the rest of the request. FastAPI runs an async
    dependency in the request's own context, and ``agents.offload`` copies
    that context into the worker thread, so the route body stays a plain
    ``await offload_resolver(...)``. The value lives only in this request's
    context (each request runs in its own task)."""
    _CALLER.set(groups_of(request))


@contextmanager
def service():
    """Run the block as a service caller (no groups), whatever is bound."""
    token = _CALLER.set(None)
    try:
        yield
    finally:
        _CALLER.reset(token)


def _held() -> frozenset:
    return _CALLER.get() or frozenset()


def permits(system_id: str) -> bool:
    """Whether the bound caller may read ``system_id``'s data. Fails closed:
    an unreadable group map refuses every system."""
    groups = required_groups()
    if groups is UNKNOWN:
        return False
    required = groups.get(str(system_id))
    return required is None or required in _held()


def filter_systems(systems: list) -> list:
    """``systems`` (catalog entries with an ``id``) the bound caller may read."""
    groups = required_groups()
    if groups is UNKNOWN:
        return []
    held = _held()
    return [s for s in systems
            if groups.get(str(s.get("id", ""))) is None
            or groups[str(s.get("id", ""))] in held]


def allowed_system_ids(request=None) -> frozenset:
    """The onboarded system ids ``request``'s caller may read (a service
    caller when ``request`` is None). Empty when the group map cannot be
    read (fail closed)."""
    from .catalog import catalog
    ids = [str(s.get("id")) for s in catalog.get_onboarded() if s.get("id")]
    groups = required_groups()
    if groups is UNKNOWN:
        return frozenset()
    held = groups_of(request) if request is not None else frozenset()
    return frozenset(i for i in ids if groups.get(i) is None or groups[i] in held)


def cache_scope() -> tuple:
    """What a shared cache must add to its key: the restricted system ids
    the bound caller may read, sorted; ``()`` when the caller reads only
    unrestricted systems (so cache keys stay as they were when nothing is
    restricted). ``("unknown",)`` while the map cannot be read."""
    groups = required_groups()
    if groups is UNKNOWN:
        return ("unknown",)
    held = _held()
    return tuple(sorted(sid for sid, g in groups.items() if g in held))


def feed_permitted() -> bool:
    """Whether the bound caller may read the MQTT feed: always, unless the
    deployment ties the feed to a system (``ADT_MQTT_SYSTEM_ID``) that the
    caller may not read."""
    sid = os.environ.get(MQTT_SYSTEM_ENV, "").strip()
    return True if not sid else permits(sid)
