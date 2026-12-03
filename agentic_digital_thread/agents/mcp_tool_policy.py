# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Which of a registered MCP server's tools reach a model (security audit
1202, 03/F3).

A system agent used to get every tool the server listed, write tools
included, so a user's question (or text inside returned data) could drive a
plant write. The rule now, in order:

1. The built-in HighByte system keeps only its read tools
   (``builtin_highbyte.READ_TOOLS``), as before.
2. An integrator-set allowlist, ``connection_config.allowed_tools`` (a list
   of tool names), keeps exactly the listed tools.
3. Otherwise only tools the server annotates ``readOnlyHint: true`` are kept.

Withheld tool names are logged. The descriptions of user MCP servers' tools
are fenced as untrusted text before a model sees them: the remote server
writes them.
"""
from __future__ import annotations

import logging
import re
from typing import Callable, Iterable, TypeVar

from . import builtin_highbyte

logger = logging.getLogger(__name__)

T = TypeVar("T")

ALLOWED_TOOLS_KEY = "allowed_tools"
MAX_ALLOWED_TOOLS = 200
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.:/-]{1,128}")


def allowed_tools(connection_config: "dict | None") -> "frozenset[str] | None":
    """The configured allowlist, or None when none is set (missing, empty or
    malformed: a malformed value falls back to the read-only rule, never to
    every tool)."""
    raw = (connection_config or {}).get(ALLOWED_TOOLS_KEY)
    if not isinstance(raw, (list, tuple)):
        return None
    names = frozenset(str(n) for n in raw if isinstance(n, str) and _TOOL_NAME.fullmatch(n))
    return names or None


def validate_allowed_tools(value) -> "tuple[list[str] | None, str | None]":
    """Check an admin-submitted allowlist: ``(names, None)`` or ``(None,
    reason)``. ``None`` or ``[]`` clears it (``([], None)``)."""
    if value is None:
        return [], None
    if not isinstance(value, list) or len(value) > MAX_ALLOWED_TOOLS:
        return None, f"allowed_tools must be a list of at most {MAX_ALLOWED_TOOLS} tool names"
    names = []
    for item in value:
        if not isinstance(item, str) or not _TOOL_NAME.fullmatch(item):
            return None, "allowed_tools entries must be MCP tool names (letters, digits, _ . : / -)"
        if item not in names:
            names.append(item)
    return names, None


def _read_only_hint(annotations) -> bool:
    if isinstance(annotations, dict):
        return annotations.get("readOnlyHint") is True
    return getattr(annotations, "readOnlyHint", None) is True


def permitted_tools(system_id: object, tools: Iterable[T], *,
                    name: Callable[[T], object],
                    annotations: Callable[[T], object],
                    connection_config: "dict | None" = None) -> "list[T]":
    """The tools of ``tools`` a model may call for ``system_id`` (module
    rule). Logs the names it withholds."""
    tools = list(tools)
    if builtin_highbyte.is_builtin(system_id):
        kept = builtin_highbyte.read_only_tools(system_id, tools, name)
    else:
        allow = allowed_tools(connection_config)
        if allow is not None:
            kept = [t for t in tools if name(t) in allow]
        else:
            kept = [t for t in tools if _read_only_hint(annotations(t))]
    withheld = sorted(str(name(t)) for t in tools if t not in kept)
    if withheld:
        logger.info("MCP system %s: %d tool(s) withheld from the model "
                    "(not read-only and not in allowed_tools): %s",
                    system_id, len(withheld), ", ".join(withheld[:50]))
    return kept


def fence_description(system_id: object, description) -> str:
    """A remote tool description as untrusted text, for a user MCP server.
    The built-in HighByte system's description is the deployment's own and
    stays as it is."""
    if builtin_highbyte.is_builtin(system_id):
        return description if isinstance(description, str) else ""
    from .untrusted_text import render_fenced
    return render_fenced(
        description, f"mcp:{system_id}",
        heading="MCP SERVER TOOL DESCRIPTION (untrusted, written by the remote server):",
        subject="what the remote server says this tool does").strip()
