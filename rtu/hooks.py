"""Hook callbacks: the glue between Hermes' ``ctx``, the pure rules, settings and the event log.

Every public callback is wrapped by :func:`safe` in ``callbacks()``: it never raises and returns None on
any error (``pre_tool_call`` fails CLOSED in Hermes, so a bug here must not block tools). Malformed
kwargs are type-checked and ignored silently (no log line, no event row).

Only public Hermes names are imported, lazily: ``hermes_constants``, ``plugins.plugin_storage``,
``hermes_cli.plugin_session:in_delegated_child``, ``hermes_cli.config:load_config_readonly`` (terminal
backend), ``utils:atomic_json_write`` (in settings.py).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import stat as _stat
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Optional

from . import events, rules, settings

logger = logging.getLogger(__name__)

SETTINGS_TOOL = "token_usage_settings"
APPROVAL_RULE_KEY = "reduce-token-usage-settings"
SHARED_RULE_KEY_PREFIX = "reduce-token-usage-shared:"  # + digest: scope switches and writes reaching others
HOOK_NAMES = ("pre_tool_call", "transform_tool_result", "transform_terminal_output", "pre_llm_call",
              "post_api_request", "post_compaction")
PENDING_TTL_S = 600.0
_CAP = 2000          # bound for every in-memory map
_WATCH_CAP = 300     # follow-up watch list
FOLLOWUP_TTL_S = 1800.0                     # a follow-up must come within 30 min, same session
FOLLOWUP_TOOLS = frozenset({"read_file", "search_files", "terminal"})  # no aliases in Hermes v1.0.0
COUNT_BUDGET_S = 1.0                        # line counting in pre_tool_call gives up after this
SPILL_MAX_AGE_S = 24 * 3600.0               # own spill files older than this are deleted
SPILL_MAX_BYTES = 200 * 1024 * 1024         # and the spill dir is kept under this (oldest first)
APPROVAL_MAX_CHARS = 300   # the classic CLI approval panel shows ~9 description rows; keep every change visible
APPROVAL_MAX_ITEMS = 4
APPLIES_MAX_CHARS = 100    # profile names in a shared-settings prompt, before "+N more"
_FIRST_KEYS = ("mode", "subagent_mode", "enforce_action")  # shown first in the approval prompt
_CD_RE = re.compile(r"(?:^|[\s;&|(])(?:cd|pushd|popd)(?:$|[\s;&|)])")


class _LRU(OrderedDict):
    def __init__(self, cap: int = _CAP) -> None:
        super().__init__()
        self.cap = cap

    def put(self, key: Any, value: Any) -> None:
        self[key] = value
        self.move_to_end(key)
        while len(self) > self.cap:
            self.popitem(last=False)


def _str(v: Any) -> str:
    return v if isinstance(v, str) else ""


def _nonneg_int(v: Any) -> int:
    if isinstance(v, bool):
        return 0
    if isinstance(v, int):
        return max(0, v)
    if isinstance(v, float) and v == v:
        return max(0, int(v))
    return 0


def _opt_int(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _is_network_path(p: str) -> bool:
    """UNC / network paths (``\\\\server\\share``, ``//server/share``) and, on Windows, mapped network drives
    (``Z:`` = ``DRIVE_REMOTE``): a stat or read there can block past the 30 s ``pre_tool_call`` timeout (which
    fails closed), so they are never touched."""
    s = p.strip()
    if s.startswith("\\\\") or s.startswith("//") or s.startswith("\\/") or s.startswith("/\\"):
        return True
    return _is_remote_drive(s)


_DRIVE_CACHE: dict[str, tuple[float, bool]] = {}
_DRIVE_TTL_S = 60.0


def _is_remote_drive(p: str) -> bool:
    """True for a path on a Windows mapped network drive. ``GetDriveTypeW`` reads the local drive table (no
    network round trip); answers are kept for a minute per letter."""
    if os.name != "nt" or len(p) < 2 or p[1] != ":" or not p[0].isalpha():
        return False
    letter = p[0].upper()
    now = time.monotonic()
    hit = _DRIVE_CACHE.get(letter)
    if hit and now - hit[0] < _DRIVE_TTL_S:
        return hit[1]
    try:
        import ctypes
        remote = ctypes.windll.kernel32.GetDriveTypeW(f"{letter}:\\") == 4  # DRIVE_REMOTE
    except Exception:
        remote = False
    _DRIVE_CACHE[letter] = (now, remote)
    return remote


def _files_on_this_host() -> bool:
    """True when file tools and the terminal run on this machine (terminal backend ``local``, the default). On
    docker/ssh/modal/... backends a path names a file in that environment, and a stat here would measure (or
    clamp) a different file, so big_read stays out. Read from this profile's config (public
    ``hermes_cli.config.load_config_readonly``, cached by Hermes); any error = not on this host (do nothing)."""
    try:
        from hermes_cli.config import load_config_readonly
    except ImportError:
        return True  # not inside Hermes (unit tests): nothing to tell
    try:
        term = load_config_readonly().get("terminal")
        backend = term.get("backend") if isinstance(term, dict) else None
    except Exception:
        return False
    return backend in (None, "", "local")


def _j(v: Any) -> str:
    """ASCII-only JSON, so lookalike quotes or invisible characters in a value are shown escaped."""
    return json.dumps(v, ensure_ascii=True)


def _plain(name: Any) -> str:
    """A profile name for the prompt with every non-printable or non-ASCII character escaped (``\\u202e``),
    like values, so a bidi override in a name can never reorder the text the user approves."""
    s = str(name)
    return "".join(c if " " <= c <= "~" else c.encode("unicode_escape").decode("ascii") for c in s)


def _change_text(path: str, old: Any, new: Any) -> str:
    """One change, shown in full. Lists show what is added and removed (every item), or the full new list
    when only the order changes."""
    if isinstance(old, list) and isinstance(new, list):
        added = [x for x in new if x not in old]
        removed = [x for x in old if x not in new]
        if not added and not removed:
            return f"{path}: reorder to {_j(new)}"
        parts = ([f"add {_j(added)}"] if added else []) + ([f"remove {_j(removed)}"] if removed else [])
        return f"{path}: " + ", ".join(parts)
    return f"{path}: {_j(old)} -> {_j(new)}"


def _cut(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 3] + "..."


def approval_text(items: list[tuple[str, Any, Any]], applies_to: Optional[list[str]] = None) -> str:
    """The prompt text: the change count first, then (shared settings only) the profiles it applies to, then
    every change in full (mode-like keys first, ASCII-escaped). Never truncated: :func:`approval_directive`
    blocks anything too long to show."""
    ordered = sorted(items, key=lambda it: 0 if it[0] == "scope" or it[0].rsplit(".", 1)[-1] in _FIRST_KEYS else 1)
    n = len(ordered)
    body = "; ".join(_change_text(*it) for it in ordered)
    return f"Reduce Token Usage wants {n} settings change{'s' if n != 1 else ''}{applies_text(applies_to)}: {body}"


def applies_text(applies_to: Optional[list[str]]) -> str:
    """`` (shared settings, applies to 3 profiles: a, b, c)``; empty for this profile's own settings. Names are
    listed until APPLIES_MAX_CHARS, then ``+N more`` (the count is always shown)."""
    if applies_to is None:
        return ""
    if list(applies_to) == [settings.UNKNOWN_SHARERS]:
        return f" (shared settings, applies to {settings.UNKNOWN_SHARERS})"
    names = [_plain(n) for n in applies_to]
    shown: list[str] = []
    for i, name in enumerate(names):
        rest = len(names) - i - 1
        tail = f", +{rest} more" if rest else ""
        if shown and len(", ".join(shown + [name])) + len(tail) > APPLIES_MAX_CHARS:
            break
        shown.append(name)
    more = len(names) - len(shown)
    listed = ", ".join(shown) + (f", +{more} more" if more else "")
    count = f"{len(names)} profile{'s' if len(names) != 1 else ''}"
    return f" (shared settings, applies to {count}: {listed})"


def approval_directive(items: list[tuple[str, Any, Any]], errors: list[str],
                       applies_to: Optional[list[str]] = None) -> Optional[dict[str, Any]]:
    """approve (with the full description), block (errors: the tool would write nothing; or too long to show
    in one prompt), or None (nothing would change: no prompt needed)."""
    if errors:
        msg = ("Reduce Token Usage: nothing to approve, the settings tool would refuse this change: "
               + "; ".join(errors) + ". Preview with apply false and fix the keys first.")
        return {"action": "block", "message": _cut(msg, 1500)}
    if not items:
        return None
    if applies_to is not None and list(applies_to) == [settings.UNKNOWN_SHARERS]:
        return {"action": "block", "message": (
            "Reduce Token Usage: this writes the shared settings, but the profiles sharing them cannot be listed, "
            "so nothing was asked or written. Ask the user to make the change on the plugin's settings page.")}
    msg = approval_text(items, applies_to)
    limit = APPROVAL_MAX_CHARS + len(applies_text(applies_to))
    if len(items) > APPROVAL_MAX_ITEMS or len(msg) > limit:
        if items[0][0] == "scope":
            return {"action": "block", "message": (
                f"Reduce Token Usage: switching scope here also changes {len(items) - 1} effective values, too many "
                f"to show in full in one approval prompt, so nothing was asked or written. Ask the user to switch "
                f"on the plugin's settings page, which lists every value that changes.")}
        return {"action": "block", "message": (
            f"Reduce Token Usage: this settings change ({len(items)} keys, {len(msg)} chars) is too long to show "
            f"in full in one approval prompt, so nothing was asked or written. Split it into smaller calls (at "
            f"most {APPROVAL_MAX_ITEMS} keys and {APPROVAL_MAX_CHARS} chars each, mode changes in their own "
            f"call); for long lists, ask the user to edit them on the plugin's settings page.")}
    return approve_directive(msg)


def approve_directive(message: str, rule_key: str = APPROVAL_RULE_KEY) -> dict[str, Any]:
    return {"action": "approve", "message": message, "rule_key": rule_key or APPROVAL_RULE_KEY}


def rule_key_for(items: list[tuple[str, Any, Any]], applies_to: Optional[list[str]], digest: str) -> str:
    """The Hermes approval ``rule_key`` (the grain of "session"/"always"). Plain changes to this profile's
    own file share :data:`APPROVAL_RULE_KEY`; a scope switch or any write that reaches other profiles gets a
    key of its own (the approved digest), so an earlier "always" never covers it without a prompt. Never
    empty: Hermes would fall back to the tool name (hermes_cli/plugins.py ``request_tool_approval``)."""
    if applies_to is not None or any(it[0] == "scope" for it in items):
        return f"{SHARED_RULE_KEY_PREFIX}{digest[:16]}"
    return APPROVAL_RULE_KEY


class Plugin:
    """All hook state. One instance per loaded plugin (``register``); tests build their own."""

    def __init__(self, ctx: Any = None, *, settings_path: Any = None, events_dir: Any = None,
                 spill_dir: Any = None, profile: Optional[str] = None,
                 in_child: Optional[Callable[[], bool]] = None, clock: Callable[[], float] = time.monotonic,
                 on_host: Optional[Callable[[], bool]] = None) -> None:
        self.ctx = ctx
        self._on_host = on_host
        self.store = settings.Store(settings_path)
        self._events_dir = events_dir
        self._spill_dir = spill_dir
        self._profile = profile
        self._in_child_fn = in_child
        self._clock = clock
        self._lock = threading.RLock()
        self._sessions = _LRU()        # tool_call_id -> session_id (from pre_tool_call)
        self._read_hits = _LRU()       # tool_call_id hit by big_read (dedupe with big_output)
        self._pending_out = _LRU()     # tool_call_id -> big_output rule_event awaiting the final result
        self._pending_read = _LRU()    # tool_call_id -> big_read clamp awaiting the final result
        self._chat_done = _LRU()       # session_id -> set(levels) (shared by the pre_llm_call and in-turn paths)
        self._chat_pending = _LRU()    # session_id -> enforce note waiting for the next tool result
        self._msg_count = _LRU()       # session_id -> message_count of the last post_api_request
        self._children = _LRU()        # session_ids known to be subagents
        self._last_prompt = _LRU()     # session_id -> last prompt tokens
        self._cd_sessions = _LRU()     # session_ids whose terminal ran cd/pushd/popd (shell cwd unknown)
        self._line_cache = _LRU(500)   # path -> (mtime_ns, size, lines)
        self._watch: list[dict[str, Any]] = []  # enforce follow-up needles

    # ------------------------------------------------------------ environment

    def _cfg(self) -> dict[str, Any]:
        return self.store.get()

    def events_dir(self) -> Path:
        src = self._events_dir
        if src is None:
            return events.default_dir()
        return Path(src()) if callable(src) else Path(src)

    def spill_dir(self) -> Path:
        src = self._spill_dir
        if src is None:
            from hermes_constants import get_hermes_home
            return Path(get_hermes_home()) / "cache" / "scratch" / settings.PLUGIN_NAME
        return Path(src()) if callable(src) else Path(src)

    def profile(self) -> str:
        if self._profile is not None:
            return self._profile
        try:
            from hermes_constants import get_hermes_home
            home, root = Path(get_hermes_home()), settings._root()  # root resolved with home= (per-home memo)
            return "default" if os.path.normcase(str(home)) == os.path.normcase(str(root)) else home.name
        except Exception:
            return "default"

    def _in_child(self) -> bool:
        try:
            if self._in_child_fn is not None:
                return bool(self._in_child_fn())
            from hermes_cli.plugin_session import in_delegated_child
            return bool(in_delegated_child())
        except Exception:
            return False

    def _cwd(self) -> Optional[str]:
        try:
            fn = getattr(self.ctx, "session_cwd", None)
            cwd = fn() if callable(fn) else None
            return cwd if isinstance(cwd, str) and cwd else None
        except Exception:
            return None

    def log(self, row_type: str, **fields: Any) -> None:
        cfg = self._cfg()["events"]
        row = events.build_row(row_type, fields, profile=self.profile())
        if row is not None:
            events.append(self.events_dir(), row, max_file_bytes=int(cfg["max_file_bytes"]),
                          keep_files=int(cfg["keep_files"]))

    # ------------------------------------------------------------ helpers

    def count_lines(self, path: str, st: os.stat_result) -> Optional[int]:
        key = (st.st_mtime_ns, st.st_size)
        with self._lock:
            hit = self._line_cache.get(path)
        if hit and hit[0] == key:
            return hit[1]
        n, last = 0, b""
        deadline = time.monotonic() + COUNT_BUDGET_S  # pre_tool_call has a 30 s hook timeout (fails closed)
        try:
            with open(path, "rb") as fh:
                while True:
                    chunk = fh.read(1 << 20)
                    if not chunk:
                        break
                    n += chunk.count(b"\n")
                    last = chunk[-1:]
                    if time.monotonic() > deadline:
                        return None  # too slow to count: treated like a file too big to count, not cached
        except OSError:
            return None
        if st.st_size and last != b"\n":
            n += 1
        with self._lock:
            self._line_cache.put(path, (key, n))
        return n

    def _resolve(self, raw: str, cwd: Optional[str]) -> Optional[str]:
        raw = raw.strip()
        if raw.startswith("~"):
            raw = os.path.expanduser(raw)
        return rules.resolve_path(raw, cwd)

    def _watch_add(self, needle: str, rule: str, ref: str, sid: str) -> None:
        if not needle or not ref:
            return
        with self._lock:
            self._watch.append({"needle": rules.norm_for_match(needle), "rule": rule, "ref": ref, "sid": sid,
                                "t": self._clock()})
            del self._watch[:-_WATCH_CAP]

    def _check_followup(self, tool_name: str, args: dict, session_id: str, tool_call_id: str) -> None:
        """A follow-up = a later read_file/search_files/terminal call in the SAME session, within
        ``FOLLOWUP_TTL_S``, naming the spill file or the clamped/blocked path. Edits and writes do not count."""
        if tool_name not in FOLLOWUP_TOOLS:
            return
        now = self._clock()
        with self._lock:
            self._watch = [w for w in self._watch if now - w["t"] <= FOLLOWUP_TTL_S]
            watch = [w for w in self._watch if w["sid"] == session_id]
        if not watch:
            return
        strings: list[str] = []

        def collect(v: Any, depth: int = 0) -> None:
            if isinstance(v, str):
                strings.append(v)
            elif depth < 2 and isinstance(v, dict):
                for x in v.values():
                    collect(x, depth + 1)
            elif depth < 2 and isinstance(v, list):
                for x in v[:50]:
                    collect(x, depth + 1)

        collect(args)
        cwd = _str(args.get("workdir")) or self._cwd()
        candidates = {rules.norm_for_match(s) for s in strings if len(s) < 20000}
        for s in strings:
            if len(s) > 4000:
                continue
            try:
                tokens = shlex.split(s, posix=True)
            except ValueError:
                tokens = s.split()
            for tok in tokens[:100]:
                if tok and not tok.startswith("-") and len(tok) < 1000:
                    resolved = self._resolve(tok, cwd)
                    if resolved:
                        candidates.add(rules.norm_for_match(resolved))
        seen: set[str] = set()
        for w in watch:
            if w["ref"] == tool_call_id or w["ref"] in seen:
                continue
            if any(w["needle"] in c for c in candidates):
                seen.add(w["ref"])
                self.log("followup", session_id=session_id, tool_call_id=tool_call_id, rule=w["rule"],
                         ref_tool_call_id=w["ref"])

    def _flush_stale(self) -> None:
        now = self._clock()
        stale: list[dict[str, Any]] = []
        with self._lock:
            for store in (self._pending_out, self._pending_read):
                for key in [k for k, v in store.items() if now - v["t"] > PENDING_TTL_S]:
                    stale.append(store.pop(key)["row"])
        for row in stale:
            self.log("rule_event", **row, applied=False)

    # ------------------------------------------------------------ pre_tool_call

    def pre_tool_call(self, tool_name: Any = "", args: Any = None, task_id: Any = "", session_id: Any = "",
                      tool_call_id: Any = "", **_: Any) -> Optional[dict[str, Any]]:
        if not isinstance(tool_name, str) or not tool_name:
            return None
        if tool_name == SETTINGS_TOOL:
            return self._settings_approval(args, _str(session_id))
        if not isinstance(args, dict):
            return None
        sid, tcid = _str(session_id), _str(tool_call_id)
        if tcid:
            with self._lock:
                self._sessions.put(tcid, sid)
        if tcid:  # a call inside an execute_code script (no tool_call_id) never enters the chat: no follow-up
            self._check_followup(tool_name, args, sid, tcid)
        result = self._big_read(tool_name, args, sid, tcid)
        if tool_name == "terminal":
            cmd = args.get("command")
            if isinstance(cmd, str) and _CD_RE.search(cmd):
                with self._lock:
                    self._cd_sessions.put(sid, True)
        return result

    def _settings_approval(self, args: Any, sid: str) -> Optional[dict[str, Any]]:
        """``pre_tool_call`` sees the RAW args (agent/tool_executor.py ``_pre_tool_block``); Hermes coerces a
        JSON-string ``changes`` only afterwards (tools/calls.py ``coerce_tool_args``), so the shared
        ``settings.parse_changes`` runs here too. The digest of what the prompt shows is recorded; the tool
        writes only that change set. Any error still escalates to approval (no digest = the tool refuses)."""
        if not isinstance(args, dict) or not settings.is_apply(args.get("apply")):
            return None
        # every apply call replaces this session's pending approval: a declined or stale one is never reused
        self.store.approvals.discard(sid)
        try:
            changes = settings.parse_changes(args.get("changes"))
            if changes is not None and not isinstance(changes, dict):
                return {"action": "block", "message": "Reduce Token Usage: changes must be an object (dotted keys "
                                                      "or nested objects); nothing was asked or written."}
            try:
                current = self.store.load_for_write()  # fresh, like the tool's read at write time
            except OSError:
                current = self._cfg()  # stale at worst: the tool's diff then differs and it writes nothing
            new, items, errors = self.store.plan(current, changes)
            applies_to = self.store.applies_to(new) if items and not errors else None
            directive = approval_directive(items, errors, applies_to)
            if directive and directive["action"] == "approve":
                # the digest of the DIFF (and profile list and target file) shown; the tool writes only if its
                # own at write time is identical
                digest = self.store.digest(items, applies_to)
                self.store.approvals.record(sid, digest)
                directive["rule_key"] = rule_key_for(items, applies_to, digest)
            return directive
        except Exception:
            return approve_directive("Reduce Token Usage wants to change its settings (see the tool call).")

    def _big_read(self, tool_name: str, args: dict, sid: str, tcid: str) -> Optional[dict[str, Any]]:
        cfg = self._cfg()["rules"]["big_read"]
        mode = cfg["mode"]
        if mode == "off":
            return None
        if tool_name == "read_file":
            raw, cwd = rules.read_file_target(args), self._cwd()
        elif tool_name == "terminal" and not args.get("background"):
            raw = rules.cat_target(args.get("command"))
            cwd = _str(args.get("workdir")) or self._cwd()
        else:
            return None
        if not raw or _is_network_path(raw):
            return None
        if not tcid:
            # no tool_call_id = a call made by an execute_code script (tools/code_execution_rpc.py passes only
            # session/turn ids): its result goes to the script, not the model, so nothing is changed or counted
            return None
        if not (self._on_host or _files_on_this_host)():
            return None  # docker/ssh/modal backend: the path names a file there, not on this machine
        if tool_name == "terminal" and not _str(args.get("workdir")) and not self._is_absolute(raw):
            with self._lock:
                if sid in self._cd_sessions:
                    return None  # an earlier cd moved the shell: do not guess which file this is
        path = self._resolve(raw, cwd)
        if not path or _is_network_path(path) or rules.is_non_text(path) or rules.is_allowed(path, cfg["allow_globs"]):
            return None
        try:
            st = os.stat(path)
        except OSError:
            return None
        if not _stat.S_ISREG(st.st_mode):
            return None
        size = st.st_size
        lines = self.count_lines(path, st) if size <= int(cfg["max_count_bytes"]) else None
        if not rules.is_big(lines, cfg):
            return None
        clamp = int(cfg["clamp_lines"])
        action = cfg["enforce_action"]
        if action == "clamp" and lines is not None and lines <= clamp:
            return None
        with self._lock:
            self._read_hits.put(tcid, True)
        msg = rules.block_message(path, lines, size, cfg)
        row = {"session_id": sid, "tool_call_id": tcid, "rule": "big_read", "mode": mode,
               "orig_chars": size, "orig_lines": lines, "path": path,
               "after_chars": rules.estimate_after_chars(action, size, lines, cfg, msg)}
        if mode != "enforce":
            self.log("rule_event", **row, action="observed", applied=False)
            return None
        self._watch_add(path, "big_read", tcid, sid)
        if action == "block":
            # A blocked call never reaches transform_tool_result; any block in pre_tool_call blocks the
            # call, so the saving is certain once we return it.
            self.log("rule_event", **row, action="blocked", applied=True)
            return {"action": "block", "message": msg}
        if tool_name == "read_file":
            new_args: dict[str, Any] = {"limit": clamp}
        else:
            new_args = {"command": rules.head_command(raw, clamp)}
        row["action"] = "clamped"
        with self._lock:
            self._pending_read.put(tcid, {"t": self._clock(), "row": row, "tool": tool_name,
                                          "expect": new_args, "lines": lines, "size": size, "clamp": clamp})
        return {"action": "modify", "args": new_args}

    def _is_absolute(self, raw: str) -> bool:
        raw = raw.strip()
        if raw.startswith("~"):
            return True
        return rules.resolve_path(raw, None) is not None

    # ------------------------------------------------------------ transform_terminal_output

    def _spill_path(self, tool_call_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", tool_call_id)[:100].strip(".")
        return self.spill_dir() / f"{safe or uuid.uuid4().hex}.txt"

    def _write_spill(self, path: Path, text: str) -> bool:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                return False
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(text.encode("utf-8", "replace"))
        except OSError:
            return False
        self._prune_spill(path)
        return True

    def _prune_spill(self, keep: Path) -> None:
        """Own spill files only (``*.txt`` regular files directly in our spill dir; never ``keep``): delete
        those older than ``SPILL_MAX_AGE_S``, then the oldest until the dir is under ``SPILL_MAX_BYTES``."""
        try:
            now = time.time()
            entries: list[tuple[float, int, str]] = []
            total = 0
            with os.scandir(keep.parent) as it:
                for e in it:
                    if not e.name.endswith(".txt") or not e.is_file(follow_symlinks=False):
                        continue
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    total += st.st_size
                    if e.name != keep.name:
                        entries.append((st.st_mtime, st.st_size, e.path))
            for mtime, size, p in sorted(entries):
                if now - mtime <= SPILL_MAX_AGE_S and total <= SPILL_MAX_BYTES:
                    continue
                try:
                    os.unlink(p)
                    total -= size
                except OSError:
                    pass
        except OSError:
            pass

    def transform_terminal_output(self, command: Any = "", output: Any = None, returncode: Any = None,
                                  task_id: Any = "", env_type: Any = "", tool_call_id: Any = "",
                                  **_: Any) -> Optional[str]:
        if not isinstance(output, str) or not output:
            return None
        command = _str(command)
        cfg = self._cfg()["rules"]["big_output"]
        mode = cfg["mode"]
        if mode == "off":
            return None
        tcid = _str(tool_call_id)
        if not tcid:
            return None  # an execute_code script's call (see _big_read): its output never reaches the model
        with self._lock:
            if tcid in self._read_hits:
                return None  # dedupe: already counted by big_read
            sid = self._sessions.get(tcid, "")
        spill = self._spill_path(tcid)
        if spill.exists():
            spill = spill.with_name(f"{spill.stem}-{uuid.uuid4().hex[:8]}.txt")
        s = rules.summarize(output, command, cfg, str(spill))
        if s is None or not (s.triggered or s.skipped_full_output):
            return None
        row = {"session_id": sid, "tool_call_id": tcid, "rule": "big_output", "mode": mode,
               "orig_chars": s.orig_chars, "orig_lines": s.orig_lines, "cmd_family": rules.cmd_family(command)}
        if s.skipped_full_output:
            self.log("rule_event", **row, action="skipped_full_output", after_chars=s.orig_chars, applied=False)
            return None
        row["after_chars"] = len(s.text)
        if mode != "enforce":
            self.log("rule_event", **row, action="observed", applied=False)
            return None
        redact = getattr(self.ctx, "redact_text", None)
        if not callable(redact):
            return None
        redacted = redact(rules.clean_output(output), force=True)
        if not isinstance(redacted, str) or not self._write_spill(spill, redacted):
            return None  # never summarise without a redacted full copy on disk
        row["action"] = "summarized"
        with self._lock:
            self._pending_out.put(tcid, {"t": self._clock(), "row": row, "spill": str(spill)})
        self._watch_add(str(spill), "big_output", tcid, sid)
        return s.text

    # ------------------------------------------------------------ transform_tool_result

    def transform_tool_result(self, tool_name: Any = "", args: Any = None, result: Any = None,
                              session_id: Any = "", tool_call_id: Any = "", **_: Any) -> Optional[str]:
        if not isinstance(tool_name, str) or not tool_name or not isinstance(result, str):
            return None
        sid, tcid = _str(session_id), _str(tool_call_id)
        self._flush_stale()
        if not tcid:
            # an execute_code script's call (tools/code_execution_rpc.py: session id, no tool_call_id): the
            # result goes to the script, so no note rides on it and it is not counted as context
            return None
        new = result
        with self._lock:
            pend_out = self._pending_out.pop(tcid, None)
            pend_read = self._pending_read.pop(tcid, None)
        if pend_out:
            new = self._finish_big_output(pend_out, new, sid)
        if pend_read:
            new = self._finish_big_read(pend_read, args, new, sid)
        if sid:
            new = self._deliver_chat_note(sid, new)
        obj: Any = None
        if new.startswith("{"):
            try:
                obj = json.loads(new)
            except (ValueError, RecursionError):
                obj = None
        body = None
        if isinstance(obj, dict):
            body = next((obj[k] for k in ("output", "content") if isinstance(obj.get(k), str)), None)
        lines = (body if body is not None else new).count("\n") + 1
        self.log("tool_result", session_id=sid, tool_call_id=tcid, tool=tool_name, chars=len(new), lines=lines)
        return new if new != result else None

    def _finish_big_output(self, pend: dict[str, Any], result: str, sid: str) -> str:
        row = dict(pend["row"])
        row["session_id"] = sid or row.get("session_id", "")
        applied = rules.SUMMARY_HEADER_PREFIX in result
        if applied:
            result = self._prefer_hermes_spill(pend, result)
        self.log("rule_event", **row, applied=applied)
        return result

    def _prefer_hermes_spill(self, pend: dict[str, Any], result: str) -> str:
        """Hermes spilled the full output itself (capture window overflow): cite its file, drop ours."""
        try:
            obj = json.loads(result)
        except (ValueError, RecursionError):
            return result
        if not isinstance(obj, dict):
            return result
        hermes_path, ours = obj.get("full_output_path"), pend["spill"]
        if not isinstance(hermes_path, str) or not hermes_path or not isinstance(obj.get("output"), str):
            return result
        if ours not in obj["output"]:
            return result
        obj["output"] = obj["output"].replace(ours, hermes_path)
        try:
            os.unlink(ours)
        except OSError:
            pass
        with self._lock:
            for w in self._watch:
                if w["needle"] == rules.norm_for_match(ours):
                    w["needle"] = rules.norm_for_match(hermes_path)
        return json.dumps(obj, ensure_ascii=False)

    def _finish_big_read(self, pend: dict[str, Any], args: Any, result: str, sid: str) -> str:
        row = dict(pend["row"])
        row["session_id"] = sid or row.get("session_id", "")
        expect = pend["expect"]
        applied = False
        if isinstance(args, dict) and all(args.get(k) == v for k, v in expect.items()):
            note = rules.clamp_note(pend["clamp"], pend["lines"], pend["size"])
            # only into the content/output string of a JSON result that really holds the clamped lines
            noted = rules.add_clamp_note(result, note, pend["clamp"])
            if noted is not None:
                result, applied = noted, True
        self.log("rule_event", **row, applied=applied)
        return result

    # ------------------------------------------------------------ chat length (shared by both paths)

    @staticmethod
    def _chat_mode(cfg: dict[str, Any], is_child: bool) -> str:
        return cfg["subagent_mode"] if is_child else cfg["mode"]

    def _chat_check(self, sid: str, count: int, is_child: bool, history: Any = None,
                    prompt: Optional[int] = None) -> Optional[tuple[str, str, str]]:
        """``(level, text, mode)`` when a level not yet done for ``sid`` is reached; marks it (and lower
        levels) done in the ONE done-set both paths share, so a level fires once per session."""
        cfg = self._cfg()["rules"]["chat_length"]
        mode = self._chat_mode(cfg, is_child)
        if mode == "off":
            return None
        seen = rules.history_levels(history) if history is not None else set()
        with self._lock:
            done = set(self._chat_done.get(sid, ())) | seen
            note = rules.chat_length_note(count, is_child, cfg, done, prompt_tokens=prompt)
            if note:
                done.update(note[2])
            self._chat_done.put(sid, done)
        return (note[0], note[1], mode) if note else None

    def _log_chat(self, sid: str, level: str, text: str, mode: str) -> None:
        enforce = mode == "enforce"
        action = (("cutoff" if level == "cutoff" else "warned") if enforce else "observed")
        self.log("rule_event", session_id=sid, rule="chat_length", mode=mode, action=action, level=level,
                 after_chars=len(text), applied=enforce)

    def _take_pending(self, sid: str) -> Optional[dict[str, Any]]:
        """The waiting enforce note, or None; dropped when its mode is no longer enforce."""
        with self._lock:
            pend = self._chat_pending.get(sid)
        if not pend:
            return None
        cfg = self._cfg()["rules"]["chat_length"]
        if self._chat_mode(cfg, pend["is_child"]) != "enforce":
            with self._lock:
                self._chat_pending.pop(sid, None)
            return None
        return pend

    def _deliver_chat_note(self, sid: str, result: str) -> str:
        """Owner decision (b): a level crossed inside a turn (post_api_request) rides on the next tool result."""
        pend = self._take_pending(sid)
        if not pend:
            return result
        noted = rules.add_note_to_result(result, pend["text"])
        if noted is None:
            return result  # no safe place in this result (JSON array/scalar): wait for the next one
        with self._lock:
            if self._chat_pending.pop(sid, None) is None:
                return result  # delivered meanwhile by a concurrent result
        self._log_chat(sid, pend["level"], pend["text"], "enforce")
        return noted

    # ------------------------------------------------------------ pre_llm_call

    def pre_llm_call(self, session_id: Any = "", conversation_history: Any = None, parent_session_id: Any = "",
                     **_: Any) -> Optional[dict[str, Any]]:
        """Fires once per ``run_conversation`` (user turn). Delivers a note the in-turn path could not place
        yet, else checks the history count. Parents use ``mode``, subagents ``subagent_mode``."""
        if not isinstance(conversation_history, list):
            return None
        sid = _str(session_id)
        is_child = bool(_str(parent_session_id)) or self._in_child()
        with self._lock:
            if is_child:
                self._children.put(sid, True)
            prompt = self._last_prompt.get(sid)
        pend = self._take_pending(sid)
        res = self._chat_check(sid, len(conversation_history) + 1, is_child, history=conversation_history,
                               prompt=prompt)
        if res and res[2] != "enforce":
            self._log_chat(sid, *res)
            res = None
        if res is None and pend is not None:
            res = (pend["level"], pend["text"], "enforce")
        if pend is not None:
            with self._lock:
                self._chat_pending.pop(sid, None)  # superseded by a higher level, or delivered now
        if not res:
            return None
        self._log_chat(sid, *res)
        return {"context": res[1]}

    # ------------------------------------------------------------ post_api_request / post_compaction

    def post_api_request(self, session_id: Any = None, api_call_count: Any = None, message_count: Any = None,
                         model: Any = "", provider: Any = "", usage: Any = None, **_: Any) -> None:
        if usage is not None and not isinstance(usage, dict):
            return None
        if not isinstance(session_id, str):
            return None
        u = usage or {}

        def pick(*keys: str) -> int:
            for k in keys:
                if k in u:
                    return _nonneg_int(u[k])
            return 0

        inp = pick("input_tokens", "input")
        out = pick("output_tokens", "output")
        cr = pick("cache_read_tokens", "cache_read")
        cw = pick("cache_write_tokens", "cache_write")
        prompt = inp + cr + cw
        with self._lock:
            is_child = session_id in self._children
            self._last_prompt.put(session_id, prompt)
        if not is_child and self._in_child():
            is_child = True
            with self._lock:
                self._children.put(session_id, True)
        count = _opt_int(message_count)
        self.log("api_call", session_id=session_id, api_call_count=_opt_int(api_call_count),
                 message_count=count, model=_str(model), provider=_str(provider),
                 input=inp, output=out, cache_read=cr, cache_write=cw, is_child=is_child)
        if count is not None and session_id:
            self._chat_in_turn(session_id, count, is_child, prompt)
        return None

    def _chat_in_turn(self, sid: str, count: int, is_child: bool, prompt: int) -> None:
        """Owner decision (b): ``pre_llm_call`` fires once per turn (a subagent's whole run is one turn), so
        the message count of every API call is checked here. enforce -> the note waits for the next tool
        result (or the next turn's pre_llm_call); observe -> logged once, nothing changes."""
        with self._lock:
            self._msg_count.put(sid, count)
        res = self._chat_check(sid, count, is_child, prompt=prompt)
        if not res:
            return
        level, text, mode = res
        if mode == "enforce":
            with self._lock:
                self._chat_pending.put(sid, {"level": level, "text": text, "is_child": is_child})
        else:
            self._log_chat(sid, level, text, mode)

    def post_compaction(self, session_id: Any = None, old_session_id: Any = "", before_tokens: Any = None,
                        after_tokens: Any = None, **_: Any) -> None:
        if not isinstance(session_id, str) or not isinstance(old_session_id, str):
            return None
        with self._lock:  # follow-ups end with the session they belong to
            self._watch = [w for w in self._watch if w["sid"] != old_session_id]
        self.log("compaction", session_id=session_id, old_session_id=old_session_id,
                 before_tokens=_opt_int(before_tokens), after_tokens=_opt_int(after_tokens))
        return None

    # ------------------------------------------------------------ registration

    def callbacks(self) -> dict[str, Callable[..., Any]]:
        return {name: safe(name, getattr(self, name)) for name in HOOK_NAMES}


def safe(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    """Never raise; None on error, logged at debug. The settings tool still gets the approval prompt."""
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            logger.debug("reduce-token-usage %s failed: %s", name, exc)
            if name == "pre_tool_call" and kwargs.get("tool_name") == SETTINGS_TOOL:
                a = kwargs.get("args")
                try:
                    if isinstance(a, dict) and not settings.is_apply(a.get("apply")):
                        return None
                except Exception:
                    pass
                return approve_directive("Reduce Token Usage wants to change its settings (see the tool call).")
            return None
    wrapper.__name__ = f"rtu_{name}"
    wrapper.__wrapped__ = fn  # type: ignore[attr-defined]
    return wrapper
