"""Report-time analytics over the event log (PLAN.md section 3 "Measurement"). Pure functions, no ctx.

Units are token-equivalents ("token-eq"): one uncached input token = 1.

Per API call:   P = input + cache_read + cache_write
                E = input + f_r * cache_read + f_w * cache_write          (f_r, f_w from settings.rates)
                w = E / P                                                   (0 when P = 0)

Per big_output / big_read rule event (call k = the call that asked for the tool):
    dT    = tokens_per_char * (orig_chars - after_chars)
            big_read: orig_chars is the file size, but Hermes returns at most READ_FILE_MAX_CHARS
            (read_file) / TERMINAL_MAX_CHARS (terminal cat). An observe row uses the chars of the
            matching tool_result row (same session + tool_call_id: the unmodified result); otherwise
            orig_chars is capped at the limit of the tool (tool_result's tool name, else read_file),
            and dT is never negative.
    later = api_call rows of the same session after the event (ordered by ts, then api_call_count), stopping
            at the first compaction row for that session (session_id or old_session_id) after the event.
            later[0] is call k+1, the first call that carries the tool result.
    phi   = f_w if later[0].cache_write > 0 else 1
    gross = dT * (phi + sum(w_c for c in later[1:]))
    No later call (session unknown or ended): saving 0 and penalty 0.
    enforce rows: penalty = followups * median(E of the session's calls), one charge per followup row whose
            ref_tool_call_id names the event; range = [point, point]. Rows with applied=false save nothing.
    observe rows: penalty = followup_rate * median(E of the session); point = gross - penalty;
            range = [gross - penalty, gross] (followup rate from the benchmark value down to 0).
    Negative savings are kept (never clamped).

Chat length (parent sessions only; subagents are never told to stop):
    B = median P of first calls, E_B = median E of first calls (sessions that are not compaction
    continuations and not subagents; all sessions as fallback). H = HANDOFF_TOKENS (3,000).
    k0 = the first call with message_count >= cutoff_messages (or the first call after a chat_length
    cutoff rule row). For calls c after k0 until the session ends or compacts:
        P_fresh_c = B + H + max(0, P_c - P_k0)
        saved = sum((P_c - P_fresh_c) * w_c) - (E_B + H * f_w)
    Sessions with no call after k0 ended anyway: counted as ``ended_at_cutoff``, saving 0.

Weekly projection = window saving * 7 / data_days, where data_days = days of live data in the window
(from the first non-legacy row to now), floored at 7 and capped at the window. A young log then gives the same
weekly figure for every window instead of shrinking as the window grows.
Rule rows with an empty session_id are joined to a session through their tool_call_id (CONTRACT section 4).
Rows with ``source == "cost-guard-v1"`` (migrated legacy rows) are reported under ``legacy`` only.

CLI (reproduces the report from the raw log):
    python -m rtu.analytics <events_dir> [--days N] [--now ISO] [--settings settings.json]
"""

from __future__ import annotations

import argparse
import bisect
import json
import re
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from . import events as _events
from . import settings as _settings

HANDOFF_TOKENS = 3000           # H: allowance for the resume line carried into a fresh chat
LEGACY_SOURCE = "cost-guard-v1"
COVERED_TOOLS = {"terminal": "big_output", "read_file": "big_read"}
SAVING_RULES = ("big_output", "big_read")
TOP_N = 10
# Hermes caps what a tool result can carry, so a big_read can never remove more than this many chars:
READ_FILE_MAX_CHARS = 100_000   # tools/file_tools.py _DEFAULT_MAX_READ_CHARS (graceful char budget)
TERMINAL_MAX_CHARS = 50_000     # tools/results.py DEFAULT_MAX_BYTES (= terminal_tool.MAX_OUTPUT_CHARS)
TOOL_RESULT_MAX_CHARS = {"read_file": READ_FILE_MAX_CHARS, "terminal": TERMINAL_MAX_CHARS}


# ---------------------------------------------------------------- small helpers

def _num(v: Any) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return 0.0
    return float(v)


def _r(x: float) -> float:
    return round(float(x), 2)


def parse_ts(ts: Any) -> Optional[datetime]:
    if not isinstance(ts, str) or not ts:
        return None
    s = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _median(values: list[float]) -> float:
    return float(statistics.median(values)) if values else 0.0


