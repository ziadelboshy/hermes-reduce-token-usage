"""Settings, per profile by default: ``<profile home>/plugin-data/reduce-token-usage/settings.json``.

Sharing across profiles is an explicit opt-in per profile: ``"scope": "shared"`` in a profile's OWN file makes
that profile use ``<hermes root>/plugin-data/reduce-token-usage/shared-settings.json`` instead. The scope key
lives only in the profile's file (never in the shared one), so no profile can switch another one over, and a
profile that shares keeps its own values for when it switches back. Every write to the shared file names the
profiles it applies to (:meth:`Store.applies_to`).

Rules:
- missing file = defaults; invalid values fall back to the default per key; unknown keys are kept;
- written atomically (``utils.atomic_json_write``, a public Hermes name);
- readers re-load when either file's mtime changes.

Nothing here may raise into a hook: ``Store.get()`` always returns a full, valid settings dict.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

PLUGIN_NAME = "reduce-token-usage"
MODES = ("off", "observe", "enforce")
ENFORCE_ACTIONS = ("clamp", "block")
SCOPES = ("profile", "shared")
SETTINGS_FILE = "settings.json"
SHARED_FILE = "shared-settings.json"

DEFAULTS: dict[str, Any] = {
    "version": 1,
    # "profile" = this profile's own file; "shared" = the root's shared file (opt-in, set per profile)
    "scope": "profile",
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
    "scope": _choice(SCOPES),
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
        except (ValueError, TypeError, RecursionError):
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


def approval_digest(items: list[tuple[str, Any, Any]], applies_to: Optional[list[str]],
                    target: Any = None) -> str:
    """:func:`items_digest`, plus the profile list a shared-settings prompt showed and the profile's own
    settings file (*target*) the review was made for: a write must match all three, so a review made in one
    profile can never be applied to another. ``applies_to`` and ``target`` None give exactly
    :func:`items_digest`."""
    extra: list[tuple[str, Any, Any]] = []
    if applies_to is not None:
        extra.append(("<applies_to>", None, sorted(str(n) for n in applies_to)))
    if target is not None:
        extra.append(("<target>", None, os.path.normcase(os.path.abspath(str(target)))))
    return items_digest(list(items) + extra)


def leaf_diff(old: dict[str, Any], new: dict[str, Any], skip: tuple[str, ...] = ()) -> list[tuple[str, Any, Any]]:
    """``(path, old, new)`` for every dotted leaf that differs (lists are leaves), sorted by path."""
    a, b = _flatten(old), _flatten(new)
    return [(k, copy.deepcopy(a.get(k)), copy.deepcopy(b.get(k))) for k in sorted(set(a) | set(b))
            if k not in skip and (k not in a or k not in b or a[k] != b[k])]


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
    """This profile's own settings file (``get_hermes_home()`` follows the active profile; for the default
    profile it is the Hermes root, so 0.1.0's file stays the default profile's file)."""
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home()) / "plugin-data" / PLUGIN_NAME / SETTINGS_FILE


def _root() -> Path:
    """The Hermes root for the active profile home, remembered per home (core's own memo holds one entry and
    flips when other callers use it without ``home=``)."""
    from hermes_constants import get_default_hermes_root, get_hermes_home
    home = str(get_hermes_home())
    root = _ROOTS.get(home)
    if root is None:
        root = Path(get_default_hermes_root(home=home))
        _ROOTS[home] = root
    return root


_ROOTS: dict[str, Path] = {}
UNKNOWN_SHARERS = "every profile set to shared"  # applies_to when the profiles cannot be listed


class StaleSettings(Exception):
    """The shared settings changed between the preview/approval and the write; nothing was written."""


def default_shared_path() -> Path:
    """The file every profile set to ``"scope": "shared"`` uses, in the Hermes root."""
    return _root() / "plugin-data" / PLUGIN_NAME / SHARED_FILE


def default_profiles() -> list[tuple[str, Path]]:
    """``(profile name, its settings file)`` for the default profile and every live named profile under the
    root's ``profiles/`` (``hermes_constants.named_profile_is_live``: deleted or half-created ones are left out).
    Only real directories whose name matches core's ``PROFILE_ID_RE`` count: symlinks and odd names (which
    Hermes itself would never create) are skipped, so a name shown in an approval prompt is always plain."""
    import hermes_constants as hc
    profile_re = getattr(hc, "PROFILE_ID_RE", None) or _PROFILE_ID_RE
    root = _root()
    out = [("default", root / "plugin-data" / PLUGIN_NAME / SETTINGS_FILE)]
    try:
        listed = sorted((root / "profiles").iterdir(), key=lambda p: p.name)
    except OSError:
        listed = []
    entries = []
    for p in listed:
        try:  # one odd entry hides only itself
            if profile_re.fullmatch(p.name) and not p.is_symlink():
                entries.append(p)
        except OSError:
            continue
    for home in entries:
        try:
            live = hc.named_profile_is_live(home)
        except OSError:
            live = False
        if live:
            out.append((home.name, home / "plugin-data" / PLUGIN_NAME / SETTINGS_FILE))
    return out


_PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")  # core's hermes_constants.PROFILE_ID_RE (v1.0.0)


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def _shared_view(raw: Any) -> tuple[dict[str, Any], list[str]]:
    """The shared file as effective settings: a ``scope`` key in it is ignored (scope is per profile)."""
    if isinstance(raw, dict):
        raw = {k: v for k, v in raw.items() if k != "scope"}
    value, problems = normalize(raw)
    value["scope"] = "shared"
    return value, problems


def _without_scope(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k != "scope"}


def _atomic_write(path: Path, data: dict[str, Any], mkdir: bool = True) -> None:
    if mkdir:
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


def _create_exclusive(path: Path, data: dict[str, Any]) -> None:
    """Write *path* only if it does not exist yet (complete file or nothing). Raises :class:`StaleSettings`
    when another writer created it first."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".settings_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, path)  # atomic, and fails when the target exists
        except FileExistsError:
            raise StaleSettings(f"{path.name} was created by another profile meanwhile") from None
        except OSError:  # no hard links on this filesystem: exclusive create instead
            try:
                with open(path, "x", encoding="utf-8") as fh:
                    json.dump(data, fh, indent=2, ensure_ascii=False)
            except FileExistsError:
                raise StaleSettings(f"{path.name} was created by another profile meanwhile") from None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


