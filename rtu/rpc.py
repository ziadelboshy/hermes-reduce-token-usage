"""Desktop RPC handlers, served as ``plugin.reduce-token-usage.<name>`` (``ctx.register_rpc``).

Every handler is ``handler(params, *, session_id=None, **kwargs)`` and returns a JSON-encodable dict.
Success results carry ``ok: true``; any error returns ``{"ok": false, "error": "<text>"}`` (never raises).

| method             | params                       | result keys (besides ok and profile)                        |
|--------------------|------------------------------|-------------------------------------------------------------|
| report             | {days?: int 1..90 = 14}      | the full analytics report: window, rates, totals,           |
|                    |                              | base_context, rules[], breakdowns, chat_length, legacy,     |
|                    |                              | daily[] (per UTC day, zero-filled, oldest first),           |
|                    |                              | plus advice[] (one line per rules[] entry, same order)      |
| settings.get       | {}                           | settings, defaults, problems[], scope (profile or shared),  |
|                    |                              | applies_to (profiles a save reaches; null = this profile    |
|                    |                              | only), shared_by (profiles set to shared; null = unknown or |
|                    |                              | not looked up: only read when this profile shares)          |
| settings.preview   | {changes: object}            | settings (current), new_settings, diff[], items[{key, from, |
|                    |                              | to}], errors[], applies_to, digest; ok false when errors is |
|                    |                              | not empty (nothing written). A scope switch lists every     |
|                    |                              | value it changes.                                           |
| settings.apply     | {changes: object,            | written (bool), diff[], settings (as written), applies_to;  |
|                    |  expect: preview's digest}   | on errors, or when the diff/profile list/target file no     |
|                    |                              | longer matches the preview: ok false, error, nothing written|
| events.summary     | {}                           | dir, files[{name, bytes}], total_bytes, rows, by_type{},    |
|                    |                              | legacy_rows, oldest_ts, newest_ts (null when empty)         |

Every method also takes an optional ``profile`` (the Desktop sends the profile its page shows; on Hermes with
several profiles the gateway routes the call to that profile's home) and answers with ``profile`` = the
profile that served it. A ``profile`` naming another profile than the serving one refuses the call.

``report.rules[]`` entries: rule, mode, events, applied, observed, followups, skipped_full_output,
tokens_removed, saved_eq, saved_range [low, high], weekly_projection, weekly_range [low, high],
net_negative_events. Sorted by weekly_projection, highest first. Units: token-equivalents.

``settings.apply`` writes without Hermes' approval prompt: the user clicked Apply in the Desktop review. It
writes only if the change set and the profiles it reaches still match that review (``expect`` = the preview's
digest). Changes use the same dotted keys as the agent tool (``{"rules.big_read.mode": "enforce"}`` or
nested objects).
"""

from __future__ import annotations

from collections import defaultdict
import math
from pathlib import Path
from typing import Any, Callable, Optional

from . import analytics, events, settings, tools

METHODS = ("report", "settings.get", "settings.preview", "settings.apply", "events.summary")


def _params(params: Any) -> dict:
    return params if isinstance(params, dict) else {}