def call_pew(row: dict, f_r: float, f_w: float) -> tuple[float, float, float]:
    """(P, E, w) of one api_call row."""
    inp, cr, cw = _num(row.get("input")), _num(row.get("cache_read")), _num(row.get("cache_write"))
    p = inp + cr + cw
    e = inp + f_r * cr + f_w * cw
    return p, e, (e / p if p > 0 else 0.0)


def short_path(path: Any) -> str:
    """Parent folder + file name only (no full paths in the report)."""
    if not isinstance(path, str) or not path:
        return ""
    parts = [p for p in re.split(r"[\\/]+", path) if p]
    return "/".join(parts[-2:]) if parts else ""


def _sort_key(row: dict) -> tuple:
    return (str(row.get("ts", "")), _num(row.get("api_call_count")))


# ---------------------------------------------------------------- core

class _Ctx:
    """Indexes over the windowed rows."""

    def __init__(self, rows: list[dict], rates: dict) -> None:
        self.f_r = _num(rates.get("cache_read"))
        self.f_w = _num(rates.get("cache_write"))
        self.tau = _num(rates.get("tokens_per_char"))
        self.p = _num(rates.get("followup_rate"))
        self.calls: dict[str, list[dict]] = defaultdict(list)
        self.compactions: dict[str, list[str]] = defaultdict(list)
        self.continuations: set[str] = set()
        self.followups: dict[str, int] = defaultdict(int)
        self.tc_session: dict[str, str] = {}
        self.results: dict[tuple[str, str], dict] = {}
        for row in rows:
            t = row.get("type")
            sid = row.get("session_id") if isinstance(row.get("session_id"), str) else ""
            tcid = row.get("tool_call_id") if isinstance(row.get("tool_call_id"), str) else ""
            if tcid and sid and tcid not in self.tc_session:
                self.tc_session[tcid] = sid
            if t == "api_call" and sid:
                self.calls[sid].append(row)
            elif t == "tool_result" and sid and tcid:
                self.results.setdefault((sid, tcid), row)
            elif t == "compaction":
                old = row.get("old_session_id") if isinstance(row.get("old_session_id"), str) else ""
                for s in {sid, old} - {""}:
                    self.compactions[s].append(str(row.get("ts", "")))
                if sid and old and sid != old:  # in-place compaction fires with old_session_id ""
                    self.continuations.add(sid)
            elif t == "followup":
                ref = row.get("ref_tool_call_id")
                if isinstance(ref, str) and ref:
                    self.followups[ref] += 1
        for sid in self.calls:
            self.calls[sid].sort(key=_sort_key)
        self.pew: dict[int, tuple[float, float, float]] = {}
        all_e: list[float] = []
        self.session_med_e: dict[str, float] = {}
        for sid, cs in self.calls.items():
            es = []
            for c in cs:
                v = call_pew(c, self.f_r, self.f_w)
                self.pew[id(c)] = v
                es.append(v[1])
            all_e.extend(es)
            self.session_med_e[sid] = _median(es)
        self.global_med_e = _median(all_e)
        # per session: call timestamps (sorted with the calls), prefix sums of w, sorted compaction times
        self.call_ts: dict[str, list[str]] = {}
        self.w_prefix: dict[str, list[float]] = {}
        for sid, cs in self.calls.items():
            self.call_ts[sid] = [str(c.get("ts", "")) for c in cs]
            acc, pre = 0.0, [0.0]
            for c in cs:
                acc += self.pew[id(c)][2]
                pre.append(acc)
            self.w_prefix[sid] = pre
        for sid in self.compactions:
            self.compactions[sid].sort()

    def session_of(self, row: dict) -> str:
        sid = row.get("session_id") if isinstance(row.get("session_id"), str) else ""
        if sid:
            return sid
        tcid = row.get("tool_call_id") if isinstance(row.get("tool_call_id"), str) else ""
        return self.tc_session.get(tcid, "") if tcid else ""

    def med_e(self, sid: str) -> float:
        return self.session_med_e.get(sid, self.global_med_e) if sid else self.global_med_e

    def later_span(self, sid: str, ts: str) -> tuple[int, int]:
        """[i, j) indexes into ``calls[sid]``: calls strictly after ``ts``, stopping at the first compaction
        after ``ts``. O(log n) with bisect over the sorted call and compaction timestamps."""
        cts = self.call_ts.get(sid)
        if not cts:
            return 0, 0
        i = bisect.bisect_right(cts, ts)
        comps = self.compactions.get(sid) or []
        k = bisect.bisect_right(comps, ts)
        j = bisect.bisect_left(cts, comps[k], i) if k < len(comps) else len(cts)
        return i, max(i, j)

    def later_calls(self, sid: str, ts: str) -> list[dict]:
        """Calls of ``sid`` strictly after ``ts``, stopping at the first compaction after ``ts``."""
        i, j = self.later_span(sid, ts)
        return self.calls[sid][i:j] if j > i else []

    def removed_chars(self, row: dict, sid: str) -> float:
        """orig_chars - after_chars of a rule row; big_read bounded by what Hermes really returned."""
        orig, after = _num(row.get("orig_chars")), row.get("after_chars")
        after_v = _num(after) if after is not None else orig
        if row.get("rule") != "big_read":
            return orig - after_v
        tcid = row.get("tool_call_id") if isinstance(row.get("tool_call_id"), str) else ""
        res = self.results.get((sid, tcid)) if sid and tcid else None
        if res is not None and row.get("mode") == "observe":
            real = _num(res.get("chars"))  # observe leaves the result untouched: this is what was sent
        else:
            tool = res.get("tool") if res is not None else None
            real = min(orig, TOOL_RESULT_MAX_CHARS.get(tool, READ_FILE_MAX_CHARS))
        return max(0.0, real - after_v)