MAX_DEPTH = 32  # settings are 3 levels deep; deeper JSON (even under unknown keys) counts as broken


def _json_depth(value: Any) -> int:
    """Nesting depth of parsed JSON, computed without recursion."""
    depth, stack = 0, [(value, 1)]
    while stack:
        node, d = stack.pop()
        if isinstance(node, (dict, list)):
            depth = max(depth, d)
            if depth > MAX_DEPTH:
                return depth
            stack.extend((v, d + 1) for v in (node.values() if isinstance(node, dict) else node))
    return depth


def _parse_json(text: str) -> tuple[bool, Any]:
    """``(True, value)`` for JSON at most :data:`MAX_DEPTH` deep, else ``(False, None)``. A RecursionError
    (hostile nesting) is a broken file, never an exception: one profile's file must not break another's page."""
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return False, None
    return (True, value) if _json_depth(value) <= MAX_DEPTH else (False, None)


NOT_READ = "not-read"  # files_token: the shared file was not read (this profile does not share)


def _bytes_say_shared(data: bytes) -> bool:
    """True when a profile's own file (raw bytes) normalises to ``"scope": "shared"``; broken = False."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    ok, value = _parse_json(text)
    return ok and normalize(value)[0]["scope"] == "shared"


def _stat_key(path: Path) -> tuple[str, Any, Any]:
    """``(path, mtime_ns, size)``; ``(path, None, None)`` when missing. Other OSErrors propagate."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return (str(path), None, None)
    return (str(path), st.st_mtime_ns, st.st_size)


