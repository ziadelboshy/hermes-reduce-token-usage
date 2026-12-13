"""App-wide settings: ``<hermes root>/plugin-data/reduce-token-usage/settings.json``.

Rules (CONTRACT.md section 2):
- missing file = defaults; invalid values fall back to the default per key; unknown keys are kept;
- written atomically (``utils.atomic_json_write``, a public Hermes name);
- readers re-load when the file's mtime changes.

Nothing here may raise into a hook: ``Store.get()`` always returns a full, valid settings dict.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

PLUGIN_NAME = "reduce-token-usage"
MODES = ("off", "observe", "enforce")
ENFORCE_ACTIONS = ("clamp", "block")

DEFAULTS: dict[str, Any] = {
    "version": 1,
    "rules": {
        "big_output": {
            "mode": "observe",
            "min_chars": 8000,
            "max_line_chars": 300,
            "head_lines": 15,
            "tail_lines": 25,
            "match_lines": 20,
        },
        "big_read": {
            "mode": "observe",
            "min_lines": 800,
            "enforce_action": "clamp",
            "clamp_lines": 200,
            "max_count_bytes": 20000000,
            "allow_globs": [],
        },
        "chat_length": {
            "mode": "observe",
            "warn_messages": 120,
            "cutoff_messages": 150,
            "prompt_token_threshold": None,
            # owner decision (d): subagents have their own mode (independent of ``mode``) and limits
            "subagent_mode": "observe",
            "subagent_warn_messages": 200,
            "subagent_second_warn_messages": 300,
        },
    },
    # followup_rate = p, the share of summarised outputs whose next step needed a dropped line (benchmark
    # 13 Dec: 0.32 by script, 0.38 by hand grades; the higher value is the default). Observe-mode penalty only.
    "rates": {"cache_read": 0.1, "cache_write": 1.25, "tokens_per_char": 0.25, "followup_rate": 0.38},
    "events": {"max_file_bytes": 5000000, "keep_files": 5},
}


# ---------------------------------------------------------------- validators

def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _int(lo: int, hi: Optional[int] = None) -> Callable[[Any], bool]:
    return lambda v: _is_int(v) and v >= lo and (hi is None or v <= hi)


def _num(lo: float, hi: Optional[float] = None) -> Callable[[Any], bool]:
    return lambda v: (isinstance(v, (int, float)) and not isinstance(v, bool)
                      and v == v and v >= lo and (hi is None or v <= hi))


def _choice(options: tuple[str, ...]) -> Callable[[Any], bool]:
    return lambda v: isinstance(v, str) and v in options


def _bool(v: Any) -> bool:
    return isinstance(v, bool)


def _globs(v: Any) -> bool:
    return isinstance(v, list) and len(v) <= 200 and all(isinstance(g, str) and 0 < len(g) <= 500 for g in v)


def _opt_pos_int(v: Any) -> bool:
    return v is None or (_is_int(v) and v > 0)


SPEC: dict[str, Any] = {
    "version": _int(1),
    "rules": {
        "big_output": {
            "mode": _choice(MODES),
            "min_chars": _int(0),
            "max_line_chars": _int(20),
            "head_lines": _int(0, 10000),
            "tail_lines": _int(0, 10000),
            "match_lines": _int(0, 10000),
        },
        "big_read": {
            "mode": _choice(MODES),
            "min_lines": _int(1),
            "enforce_action": _choice(ENFORCE_ACTIONS),
            "clamp_lines": _int(1),
            "max_count_bytes": _int(0),
            "allow_globs": _globs,
        },
        "chat_length": {
            "mode": _choice(MODES),
            "warn_messages": _int(1),
            "cutoff_messages": _int(1),
            "prompt_token_threshold": _opt_pos_int,
            "subagent_mode": _choice(MODES),
            "subagent_warn_messages": _int(1),
            "subagent_second_warn_messages": _int(1),
        },
    },
    "rates": {"cache_read": _num(0, 100), "cache_write": _num(0, 100), "tokens_per_char": _num(0, 10),
              "followup_rate": _num(0, 1)},
    "events": {"max_file_bytes": _int(10000), "keep_files": _int(1, 100)},
}


def _normalize(raw: Any, spec: dict, defaults: dict, prefix: str, problems: list[str]) -> dict:
    out = copy.deepcopy(defaults)
    if not isinstance(raw, dict):
        if raw is not None:
            problems.append(f"{prefix or '<root>'}: expected an object")
        return out
    for key, value in raw.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if key not in spec:
            out[key] = copy.deepcopy(value)  # unknown key: preserved as-is
        elif isinstance(spec[key], dict):
            out[key] = _normalize(value, spec[key], defaults[key], path, problems)
        elif spec[key](value):
            out[key] = copy.deepcopy(value)
        else:
            problems.append(f"{path}: invalid value {value!r}, using default {defaults[key]!r}")
    return out


def normalize(raw: Any) -> tuple[dict[str, Any], list[str]]:
    """Defaults overlaid with *raw*; invalid leaves fall back to defaults, unknown keys kept."""
    problems: list[str] = []
    return _normalize(raw, SPEC, DEFAULTS, "", problems), problems


def defaults() -> dict[str, Any]:
    return copy.deepcopy(DEFAULTS)


# ---------------------------------------------------------------- dotted changes (shared with the settings tool)

def _flatten(d: Any, prefix: str = "") -> dict[str, Any]:
    if not isinstance(d, dict):
        return {prefix: d} if prefix else {}
    out: dict[str, Any] = {}
    for k, v in d.items():
        p = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, dict):
            out.update(_flatten(v, p))
        else:
            out[p] = v
    return out


def _leaf(path: str) -> tuple[Optional[Callable[[Any], bool]], Any]:
    spec: Any = SPEC
    dflt: Any = DEFAULTS
    for part in path.split("."):
        if not isinstance(spec, dict) or part not in spec:
            return None, None
        spec, dflt = spec[part], dflt[part]
    return (spec, dflt) if callable(spec) else (None, None)


def parse_changes(changes: Any) -> Any:
    """The ONE normaliser for the settings tool's ``changes`` argument, used by the approval hook and the
    tool alike. Mirrors Hermes' coercion of an object-typed argument (tools/arg_coercion.py ``_coerce_json``):
    a string that ``json.loads`` to an object becomes that object; anything else is returned unchanged.
    Needed because ``pre_tool_call`` sees the RAW args while the handler gets the coerced ones."""
    if isinstance(changes, str):
        try:
            parsed = json.loads(changes)
        except (ValueError, TypeError):
            return changes
        return parsed if isinstance(parsed, dict) else changes
    return changes


def change_digest(changes: Any) -> str:
    """sha256 over the normalised change set (parsed, flattened to dotted keys, sorted)."""
    parsed = parse_changes(changes)
    norm: Any = sorted(_flatten(parsed).items()) if isinstance(parsed, dict) else ["<not an object>", parsed]
    blob = json.dumps(norm, sort_keys=True, ensure_ascii=True, default=repr)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def items_digest(items: list[tuple[str, Any, Any]]) -> str:
    """sha256 over the DIFF a prompt shows (sorted ``(path, old, new)``). The approval hook records it and the
    settings tool consumes the digest of the diff it is about to write against the settings it just read,
    so a change the user never saw (settings changed in between, a stale read) can never be written."""
    norm = sorted([str(p), o, n] for p, o, n in items)
    blob = json.dumps(norm, sort_keys=True, ensure_ascii=True, default=repr)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def change_items(current: dict[str, Any], changes: Any) -> tuple[dict[str, Any], list[tuple[str, Any, Any]], list[str]]:
    """Apply ``changes`` (dotted keys ``{"rules.big_read.mode": "enforce"}``, nested dicts, or the JSON string
    of either) to a copy. Returns ``(new_settings, [(path, old, new), ...], errors)``. Only known leaf keys
    may change; ``version`` is read-only. Pure: no I/O."""
    new = copy.deepcopy(current)
    items: list[tuple[str, Any, Any]] = []
    errors: list[str] = []
    changes = parse_changes(changes)
    if not isinstance(changes, dict) or not changes:
        return new, items, ["no changes given"]
    for path, value in _flatten(changes).items():
        validator, _ = _leaf(path)
        if validator is None or path == "version":
            errors.append(f"{path}: not a setting that can be changed")
            continue
        if not validator(value):
            errors.append(f"{path}: invalid value {value!r}")
            continue
        node = new
        parts = path.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        old = node.get(parts[-1])
        if old != value:
            node[parts[-1]] = copy.deepcopy(value)
            items.append((path, copy.deepcopy(old), copy.deepcopy(value)))
    return new, items, errors


def diff_line(path: str, old: Any, new: Any) -> str:
    return f"{path}: {json.dumps(old)} -> {json.dumps(new)}"


def apply_changes(current: dict[str, Any], changes: Any) -> tuple[dict[str, Any], list[str], list[str]]:
    """:func:`change_items` with the diff as ``"path: old -> new"`` lines (JSON values)."""
    new, items, errors = change_items(current, changes)
    return new, [diff_line(*it) for it in items], errors


class Approvals:
    """The diff each session was last asked to approve (see :func:`items_digest`), recorded by the
    ``pre_tool_call`` hook and consumed by the settings tool, keyed by session id (Hermes passes tool handlers
    ``session_id`` but no ``tool_call_id``). ONE pending approval per session: every new ``apply`` call's hook
    replaces or discards it, so a declined or stale approval can never be reused later. One approval = one
    write. ``TTL_S`` only bounds memory (Hermes' own approval timeout is configurable up to very long); a
    stale entry is harmless because it matches only the exact diff against the settings at write time.
    In memory only: shared because ``register()`` hands the same :class:`Store` to the hooks and the tools."""

    TTL_S = 24 * 3600.0
    CAP = 1000  # sessions

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._items: dict[str, tuple[str, float]] = {}

    def _prune(self, now: float) -> None:
        live = [(s, v) for s, v in self._items.items() if now - v[1] <= self.TTL_S]
        self._items = dict(live[-self.CAP:])

    def record(self, session_id: Any, digest: str) -> None:
        sid = session_id if isinstance(session_id, str) else ""
        with self._lock:
            now = self._clock()
            self._items.pop(sid, None)
            self._items[sid] = (digest, now)
            self._prune(now)

    def discard(self, session_id: Any) -> None:
        sid = session_id if isinstance(session_id, str) else ""
        with self._lock:
            self._items.pop(sid, None)

    def consume(self, session_id: Any, digest: str) -> bool:
        sid = session_id if isinstance(session_id, str) else ""
        with self._lock:
            self._prune(self._clock())
            hit = self._items.get(sid)
            if hit is not None and hit[0] == digest:
                del self._items[sid]
                return True
        return False


def is_apply(value: Any) -> bool:
    """True when a tool's ``apply`` argument means "write". Deliberately broad so a stringly-typed
    ``"true"`` can never slip past the approval gate (the settings tool must use the same helper)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "y", "on")
    return False