def event_saving(row: dict, cx: _Ctx) -> dict[str, Any]:
    """Saving of one big_output/big_read rule row: {dT, gross, penalty, point, low, high, counted}."""
    mode = row.get("mode")
    sid = cx.session_of(row)
    d_t = cx.tau * cx.removed_chars(row, sid)
    out = {"dT": d_t, "gross": 0.0, "penalty": 0.0, "point": 0.0, "low": 0.0, "high": 0.0, "counted": False}
    if mode == "enforce" and row.get("applied") is not True:
        return out  # enforce row that did not take effect: nothing saved, nothing charged
    if mode not in ("enforce", "observe"):
        return out
    i, j = cx.later_span(sid, str(row.get("ts", ""))) if sid else (0, 0)
    if j <= i:
        # Unknown session, or the session ended before the output reached a model: nothing to save and
        # no follow-up possible.
        out["counted"] = True
        return out
    first = cx.calls[sid][i]
    pre = cx.w_prefix[sid]
    phi = cx.f_w if _num(first.get("cache_write")) > 0 else 1.0
    gross = d_t * (phi + (pre[j] - pre[i + 1]))
    med = cx.med_e(sid)
    if mode == "enforce":
        n = cx.followups.get(row.get("tool_call_id") or "", 0) if row.get("tool_call_id") else 0
        pen = n * med
        point = gross - pen
        low, high = point, point
    else:
        pen = cx.p * med
        point = gross - pen
        low, high = point, gross
    out.update(gross=gross, penalty=pen, point=point, low=low, high=high, counted=True)
    return out