class Store:
    """Settings reader/writer with an mtime cache.

    ``path`` = this profile's own file, ``shared_path`` = the shared file, ``profiles`` = ``[(name, settings
    file), ...]`` for :meth:`applies_to`. Each may be a value or a callable (resolved on every use, so one
    process serving several profiles follows the active one). With only ``path`` given (tests), the shared
    file sits next to it and the profile list is unknown.

    The cache is kept per profile file, so a read error in one profile can never return another profile's
    settings."""

    def __init__(self, path: Optional[Path | Callable[[], Path]] = None, *,
                 shared_path: Optional[Path | Callable[[], Path]] = None,
                 profiles: Optional[Callable[[], list[tuple[str, Path]]]] = None) -> None:
        self._path_src = path
        self._shared_src = shared_path
        self._profiles_src = profiles
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[Any, dict[str, Any], list[str]]] = {}  # own file -> (key, value, problems)
        self.approvals = Approvals()
        self.write_lock = threading.RLock()  # read-modify-write of settings is serialised in this process

    # ------------------------------------------------------------ paths

    @property
    def path(self) -> Path:
        src = self._path_src
        if src is None:
            return default_path()
        return Path(src()) if callable(src) else Path(src)

    @property
    def shared_path(self) -> Path:
        src = self._shared_src
        if src is None:
            return default_shared_path() if self._path_src is None else self.path.parent / SHARED_FILE
        return Path(src()) if callable(src) else Path(src)

    def profiles(self) -> Optional[list[tuple[str, Path]]]:
        """Known profiles and their settings files, or None when they cannot be listed."""
        src = self._profiles_src
        if src is None and self._path_src is not None:
            return None
        try:
            return list((src or default_profiles)())
        except Exception:
            return None

    # ------------------------------------------------------------ reads

    @staticmethod
    def _read(path: Path) -> tuple[Any, list[str], bool]:
        """``(raw JSON or None, problems, exists)``. Missing = ``(None, [], False)``; broken JSON (including
        JSON nested deeper than :data:`MAX_DEPTH`, which would exhaust the recursion limit later) = ``(None,
        [problem], True)``. Any other read error (a lock, permissions) raises OSError."""
        try:
            text = path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return None, [], False
        except UnicodeDecodeError:  # e.g. saved as UTF-16: same as broken JSON (save backs it up)
            return None, [f"{path.name} is not UTF-8 JSON; using defaults. The next save keeps a copy as "
                          f"{path.name}.broken-<time>"], True
        ok, value = _parse_json(text)
        if ok:
            return value, [], True
        return None, [f"{path.name} is not valid JSON; using defaults. The next save keeps a copy as "
                      f"{path.name}.broken-<time>"], True

    def _own(self) -> dict[str, Any]:
        """This profile's own file, normalised (fresh read; OSError propagates)."""
        return normalize(self._read(self.path)[0])[0]

    def _resolve(self, seen: Optional[list] = None) -> tuple[dict[str, Any], list[str]]:
        """Effective settings + problems from a fresh read. OSError propagates. The shared file is read only
        when this profile's own file says ``"scope": "shared"``; its stat key, taken just before the read, is
        appended to *seen* (for the cache key)."""
        raw, problems, _ = self._read(self.path)
        own, own_problems = normalize(raw)
        if own["scope"] != "shared":
            return own, problems + own_problems
        if seen is not None:
            seen.append(_stat_key(self.shared_path))
        sraw, sproblems, _ = self._read(self.shared_path)
        view, vproblems = _shared_view(sraw)
        return view, sproblems + [f"{SHARED_FILE}: {p}" for p in vproblems]

    def get(self) -> dict[str, Any]:
        """Current effective settings (a shared dict: callers must not mutate it). Never raises.

        A read error (file locked, permission) is NOT cached: this profile's last good value (defaults before
        any load) is returned and the next call retries. Broken JSON is reported in ``problems``; the file is
        copied aside by :meth:`save` before it is overwritten."""
        try:
            path = self.path
            own_key = str(path)
            with self._lock:
                hit = self._cache.get(own_key)

            def key_for(value_scope: Any) -> tuple[Any, Any]:
                # the shared file is looked at only when this profile is set to shared (no cross-profile
                # reads without the opt-in)
                own = _stat_key(path)
                return own, (_stat_key(self.shared_path) if value_scope == "shared" else None)
            try:
                if hit is not None and hit[0] == key_for(hit[1].get("scope")):
                    return hit[1]
            except OSError:
                return hit[1] if hit else defaults()
            try:
                seen = [_stat_key(path)]  # stat before read: a change after it makes the next call re-read
                value, problems = self._resolve(seen)
            except OSError:
                return hit[1] if hit else defaults()  # retry on the next read
            key = (seen[0], seen[1] if len(seen) > 1 else None)
            with self._lock:
                self._cache[own_key] = (key, value, problems)
            return value
        except Exception:
            return defaults()

    @property
    def problems(self) -> list[str]:
        """Problems found by the last load of this profile's settings."""
        try:
            with self._lock:
                hit = self._cache.get(str(self.path))
            return list(hit[2]) if hit else []
        except Exception:
            return []

    def invalidate(self) -> None:
        """Forget cached values (the next :meth:`get` re-reads)."""
        with self._lock:
            self._cache.clear()

    def load_for_write(self) -> dict[str, Any]:
        """A fresh read of the effective settings for a read-modify-write. Unlike :meth:`get` it never falls
        back to a cached or default value on a read error: it raises OSError, so a transient lock can never
        turn into writing defaults over the user's settings. A missing file = defaults; broken JSON = defaults
        (``save`` backs it up)."""
        return self._resolve()[0]

    def files_token(self) -> tuple[Optional[str], Optional[str]]:
        """sha256 of this profile's own file and of the shared file as they are on disk now (None = missing).
        Taken before a plan and passed to :meth:`save` as ``base``, so a write made by ANOTHER process in
        between (the in-process ``write_lock`` cannot see it) is refused instead of silently overwritten.
        The shared file is read only when the own file says ``"scope": "shared"`` (no cross-profile read
        without the opt-in); otherwise the second value is :data:`NOT_READ`. OSError propagates."""
        try:
            own = self.path.read_bytes()
        except FileNotFoundError:
            return None, NOT_READ
        if not _bytes_say_shared(own):
            return hashlib.sha256(own).hexdigest(), NOT_READ
        try:
            shared: Optional[str] = hashlib.sha256(self.shared_path.read_bytes()).hexdigest()
        except FileNotFoundError:
            shared = None
        return hashlib.sha256(own).hexdigest(), shared

    # ------------------------------------------------------------ scope

    def view_for_scope(self, scope: str) -> dict[str, Any]:
        """The effective settings this profile would have with *scope* (fresh reads; OSError propagates).
        ``shared`` with no shared file yet = this profile's own values (they seed the shared file), unless
        another profile already shares (or the profiles cannot be listed): then the defaults those profiles
        run on now, so joining never changes their values."""
        own = self._own()
        if scope != "shared":
            own["scope"] = "profile"
            return own
        sraw, _, exists = self._read(self.shared_path)
        if exists:
            return _shared_view(sraw)[0]
        if self._may_seed():
            own["scope"] = "shared"
            return own
        return _shared_view(None)[0]

    def _may_seed(self) -> bool:
        """True when no other profile is set to shared (so seeding the shared file changes nobody else)."""
        listed = self.profiles()
        if listed is None:
            return False
        for _name, path in listed:
            if _same_path(Path(path), self.path):
                continue
            try:
                raw, _, _ = self._read(Path(path))
                shared = normalize(raw)[0]["scope"] == "shared"
            except Exception:
                return False
            if shared:
                return False
        return True

    def plan(self, current: dict[str, Any], changes: Any) -> tuple[dict[str, Any], list[tuple[str, Any, Any]], list[str]]:
        """:func:`change_items`, plus the scope rules: ``scope`` changes on its own (no other key in the same
        change set), and a scope switch lists every effective value it changes after the scope item, so a
        prompt or review shows what the models will get. May raise OSError (fresh reads for a switch)."""
        parsed = parse_changes(changes)
        keys = list(_flatten(parsed)) if isinstance(parsed, dict) else []
        if "scope" in keys and len(keys) > 1:
            return copy.deepcopy(current), [], ["scope: change it on its own, not together with other settings"]
        new, items, errors = change_items(current, changes)
        if errors or not items or items[0][0] != "scope":
            return new, items, errors
        after = self.view_for_scope(items[0][2])
        return after, [items[0]] + leaf_diff(current, after, skip=("scope",)), []

    def sharers(self) -> Optional[list[str]]:
        """Names of the profiles whose own file says ``"scope": "shared"``, or None when profiles cannot be
        listed. A file that cannot be read is listed as ``<name> (unreadable)``."""
        listed = self.profiles()
        if listed is None:
            return None
        out = []
        for name, path in listed:
            try:
                raw, _, _ = self._read(Path(path))
                shared = normalize(raw)[0]["scope"] == "shared"
            except Exception:  # one profile's bad file never breaks another profile's page
                out.append(f"{name} (unreadable)")
                continue
            if shared:
                out.append(str(name))
        return out

    def applies_to(self, settings: dict[str, Any]) -> Optional[list[str]]:
        """Who a write of *settings* reaches: None for this profile's own file; for the shared file, every
        profile that uses it, this one included (it may only be switching now); ``[UNKNOWN_SHARERS]`` when
        the profiles cannot be listed (the agent tool then refuses; the settings page says so)."""
        if settings.get("scope") != "shared":
            return None
        names = self.sharers()
        if names is None:
            return [UNKNOWN_SHARERS]
        me = "this profile"
        for name, path in (self.profiles() or []):
            if _same_path(Path(path), self.path):
                me = str(name)
                break
        if me not in names:
            names.append(me)
        return sorted(set(names))

    def digest(self, items: list[tuple[str, Any, Any]], applies_to: Optional[list[str]]) -> str:
        """:func:`approval_digest` bound to this profile's own settings file (the write target)."""
        return approval_digest(items, applies_to, target=self.path)

    # ------------------------------------------------------------ writes

    def _backup_if_broken(self, path: Path) -> Optional[Path]:
        """Copy an existing file that is not a JSON object to ``<name>.broken-<UTC time>`` (never overwrite
        an earlier copy). Raises OSError when the file exists but cannot be read or copied: then nothing is
        written."""
        try:
            text: Optional[str] = path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return None
        except UnicodeDecodeError:
            text = None  # not UTF-8: broken
        if text is not None:
            ok, value = _parse_json(text)
            if ok and isinstance(value, dict):
                return None
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        dest = path.with_name(f"{path.name}.broken-{stamp}")
        n = 1
        while dest.exists():
            dest = path.with_name(f"{path.name}.broken-{stamp}-{n}")
            n += 1
        shutil.copy2(path, dest)
        return dest

    def _write(self, path: Path, data: dict[str, Any]) -> None:
        if self._path_src is None and _same_path(path, self.path):
            # never re-create a deleted named profile's home, even if the delete lands mid-write (raises
            # FileNotFoundError, an OSError); the dir is made here, so the write itself makes none
            from hermes_constants import mkdir_under_hermes_home
            mkdir_under_hermes_home(path.parent)
            self._backup_if_broken(path)
            _atomic_write(path, data, mkdir=False)
            return
        self._backup_if_broken(path)
        _atomic_write(path, data)

    def save(self, data: Any, base: Optional[tuple[Optional[str], Optional[str]]] = None) -> dict[str, Any]:
        """Make *data* this profile's effective settings; returns them as now on disk. May raise OSError, or
        :class:`StaleSettings` when the settings changed since *data* was planned (nothing written).

        ``base`` = :meth:`files_token` taken before the plan: when given, the files this save reads or writes
        must still be byte-identical (another process may have written them meanwhile).

        ``data["scope"]`` picks the file: ``profile`` writes this profile's own file; ``shared`` writes the
        shared file (without a scope key) when this profile already shares, or, when it is switching, sets
        ``scope`` in its own file (its other values are kept for switching back), after checking that the
        shared settings are still what *data* shows (or seeding the shared file from *data* if there is none
        and nobody else shares). A broken file is copied aside before it is overwritten."""
        clean, _ = normalize(data)
        try:
            if base is not None:
                now = self.files_token()
                if now[0] != base[0]:
                    raise StaleSettings("this profile's settings file changed since the review")
                # base[1] == NOT_READ: the profile did not share at plan time (own file unchanged since, so
                # it still does not); a switch to shared re-checks the shared values below instead.
                if clean["scope"] == "shared" and base[1] != NOT_READ and now[1] != base[1]:
                    raise StaleSettings("the shared settings changed since the review")
            if clean["scope"] != "shared":
                self._write(self.path, clean)
                return clean
            own = self._own()
            if own["scope"] == "shared":
                self._write(self.shared_path, _without_scope(clean))
            else:
                sraw, _, exists = self._read(self.shared_path)
                if exists:
                    if _shared_view(sraw)[0] != clean:
                        raise StaleSettings("the shared settings changed since the review")
                elif self._may_seed():
                    _create_exclusive(self.shared_path, _without_scope(clean))  # first profile to share
                elif _shared_view(None)[0] != clean:
                    raise StaleSettings("another profile started sharing since the review")
                own["scope"] = "shared"
                self._write(self.path, own)  # last: a failure before this leaves the profile unswitched
        finally:
            self.invalidate()
        try:
            return self._resolve()[0]
        except OSError:
            return clean
