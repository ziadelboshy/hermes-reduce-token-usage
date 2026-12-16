"""Event log v2: per-profile, append-only JSONL, metadata only.

``<profile home>/plugin-data/reduce-token-usage/events/events.jsonl``, rotated to ``events.1.jsonl`` ...
at ``max_file_bytes``, keeping ``keep_files`` rotated files. Each row is one write of one line (< 4 KB):
``O_APPEND`` on POSIX, a ``FILE_APPEND_DATA`` handle on Windows, so concurrent appenders (threads or
processes) never interleave inside a line. Rotation is serialised across processes by ``rotation_lock``. Fields are filtered through an allow-list per row type: output text, file contents and
command text can never reach the log, even by mistake.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

VERSION = 2
FILE_NAME = "events.jsonl"
MAX_LINE_BYTES = 4000

COMMON_FIELDS = ("v", "ts", "type", "session_id", "tool_call_id", "profile")
TYPE_FIELDS: dict[str, tuple[str, ...]] = {
    "api_call": ("api_call_count", "message_count", "model", "provider", "input", "output",
                 "cache_read", "cache_write", "is_child"),
    "tool_result": ("tool", "chars", "lines"),
    "compaction": ("old_session_id", "before_tokens", "after_tokens"),
    "rule_event": ("rule", "mode", "action", "orig_chars", "after_chars", "orig_lines", "path",
                   "cmd_family", "level", "applied"),
    "followup": ("rule", "ref_tool_call_id"),
}
RULES = ("big_output", "big_read", "chat_length")
ACTIONS = ("observed", "summarized", "clamped", "blocked", "warned", "cutoff", "skipped_full_output")
_SHORT_STR = 200  # every string field except ``path`` is capped to this

_lock = threading.Lock()


def default_dir() -> Path:
    from plugins.plugin_storage import plugin_data_dir
    return Path(plugin_data_dir("reduce-token-usage")) / "events"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _clean_value(key: str, value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return value if key == "path" else value[:_SHORT_STR]
    return None  # lists/dicts/objects never enter the log


def build_row(row_type: str, fields: dict[str, Any], *, profile: str = "default") -> Optional[dict[str, Any]]:
    """Allow-listed row with the common fields; None for an unknown type."""
    allowed = TYPE_FIELDS.get(row_type)
    if allowed is None:
        return None
    row: dict[str, Any] = {
        "v": VERSION,
        "ts": now_iso(),
        "type": row_type,
        "session_id": fields.get("session_id") if isinstance(fields.get("session_id"), str) else "",
        "tool_call_id": fields.get("tool_call_id") if isinstance(fields.get("tool_call_id"), str) else "",
        "profile": profile if isinstance(profile, str) and profile else "default",
    }
    for key in ("session_id", "tool_call_id", "profile"):
        row[key] = row[key][:_SHORT_STR]
    for key in allowed:
        if key in fields:
            row[key] = _clean_value(key, fields[key])
    return row


def encode_row(row: dict[str, Any]) -> bytes:
    """One JSON line under MAX_LINE_BYTES (a long ``path`` is shortened from the left, then dropped)."""
    line = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
    data = (line + "\n").encode("utf-8")
    if len(data) <= MAX_LINE_BYTES:
        return data
    row = dict(row)
    path = row.get("path")
    if isinstance(path, str) and path:
        overflow = len(data) - MAX_LINE_BYTES
        keep = len(path.encode("utf-8")) - overflow - 8
        if keep > 20:
            row["path"] = "…" + path.encode("utf-8")[-keep:].decode("utf-8", "ignore")
        else:
            row.pop("path")
        data = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(data) > MAX_LINE_BYTES:  # cannot happen with capped fields; refuse rather than break a line
        row = {k: row[k] for k in COMMON_FIELDS if k in row}
        data = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    return data


def rotated_name(i: int) -> str:
    return FILE_NAME if i == 0 else f"events.{i}.jsonl"


ROTATE_LOCK_TIMEOUT = 0.5  # seconds an appender waits for the rotation lock before skipping rotation


@contextlib.contextmanager
def rotation_lock(directory: Path, timeout: float = ROTATE_LOCK_TIMEOUT) -> Iterator[bool]:
    """Cross-process lock for rotating ``directory``; yields True when held, False on timeout/error.

    Windows: a named kernel mutex keyed by the folder path (no extra file; a crashed holder's mutex is
    released by the kernel as WAIT_ABANDONED, which still grants ownership). Elsewhere: ``flock`` on the
    folder itself. Callers that do not get the lock skip rotation and just append."""
    if os.name == "nt":
        import ctypes
        import hashlib
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        try:
            key = os.path.normcase(os.path.abspath(str(directory)))
        except (OSError, ValueError):
            key = str(directory)
        name = "Local\\reduce-token-usage-rotate-" + hashlib.sha1(key.encode("utf-8")).hexdigest()
        handle = k32.CreateMutexW(None, False, name)
        if not handle:
            yield False
            return
        try:
            res = k32.WaitForSingleObject(handle, max(0, int(timeout * 1000)))
            got = res in (0x0, 0x80)  # WAIT_OBJECT_0, WAIT_ABANDONED
            try:
                yield got
            finally:
                if got:
                    k32.ReleaseMutex(handle)
        finally:
            k32.CloseHandle(handle)
        return
    import fcntl

    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        yield False
        return
    try:
        deadline = time.monotonic() + max(0.0, timeout)
        got = False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
        try:
            yield got
        finally:
            if got:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _rotate(directory: Path, keep_files: int) -> None:
    """events.jsonl -> events.1.jsonl -> ... -> events.<keep_files>.jsonl, newest-last renames top-down.

    Caller holds ``rotation_lock``. Nothing is ever unlinked: the file beyond ``keep_files`` disappears only
    because ``os.replace`` of events.<keep_files - 1> overwrites it. Missing sources are skipped. The chain
    stops at the first rename that fails (on Windows a reader holding a file blocks renaming it or onto it);
    continuing past it would overwrite a file that has not moved yet. The next rotation resumes the chain."""
    for i in range(keep_files - 1, -1, -1):
        src = directory / rotated_name(i)
        if not src.exists():
            continue
        try:
            os.replace(src, directory / rotated_name(i + 1))
        except OSError:
            return


def _needs_rotation(target: Path, max_file_bytes: int) -> bool:
    try:
        return target.stat().st_size >= max_file_bytes
    except OSError:
        return False


def append(directory: Path, row: dict[str, Any], *, max_file_bytes: int = 5000000, keep_files: int = 5) -> bool:
    """Append one row; rotate first when the current file reached ``max_file_bytes``. Never raises.

    Rotation runs under ``rotation_lock`` and re-checks the size inside it, so with several processes only
    one of them rotates; one that cannot get the lock in time appends without rotating."""
    try:
        data = encode_row(row)
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / FILE_NAME
        with _lock:
            if _needs_rotation(target, max_file_bytes):
                try:
                    with rotation_lock(directory) as got:
                        if got and _needs_rotation(target, max_file_bytes):
                            _rotate(directory, max(1, int(keep_files)))
                except Exception:
                    pass
            if os.name == "nt":
                _append_windows(target, data)
            else:
                fd = os.open(str(target), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    os.write(fd, data)
                finally:
                    os.close(fd)
        return True
    except Exception:
        return False


def _append_windows(target: Path, data: bytes) -> None:
    """Windows has no atomic O_APPEND in the C runtime (it seeks, then writes: two processes can overwrite
    each other). A handle opened with FILE_APPEND_DATA and without FILE_WRITE_DATA makes the kernel write
    every WriteFile at the current end of file, atomically per call."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_char_p, wintypes.DWORD,
                              ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    k32.WriteFile.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    file_append_data, share_all, open_always, normal = 0x0004, 0x1 | 0x2 | 0x4, 4, 0x80
    handle = k32.CreateFileW(str(target), file_append_data, share_all, None, open_always, normal, None)
    if handle is None or handle == wintypes.HANDLE(-1).value:
        raise OSError(ctypes.get_last_error(), "CreateFileW failed", str(target))
    try:
        written = wintypes.DWORD(0)
        if not k32.WriteFile(handle, data, len(data), ctypes.byref(written), None) or written.value != len(data):
            raise OSError(ctypes.get_last_error(), "WriteFile failed", str(target))
    finally:
        k32.CloseHandle(handle)


def iter_files(directory: Path, keep_files: int = 100) -> list[Path]:
    """Existing log files, oldest first."""
    directory = Path(directory)
    files = [directory / rotated_name(i) for i in range(keep_files, -1, -1)]
    return [f for f in files if f.is_file()]


def read_events(directory: Optional[Path] = None, *, types: Optional[set[str]] = None,
                since: Optional[str] = None, keep_files: int = 100) -> Iterator[dict[str, Any]]:
    """Yield v2 rows oldest first, skipping malformed lines. ``since`` compares ISO strings (UTC ``Z``)."""
    if directory is None:
        directory = default_dir()
    for f in iter_files(directory, keep_files):
        try:
            with open(f, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except (ValueError, RecursionError):  # hostile nesting = a bad line, never a broken report
                        continue
                    if not isinstance(row, dict) or row.get("v") != VERSION:
                        continue
                    if types is not None and row.get("type") not in types:
                        continue
                    if since is not None and str(row.get("ts", "")) < since:
                        continue
                    yield row
        except OSError:
            continue