def _chat_length(cx: _Ctx, rows: list[dict], cfg: dict) -> tuple[dict, list[dict]]:
    """(chat_length section, per-session results)."""
    firsts = []
    for sid, cs in cx.calls.items():
        child = any(c.get("is_child") is True for c in cs)
        firsts.append((sid, child, cx.pew[id(cs[0])]))
    pool = [f for f in firsts if not f[1] and f[0] not in cx.continuations] or firsts
    b = _median([f[2][0] for f in pool])
    e_b = _median([f[2][1] for f in pool])
    warn, cutoff = int(_num(cfg.get("warn_messages"))), int(_num(cfg.get("cutoff_messages")))
    s_warn = int(_num(cfg.get("subagent_warn_messages")))
    cutoff_rows: dict[str, str] = {}
    applied = 0
    for r in rows:
        if r.get("type") == "rule_event" and r.get("rule") == "chat_length":
            if r.get("applied") is True:
                applied += 1
            if r.get("level") == "cutoff":
                sid = cx.session_of(r)
                ts = str(r.get("ts", ""))
                if sid and (sid not in cutoff_rows or ts < cutoff_rows[sid]):
                    cutoff_rows[sid] = ts
    restart_cost = e_b + HANDOFF_TOKENS * cx.f_w
    over_warn = over_cutoff = child_over_warn = ended = 0
    per_session: list[dict] = []
    for sid, cs in cx.calls.items():
        child = any(c.get("is_child") is True for c in cs)
        max_msgs = max((int(_num(c.get("message_count"))) for c in cs), default=0)
        if child:
            child_over_warn += int(max_msgs >= s_warn)
            continue
        over_warn += int(max_msgs >= warn)
        k0 = next((i for i, c in enumerate(cs) if _num(c.get("message_count")) >= cutoff), None)
        if k0 is None and sid in cutoff_rows:
            k0 = next((i for i, c in enumerate(cs) if str(c.get("ts", "")) >= cutoff_rows[sid]), None)
        if k0 is None:
            continue
        over_cutoff += 1
        later = cx.later_calls(sid, str(cs[k0].get("ts", "")))
        if not later:
            ended += 1
            continue
        p_k0 = cx.pew[id(cs[k0])][0]
        gross = 0.0
        for c in later:
            p_c, _e, w_c = cx.pew[id(c)]
            p_fresh = b + HANDOFF_TOKENS + max(0.0, p_c - p_k0)
            gross += (p_c - p_fresh) * w_c
        per_session.append({"session_id": sid, "calls_after_cutoff": len(later), "saved_eq": gross - restart_cost})
    total = sum(s["saved_eq"] for s in per_session)
    section = {
        "warn_messages": warn, "cutoff_messages": cutoff, "handoff_tokens": HANDOFF_TOKENS,
        "base_prompt_tokens": _r(b), "restart_cost_eq": _r(restart_cost),
        "sessions_over_warn": over_warn, "sessions_over_cutoff": over_cutoff,
        "subagent_sessions_over_warn": child_over_warn, "ended_at_cutoff": ended,
        "applied_notes": applied, "saved_eq": _r(total),
        "net_negative_sessions": sum(1 for s in per_session if s["saved_eq"] < 0),
        "sessions": [dict(s, saved_eq=_r(s["saved_eq"])) for s in
                     sorted(per_session, key=lambda s: -s["saved_eq"])[:TOP_N]],
    }
    return section, per_session