# ---------------------------------------------------------------- store

def default_path() -> Path:
    from hermes_constants import get_default_hermes_root
    return Path(get_default_hermes_root()) / "plugin-data" / PLUGIN_NAME / "settings.json"


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        from utils import atomic_json_write
    except Exception:  # pragma: no cover - only outside Hermes
        atomic_json_write = None
    if atomic_json_write is not None:
        atomic_json_write(path, data, indent=2)
        return
    fd, tmp = tempfile.mkstemp(prefix=".settings_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Store:
    """Settings reader/writer with an mtime cache. ``path`` may be a callable (resolved lazily)."""

    def __init__(self, path: Optional[Path | Callable[[], Path]] = None) -> None:
        self._path_src = path
        self._lock = threading.Lock()
        self._key: Any = object()
        self._value: dict[str, Any] = defaults()
        self.problems: list[str] = []
        self.approvals = Approvals()
        self.write_lock = threading.RLock()  # read-modify-write of settings is serialised in this process

    def load_for_write(self) -> dict[str, Any]:
        """A fresh read for a read-modify-write. Unlike :meth:`get` it never falls back to a cached or default
        value on a read error: it raises OSError, so a transient lock can never turn into writing defaults
        over the user's settings. A missing file = defaults; broken JSON = defaults (``save`` backs it up)."""
        path = self.path
        try:
            text = path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return normalize(None)[0]
        try:
            raw = json.loads(text)
        except ValueError:
            raw = None
        return normalize(raw)[0]

    @property
    def path(self) -> Path:
        src = self._path_src
        if src is None:
            return default_path()
        return Path(src()) if callable(src) else Path(src)

    def get(self) -> dict[str, Any]:
        """Current settings (a shared dict: callers must not mutate it). Never raises.

        A read error (file locked, permission) is NOT cached: the last good value (defaults before any
        load) is returned and the next call retries. Broken JSON is reported in ``problems``; the file is
        copied aside by :meth:`save` before it is overwritten."""
        try:
            path = self.path
            try:
                st = path.stat()
                key: Any = (str(path), st.st_mtime_ns, st.st_size)
            except FileNotFoundError:
                key = (str(path), None, None)
            except OSError:
                return self._value
            with self._lock:
                if key == self._key:
                    return self._value
                raw: Any = None
                broken: list[str] = []
                if key[1] is not None:
                    try:
                        text = path.read_text(encoding="utf-8-sig")
                    except FileNotFoundError:
                        text = None
                    except OSError:
                        return self._value  # retry on the next read
                    if text is not None:
                        try:
                            raw = json.loads(text)
                        except ValueError:
                            broken = [f"{path.name} is not valid JSON; using defaults. The next save keeps a "
                                      f"copy as {path.name}.broken-<time>"]
                value, problems = normalize(raw)
                self._value, self.problems = value, broken + problems
                self._key = key
                return self._value
        except Exception:
            return defaults()

    def _backup_if_broken(self, path: Path) -> Optional[Path]:
        """Copy an existing file that is not a JSON object to ``<name>.broken-<UTC time>`` (never overwrite
        an earlier copy). Raises OSError when the file exists but cannot be read or copied: then nothing is
        written."""
        try:
            text = path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return None
        try:
            if isinstance(json.loads(text), dict):
                return None
        except ValueError:
            pass
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        dest = path.with_name(f"{path.name}.broken-{stamp}")
        n = 1
        while dest.exists():
            dest = path.with_name(f"{path.name}.broken-{stamp}-{n}")
            n += 1
        shutil.copy2(path, dest)
        return dest

    def save(self, data: Any) -> dict[str, Any]:
        """Normalize and write atomically; returns what was written. May raise OSError (callers decide).
        A broken existing file is copied aside first (see :meth:`_backup_if_broken`)."""
        clean, problems = normalize(data)
        self._backup_if_broken(self.path)
        _atomic_write(self.path, clean)
        with self._lock:
            self._key = object()  # force a re-read on the next get()
        self.problems = problems
        return clean
