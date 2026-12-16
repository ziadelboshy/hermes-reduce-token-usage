"""Agent tools (toolset ``reduce_token_usage``): ``token_usage_report`` and ``token_usage_settings``.

Handlers are ``handler(args, **kwargs)`` and always return a JSON string. The settings tool is two-step:
``apply: false`` previews (current values, diff, errors; writes nothing), ``apply: true`` writes. Hermes'
own approval prompt for ``apply: true`` comes from the ``pre_tool_call`` hook (rtu/hooks.py), which records
the digest of the DIFF it showed (``store.approvals``, one pending approval per session). ``apply: true``
re-reads the settings under a write lock and writes only when its diff at that moment has the same digest
(one approval = one write); otherwise nothing is written (fail closed). The helpers below are shared with
the Desktop RPC handlers (rtu/rpc.py), whose ``settings.apply`` is a UI click and needs no prompt.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import analytics, events, settings

TOOLSET = "reduce_token_usage"
REPORT_TOOL = "token_usage_report"
SETTINGS_TOOL = "token_usage_settings"
MAX_DAYS = 90

REPORT_SCHEMA: dict[str, Any] = {
    "name": REPORT_TOOL,
    "description": ("Read-only token usage report from the Reduce Token Usage event log: per-rule net saving "
                    "(point and range, token-equivalents), weekly projection, biggest uncovered costs."),
    "parameters": {
        "type": "object",
        "properties": {
            "days": {"type": "integer", "minimum": 1, "maximum": MAX_DAYS, "description": "Window, default 14."},
            "detail": {"type": "string", "enum": ["summary", "full"], "description": "Default summary."},
        },
    },
}

SETTINGS_SCHEMA: dict[str, Any] = {
    "name": SETTINGS_TOOL,
    "description": ("Show or change Reduce Token Usage settings. apply=false previews, apply=true writes (the "
                    "user must agree first). Dotted keys, e.g. rules.big_read.mode = off, observe or enforce; "
                    "scope = profile (default) or shared (settings shared by every profile set to shared), "
                    "changed on its own."),
    "parameters": {
        "type": "object",
        "properties": {
            "changes": {"type": "object", "description": "Dotted keys or nested objects; empty to view."},
            "apply": {"type": "boolean", "description": "false = preview only, true = write."},
        },
        "required": ["apply"],
    },
}


# ---------------------------------------------------------------- shared helpers

def valid_days(value: Any, default: int = 14) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_DAYS:
        raise ValueError(f"days must be an integer from 1 to {MAX_DAYS}")
    return value


def load_report(store: settings.Store, events_dir: Path, days: int, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    since = analytics._iso(now - timedelta(days=days))
    rows = list(events.read_events(Path(events_dir), since=since))
    return analytics.build_report(rows, store.get(), days=days, now=now)


def preview_settings(store: settings.Store, changes: Any, structured: bool = False) -> dict:
    current = store.get()
    if changes is None or changes == {}:
        return {"ok": True, "settings": current, "diff": [], "errors": [], "applies_to": store.applies_to(current)}
    try:
        new, items, errors = store.plan(current, changes)
    except OSError as exc:
        return {"ok": False, "error": f"the settings file could not be read ({exc}); try again",
                "settings": current, "diff": [], "errors": []}
    diff = [settings.diff_line(*it) for it in items]
    applies_to = store.applies_to(new) if items and not errors else None
    out = {"ok": not errors, "settings": current, "new_settings": new, "diff": diff, "errors": errors,
           "applies_to": applies_to}
    if structured:  # Desktop: a value may itself contain " -> ", so the page never parses diff lines
        out["items"] = [{"key": p, "from": o, "to": n} for p, o, n in items]
    if items and not errors:
        # what the review shows; the Desktop apply sends it back and writes only if it still matches
        out["digest"] = store.digest(items, applies_to)
    return out


def apply_settings(store: settings.Store, changes: Any,
                   check: Optional[Callable[[list, Optional[list]], Optional[dict]]] = None) -> dict:
    """Read-modify-write under ``store.write_lock`` from a FRESH read (``load_for_write``: a read error
    refuses instead of writing over the file from a cached/default value). ``check(items, applies_to)`` may
    veto the write by returning an error dict (the agent tool uses it to require the approved diff and, for
    the shared file, the approved profile list)."""
    with store.write_lock:
        try:
            base = store.files_token()  # another process writing after this is caught by save()
            current = store.load_for_write()
            new, items, errors = store.plan(current, changes)
        except OSError as exc:
            return {"ok": False, "error": f"nothing written: the settings file could not be read ({exc}); try again",
                    "errors": [], "diff": []}
        diff = [settings.diff_line(*it) for it in items]
        if errors:
            return {"ok": False, "error": "nothing written: " + "; ".join(errors), "errors": errors, "diff": diff}
        if not diff:
            return {"ok": True, "written": False, "diff": [], "settings": current}
        applies_to = store.applies_to(new)
        if check is not None:
            veto = check(items, applies_to)
            if veto is not None:
                return {**veto, "diff": diff}
        try:
            written = store.save(new, base=base)
        except settings.StaleSettings as exc:
            return {"ok": False, "error": f"nothing written: {exc}; preview again", "errors": [], "diff": diff}
        return {"ok": True, "written": True, "diff": diff, "settings": written, "applies_to": applies_to}


def review_check(expect: Any, store: settings.Store) -> Callable[[list, Optional[list]], Optional[dict]]:
    """For the Desktop apply: write only the change set, profile list and target file the review showed (its
    digest), so a review made for one profile is never applied to another."""
    def check(items: list, applies_to: Optional[list]) -> Optional[dict]:
        if isinstance(expect, str) and expect == store.digest(items, applies_to):
            return None
        return {"ok": False, "errors": [], "error": ("nothing written: the settings (or the profiles sharing them) "
                                                     "changed since the review; review the change again")}
    return check


def _fmt(x: float) -> str:
    return f"{int(round(x)):,}"


def advice(rule: dict, days: int) -> str:
    """One deterministic line per rule, from the numbers only."""
    name, mode, n = rule["rule"], rule["mode"], rule["events"]
    wk, (lo, hi) = rule["weekly_projection"], rule["weekly_range"]
    neg = rule["net_negative_events"]
    if n == 0:
        return f"{name}: no events in the last {days} days; nothing to estimate yet."
    if name == "chat_length":
        sessions = "session" if n == 1 else "sessions"
        if wk > 0:
            tail = f"; restart not worth it in {neg}" if neg else ""
            return (f"chat_length: a fresh chat after the cutoff would save ~{_fmt(wk)} token-eq/week "
                    f"over {n} long {sessions}{tail}.")
        return f"chat_length: restart not worth it here (~{_fmt(wk)} token-eq/week over {n} {sessions})."
    if mode == "enforce":
        tail = f"net-negative in {neg} of {n} cases; {rule['followups']} follow-up calls charged."
        if wk > 0:
            return f"{name}: enforce saves ~{_fmt(wk)} token-eq/week; {tail}"
        return f"{name}: enforce costs ~{_fmt(-wk)} token-eq/week more than it saves; {tail} Consider observe."
    if lo > 0:
        return (f"{name}: enforce would save ~{_fmt(lo)} to {_fmt(hi)} token-eq/week; net-negative in {neg} of "
                f"{n} cases; positive even with the full follow-up penalty, so enforce is worth trying.")
    if hi > 0:
        return (f"{name}: enforce might save up to ~{_fmt(hi)} token-eq/week but turns negative with the full "
                f"follow-up penalty ({_fmt(lo)}); net-negative in {neg} of {n} cases. Keep observe.")
    return f"{name}: would not save tokens ({_fmt(wk)} token-eq/week); keep observe or turn it off."


def summarize_report(report: dict) -> dict:
    days = report["window"]["days"]
    rules = [{k: r[k] for k in ("rule", "mode", "events", "applied", "saved_eq", "saved_range",
                                "weekly_projection", "weekly_range", "net_negative_events")}
             | {"advice": advice(r, days)} for r in report["rules"]]
    uncovered = [t for t in report["breakdowns"]["by_tool"] if not t.get("covered_by")][:3]
    return {
        "ok": True,
        "window": report["window"],
        "totals": report["totals"],
        "base_context": report["base_context"],
        "rules": rules,
        "top_uncovered": [{k: t[k] for k in ("tool", "results", "chars", "est_tokens")} for t in uncovered],
        "chat_length": {k: report["chat_length"][k] for k in
                        ("sessions_over_warn", "sessions_over_cutoff", "subagent_sessions_over_warn", "saved_eq")},
        "legacy_rows": report["legacy"]["rows"],
        "units": ("token-eq = uncached input tokens; cache reads and writes weighted by the rates. Range = "
                  "saving with the full follow-up penalty, then with none."),
    }


# ---------------------------------------------------------------- tools

class Tools:
    def __init__(self, store: settings.Store, events_dir: Callable[[], Path]) -> None:
        self.store = store
        self.events_dir = events_dir

    def report(self, args: Any = None, **_: Any) -> str:
        try:
            args = args if isinstance(args, dict) else {}
            days = valid_days(args.get("days"))
            detail = args.get("detail", "summary")
            if detail not in ("summary", "full"):
                raise ValueError("detail must be summary or full")
            rep = load_report(self.store, self.events_dir(), days)
            if detail == "full":
                out = {"ok": True, **rep}
                out["advice"] = [advice(r, days) for r in rep["rules"]]
            else:
                out = summarize_report(rep)
            return json.dumps(out, ensure_ascii=False)
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)})

    def change_settings(self, args: Any = None, session_id: Any = None, **_: Any) -> str:
        try:
            if not isinstance(args, dict):
                raise ValueError("arguments must be an object with changes and apply")
            changes = settings.parse_changes(args.get("changes"))  # same normaliser as the approval hook
            if changes is not None and not isinstance(changes, dict):
                raise ValueError("changes must be an object")
            if settings.is_apply(args.get("apply")):
                out = self._apply_approved(changes, session_id)
            else:
                out = preview_settings(self.store, changes)
                out["note"] = "preview only, nothing written; call again with apply true after the user agrees"
            return json.dumps(out, ensure_ascii=False)
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)})


    def _apply_approved(self, changes: Any, session_id: Any) -> dict:
        def approved(items: list, applies_to: Optional[list]) -> Optional[dict]:
            if self.store.approvals.consume(session_id, self.store.digest(items, applies_to)):
                return None
            return {"ok": False, "errors": [],
                    "error": ("nothing written: this exact change was not approved in this session, or the settings "
                              "(or the profiles sharing them) changed since the prompt. Call again with apply true "
                              "so Hermes asks the user; do not alter the change in between.")}
        return apply_settings(self.store, changes, check=approved)


def register(ctx: Any, store: settings.Store, events_dir: Callable[[], Path]) -> Tools:
    tools = Tools(store, events_dir)
    ctx.register_tool(name=REPORT_TOOL, toolset=TOOLSET, schema=REPORT_SCHEMA, handler=tools.report,
                      description=REPORT_SCHEMA["description"])
    ctx.register_tool(name=SETTINGS_TOOL, toolset=TOOLSET, schema=SETTINGS_SCHEMA, handler=tools.change_settings,
                      description=SETTINGS_SCHEMA["description"])
    return tools