def build_report(rows: Iterable[dict], settings: Optional[dict] = None, *, days: int = 14,
                 now: Any = None) -> dict[str, Any]:
    """The full report dict (JSON-encodable). ``now`` = datetime or ISO string (default: current time)."""
    cfg = settings if isinstance(settings, dict) else _settings.defaults()
    rates = {**_settings.DEFAULTS["rates"], **(cfg.get("rates") or {})}
    rule_cfg = {**_settings.DEFAULTS["rules"], **(cfg.get("rules") or {})}
    days = max(1, int(days))
    if now is None:
        now_dt = datetime.now(timezone.utc)
    elif isinstance(now, datetime):
        now_dt = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    else:
        now_dt = parse_ts(str(now)) or datetime.now(timezone.utc)
    start = now_dt - timedelta(days=days)
    lo, hi = _iso(start), _iso(now_dt)

    windowed: list[dict] = []
    legacy: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        ts = parse_ts(row.get("ts"))
        if ts is None or ts < start or ts > now_dt:
            continue
        (legacy if row.get("source") == LEGACY_SOURCE else windowed).append(row)
    windowed.sort(key=_sort_key)
    cx = _Ctx(windowed, rates)

    # totals + sessions
    sess = []
    tot_p = tot_e = 0.0
    n_calls = 0
    for sid, cs in cx.calls.items():
        p = sum(cx.pew[id(c)][0] for c in cs)
        e = sum(cx.pew[id(c)][1] for c in cs)
        tot_p, tot_e, n_calls = tot_p + p, tot_e + e, n_calls + len(cs)
        sess.append({"session_id": sid, "calls": len(cs), "prompt_tokens": p, "token_eq": e,
                     "is_child": any(c.get("is_child") is True for c in cs),
                     "max_messages": max((int(_num(c.get("message_count"))) for c in cs), default=0)})
    firsts = [(sid, cx.pew[id(cs[0])]) for sid, cs in cx.calls.items()]

    # saving rules
    rule_rows: dict[str, list[tuple[dict, dict]]] = {r: [] for r in SAVING_RULES}
    skipped: dict[str, int] = defaultdict(int)
    for row in windowed:
        if row.get("type") != "rule_event" or row.get("rule") not in SAVING_RULES:
            continue
        if row.get("action") == "skipped_full_output":
            skipped[row["rule"]] += 1
            continue
        rule_rows[row["rule"]].append((row, event_saving(row, cx)))
    stamps = [t for t in (parse_ts(r.get("ts")) for r in windowed) if t is not None]
    first = min(stamps) if stamps else None
    data_days = min(float(days), max(7.0, (now_dt - first).total_seconds() / 86400.0)) if first else float(days)
    scale = 7.0 / data_days
    rules_out = []
    for rule in SAVING_RULES:
        items = rule_rows[rule]
        point = sum(s["point"] for _, s in items)
        low = sum(s["low"] for _, s in items)
        high = sum(s["high"] for _, s in items)
        rules_out.append({
            "rule": rule, "mode": (rule_cfg.get(rule) or {}).get("mode", "observe"),
            "events": len(items), "applied": sum(1 for r, _ in items if r.get("applied") is True),
            "observed": sum(1 for r, _ in items if r.get("mode") == "observe"),
            "followups": sum(cx.followups.get(r.get("tool_call_id") or "", 0) for r, _ in items
                             if r.get("tool_call_id")),
            "skipped_full_output": skipped.get(rule, 0),
            "tokens_removed": _r(sum(s["dT"] for _, s in items)),
            "saved_eq": _r(point), "saved_range": [_r(low), _r(high)],
            "weekly_projection": _r(point * scale), "weekly_range": [_r(low * scale), _r(high * scale)],
            "net_negative_events": sum(1 for _, s in items if s["counted"] and s["point"] < 0),
        })
    chat, _per = _chat_length(cx, windowed, rule_cfg.get("chat_length") or {})
    c_saved = chat["saved_eq"]
    rules_out.append({
        "rule": "chat_length", "mode": (rule_cfg.get("chat_length") or {}).get("mode", "observe"),
        "events": chat["sessions_over_cutoff"], "applied": chat["applied_notes"], "observed": 0,
        "followups": 0, "skipped_full_output": 0, "tokens_removed": 0.0,
        "saved_eq": c_saved, "saved_range": [c_saved, c_saved],
        "weekly_projection": _r(c_saved * scale), "weekly_range": [_r(c_saved * scale), _r(c_saved * scale)],
        "net_negative_events": chat["net_negative_sessions"],
    })
    rules_out.sort(key=lambda r: (-r["weekly_projection"], r["rule"]))

    # breakdowns
    by_tool: dict[str, dict] = {}
    for row in windowed:
        if row.get("type") != "tool_result":
            continue
        tool = row.get("tool") if isinstance(row.get("tool"), str) and row.get("tool") else "?"
        b = by_tool.setdefault(tool, {"tool": tool, "results": 0, "chars": 0, "lines": 0,
                                      "covered_by": COVERED_TOOLS.get(tool)})
        b["results"] += 1
        b["chars"] += int(_num(row.get("chars")))
        b["lines"] += int(_num(row.get("lines")))
    tool_list = sorted(by_tool.values(), key=lambda b: (-b["chars"], b["tool"]))
    for b in tool_list:
        b["est_tokens"] = _r(b["chars"] * cx.tau)
    fam: dict[str, dict] = {}
    paths: dict[str, dict] = {}
    for row, s in rule_rows["big_output"]:
        f = row.get("cmd_family") if isinstance(row.get("cmd_family"), str) and row.get("cmd_family") else "?"
        d = fam.setdefault(f, {"cmd_family": f, "events": 0, "orig_chars": 0, "after_chars": 0, "saved_eq": 0.0})
        d["events"] += 1
        d["orig_chars"] += int(_num(row.get("orig_chars")))
        d["after_chars"] += int(_num(row.get("after_chars")))
        d["saved_eq"] += s["point"]
    for row, s in rule_rows["big_read"]:
        p = short_path(row.get("path")) or "?"
        d = paths.setdefault(p, {"path": p, "events": 0, "orig_chars": 0, "saved_eq": 0.0})
        d["events"] += 1
        d["orig_chars"] += int(_num(row.get("orig_chars")))
        d["saved_eq"] += s["point"]
    for d in list(fam.values()) + list(paths.values()):
        d["saved_eq"] = _r(d["saved_eq"])
    top_sessions = sorted(sess, key=lambda s: (-s["token_eq"], s["session_id"]))[:TOP_N]
    for s in top_sessions:
        s["prompt_tokens"], s["token_eq"] = _r(s["prompt_tokens"]), _r(s["token_eq"])

    # legacy (never mixed into savings)
    leg_types: dict[str, int] = defaultdict(int)
    leg_rules: dict[str, int] = defaultdict(int)
    leg_removed = 0.0
    for row in legacy:
        leg_types[str(row.get("type"))] += 1
        if row.get("type") == "rule_event":
            leg_rules[str(row.get("rule"))] += 1
            if row.get("after_chars") is not None:
                leg_removed += cx.tau * max(0.0, _num(row.get("orig_chars")) - _num(row.get("after_chars")))

    return {
        "window": {"from": lo, "to": hi, "days": days, "rows": len(windowed), "data_days": _r(data_days)},
        "rates": {k: rates[k] for k in ("cache_read", "cache_write", "tokens_per_char", "followup_rate")},
        "totals": {"api_calls": n_calls, "prompt_tokens": _r(tot_p), "token_eq": _r(tot_e),
                   "sessions": len(cx.calls), "child_sessions": sum(1 for s in sess if s["is_child"])},
        "base_context": {"median_first_call_prompt_tokens": _r(_median([f[1][0] for f in firsts])),
                         "median_first_call_token_eq": _r(_median([f[1][1] for f in firsts])),
                         "sessions": len(firsts)},
        "rules": rules_out,
        "breakdowns": {
            "by_tool": tool_list,
            "big_output_by_cmd_family": sorted(fam.values(), key=lambda d: (-d["orig_chars"], d["cmd_family"])),
            "big_read_top_paths": sorted(paths.values(), key=lambda d: (-d["orig_chars"], d["path"]))[:TOP_N],
            "top_sessions": top_sessions,
        },
        "chat_length": chat,
        "legacy": {"source": LEGACY_SOURCE, "rows": len(legacy), "by_type": dict(sorted(leg_types.items())),
                   "rule_events_by_rule": dict(sorted(leg_rules.items())),
                   "est_tokens_removed": _r(leg_removed),
                   "note": "legacy estimate from migrated rows; not part of any saving above"},
        "daily": _daily(cx, windowed, legacy, start, now_dt),
    }


