"""Reduce Token Usage: measure where a chat's tokens go and switch on, per rule, only the savings
that help (big terminal output, whole-file reads of big files, very long chats).

Every rule starts in observe mode: it logs what it would have done and changes nothing.
"""

from __future__ import annotations

import logging
from pathlib import Path

from .rtu import hooks, rpc, tools

logger = logging.getLogger(__name__)

_plugin = None
SKILL_PATH = Path(__file__).resolve().parent / "skills" / "guide" / "SKILL.md"


def register(ctx) -> None:
    """Wire the hook callbacks (each wrapped: never raises, returns None on error), then the agent tools,
    the bundled skill and the Desktop RPC methods (each group isolated so one failure leaves the rest)."""
    global _plugin
    _plugin = hooks.Plugin(ctx)
    for name, callback in _plugin.callbacks().items():
        ctx.register_hook(name, callback)
    try:
        tools.register(ctx, _plugin.store, _plugin.events_dir)
    except Exception as exc:
        logger.warning("reduce-token-usage: tools not registered: %s", exc)
    try:
        ctx.register_skill(name="guide", path=SKILL_PATH,
                           description="Read the token usage report and advise on rules.")
    except Exception as exc:
        logger.warning("reduce-token-usage: skill not registered: %s", exc)
    if callable(getattr(ctx, "register_rpc", None)):
        try:
            rpc.register(ctx, _plugin.store, _plugin.events_dir, _plugin.profile)
        except Exception as exc:
            logger.warning("reduce-token-usage: RPC methods not registered: %s", exc)