class Rpc:
    def __init__(self, store: settings.Store, events_dir: Callable[[], Path],
                 profile: Optional[Callable[[], str]] = None) -> None:
        self.store = store
        self.events_dir = events_dir
        self._profile = profile

    def profile(self) -> str:
        """The profile this call is served for (the gateway runs the handler in the owning profile's home)."""
        try:
            return str(self._profile()) if self._profile is not None else ""
        except Exception:
            return ""

    def _check_profile(self, params: Any) -> str:
        """The served profile. A ``profile`` param (Desktop sends the profile the page shows; the gateway routes
        a host-scoped request to that profile) that names another profile refuses the call: nothing is read
        or written for the wrong profile."""
        served = self.profile()
        asked = _params(params).get("profile")
        if isinstance(asked, str) and asked and served and asked != served:
            raise ValueError(f"this request reached profile {served!r}, not {asked!r}; nothing was read or "
                             f"written. Reload the page.")
        return served

    def report(self, params: Any = None, **_: Any) -> dict:
        served = self._check_profile(params)
        days = tools.valid_days(_params(params).get("days"))
        rep = tools.load_report(self.store, self.events_dir(), days)
        return {"ok": True, **rep, "advice": [tools.advice(r, days) for r in rep["rules"]], "profile": served}

    def settings_get(self, params: Any = None, **_: Any) -> dict:
        served = self._check_profile(params)
        current = self.store.get()
        scope = current.get("scope", "profile")
        # other profiles' files are read only for a profile that opted in to sharing (a switch preview
        # lists them too); otherwise shared_by is null
        shared_by = self.store.sharers() if scope == "shared" else None
        return {"ok": True, "settings": current, "defaults": settings.defaults(),
                "problems": list(self.store.problems), "scope": scope,
                "applies_to": self.store.applies_to(current), "shared_by": shared_by,
                "profile": served}

    def settings_preview(self, params: Any = None, **_: Any) -> dict:
        served = self._check_profile(params)
        changes = _params(params).get("changes")
        if not isinstance(changes, dict) or not changes:
            raise ValueError("changes must be a non-empty object")
        return {**tools.preview_settings(self.store, changes, structured=True), "profile": served}

    def settings_apply(self, params: Any = None, **_: Any) -> dict:
        served = self._check_profile(params)
        changes = _params(params).get("changes")
        if not isinstance(changes, dict) or not changes:
            raise ValueError("changes must be a non-empty object")
        expect = _params(params).get("expect")
        if not isinstance(expect, str) or not expect:
            raise ValueError("expect (the digest from settings.preview) is required: preview first")
        return {**tools.apply_settings(self.store, changes, check=tools.review_check(expect, self.store)),
                "profile": served}

    def events_summary(self, params: Any = None, **_: Any) -> dict:
        served = self._check_profile(params)
        d = Path(self.events_dir())
        files = []
        for f in events.iter_files(d):
            try:
                files.append({"name": f.name, "bytes": f.stat().st_size})
            except OSError:
                continue
        by_type: dict[str, int] = defaultdict(int)
        legacy = rows = 0
        oldest = newest = None
        for row in events.read_events(d):
            rows += 1
            by_type[str(row.get("type"))] += 1
            if row.get("source") == analytics.LEGACY_SOURCE:
                legacy += 1
            ts = row.get("ts")
            if isinstance(ts, str) and ts:
                oldest = ts if oldest is None or ts < oldest else oldest
                newest = ts if newest is None or ts > newest else newest
        return {"ok": True, "dir": str(d), "files": files, "total_bytes": sum(f["bytes"] for f in files),
                "rows": rows, "by_type": dict(sorted(by_type.items())), "legacy_rows": legacy,
                "oldest_ts": oldest, "newest_ts": newest, "profile": served}

    def handlers(self) -> dict[str, Callable[..., dict]]:
        fns = {"report": self.report, "settings.get": self.settings_get,
               "settings.preview": self.settings_preview, "settings.apply": self.settings_apply,
               "events.summary": self.events_summary}
        return {name: _safe(fn) for name, fn in fns.items()}


def _finite(value: Any) -> Any:
    """Replace NaN/Infinity with None: the gateway rejects a whole RPC result that holds one
    (``json.dumps(..., allow_nan=False)`` in gateway/session_plugin_rpc.py)."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(v) for v in value]
    return value


def _safe(fn: Callable[..., dict]) -> Callable[..., dict]:
    def handler(params: Any = None, *, session_id: Any = None, **kwargs: Any) -> dict:
        try:
            return _finite(fn(params, session_id=session_id, **kwargs))
        except Exception as exc:
            return {"ok": False, "error": str(exc) or type(exc).__name__}
    handler.__name__ = f"rtu_rpc_{fn.__name__}"
    return handler


def register(ctx: Any, store: settings.Store, events_dir: Callable[[], Path],
             profile: Optional[Callable[[], str]] = None) -> Rpc:
    rpc = Rpc(store, events_dir, profile)
    for name, handler in rpc.handlers().items():
        ctx.register_rpc(name, handler)
    return rpc