def _daily(cx: _Ctx, windowed: list[dict], legacy: list[dict], start: datetime, end: datetime) -> list[dict]:
    """One entry per UTC calendar day the window touches (oldest first, zero-filled): token_eq and api_calls
    from the same calls as ``totals``, live rule events, and legacy (migrated) rule events kept apart."""
    first, last = start.astimezone(timezone.utc).date(), end.astimezone(timezone.utc).date()
    out: dict[str, dict] = {}
    d = first
    while d <= last:
        key = d.isoformat()
        out[key] = {"date": key, "token_eq": 0.0, "api_calls": 0, "rule_events": 0, "legacy_events": 0}
        d += timedelta(days=1)

    def day_of(row: dict) -> Optional[dict]:
        t = parse_ts(row.get("ts"))
        return out.get(t.astimezone(timezone.utc).date().isoformat()) if t else None

    for cs in cx.calls.values():
        for c in cs:
            b = day_of(c)
            if b is not None:
                b["token_eq"] += cx.pew[id(c)][1]
                b["api_calls"] += 1
    for rows, field in ((windowed, "rule_events"), (legacy, "legacy_events")):
        for row in rows:
            if row.get("type") == "rule_event":
                b = day_of(row)
                if b is not None:
                    b[field] += 1
    for b in out.values():
        b["token_eq"] = _r(b["token_eq"])
    return list(out.values())


# ---------------------------------------------------------------- CLI

def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m rtu.analytics",
                                 description="Print the reduce-token-usage report JSON from a raw event log.")
    ap.add_argument("events_dir")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--now", default=None, help="report end time, ISO 8601 (default: now)")
    ap.add_argument("--settings", default=None, help="settings.json to read rates/thresholds from")
    a = ap.parse_args(argv)
    cfg = _settings.defaults()
    if a.settings:
        try:
            cfg, _ = _settings.normalize(json.loads(Path(a.settings).read_text(encoding="utf-8-sig")))
        except (OSError, ValueError) as exc:
            print(f"cannot read settings: {exc}", file=sys.stderr)
            return 2
    rows = list(_events.read_events(Path(a.events_dir)))
    report = build_report(rows, cfg, days=a.days, now=a.now)
    print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
