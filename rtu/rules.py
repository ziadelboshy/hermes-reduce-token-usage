"""Pure rule logic. No ctx, no I/O, no Hermes imports: unit-testable.

- Rule ``big_output``: :func:`clean_output`, :func:`summarize` (fixed, deterministic summary; wave 1b
  mirrors it exactly).
- Rule ``big_read``: :func:`read_file_target`, :func:`cat_target`, :func:`is_allowed`,
  :func:`clamp_note`, :func:`block_message`, :func:`head_command`.
- Rule ``chat_length``: :func:`chat_length_note`, :func:`history_levels`, :func:`add_note_to_result`.
"""

from __future__ import annotations

import json
import ntpath
import os
import posixpath
import re
import shlex
from dataclasses import dataclass
from fnmatch import fnmatch
from typing import Any, Optional

MARK = "[reduce-token-usage:"
FULL_OUTPUT_TAG = "# full-output"

# ---------------------------------------------------------------- big output

# Linear on hostile input: the OSC body excludes ESC as well as BEL, so a run of unterminated ``ESC]``
# sequences cannot make every start position scan to the end of the output (quadratic). The CSI classes
# are disjoint and contain no ESC, so each start scans at most to the next ESC.
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
DEFAULT_MATCH_RE = re.compile(
    r"error|fail|fatal|exception|traceback|warning|denied|not found|panic|assert", re.IGNORECASE)
FOCUS_TAG_RE = re.compile(r"#[ \t]*focus:", re.IGNORECASE)
FOCUS_MAX_CHARS = 200   # focus text after the tag; the rest is ignored
FOCUS_MAX_PARTS = 20    # "|"-separated alternatives kept
SUMMARY_HEADER_PREFIX = MARK + " output was "


def clean_output(text: str) -> str:
    """Step 1: strip ANSI, normalise CRLF."""
    return ANSI_RE.sub("", text).replace("\r\n", "\n")


def has_full_output_tag(command: Any) -> bool:
    return isinstance(command, str) and FULL_OUTPUT_TAG in command


def focus_regex(command: Any) -> Optional[re.Pattern]:
    """Step 3: ``# focus: <text>``: case-insensitive LITERAL text, ``|`` separates alternatives.

    Never a regex from the command: a model-written pattern such as ``(a+)+$`` backtracks
    catastrophically and, holding the GIL, would freeze Hermes. Text is capped at ``FOCUS_MAX_CHARS``
    and ``FOCUS_MAX_PARTS`` alternatives; matching literal alternatives is linear."""
    if not isinstance(command, str):
        return None
    m = FOCUS_TAG_RE.search(command)
    if not m:
        return None
    text = command[m.end():].split("\n", 1)[0].strip()[:FOCUS_MAX_CHARS]
    parts = [p.strip() for p in text.split("|")]
    parts = [p for p in parts if p][:FOCUS_MAX_PARTS]
    if not parts:
        return None
    return re.compile("|".join(re.escape(p) for p in parts), re.IGNORECASE)


def cut_line(line: str, max_chars: int) -> str:
    if len(line) <= max_chars:
        return line
    return f"{line[:max_chars]}…[+{len(line) - max_chars} chars]"


def split_lines(text: str) -> list[str]:
    lines = text.split("\n")
    if len(lines) > 1 and lines[-1] == "":
        lines.pop()  # a trailing newline does not start another line
    return lines


_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)


def cmd_family(command: Any) -> str:
    """First word of the command for grouping (never the rest). Leading ``VAR=value`` assignments are
    skipped after a real shell parse, so a quoted value with spaces (``PASSWORD="a b" ./x``) never leaks
    a word; a parse error (unbalanced quote) gives ``other``."""
    if not isinstance(command, str):
        return ""
    try:
        tokens = shlex.split(command[:4000], posix=True)
    except ValueError:
        return "other"
    for tok in tokens:
        if _ASSIGNMENT_RE.fullmatch(tok):
            continue
        word = re.split(r"[\\/]", tok)[-1].lower()
        return word[:40] if re.fullmatch(r"[a-z0-9._+-]+", word) else "other"
    return ""


@dataclass
class Summary:
    text: str            # the summary (empty when not triggered)
    orig_chars: int      # chars after ANSI strip
    orig_lines: int
    triggered: bool
    skipped_full_output: bool = False


def summarize(output: Any, command: Any, cfg: dict[str, Any], full_output_path: str) -> Optional[Summary]:
    """The fixed summary. None when ``output`` is not text. ``triggered`` False = leave output alone.

    Format (exact):
      [reduce-token-usage: output was L lines / C chars; summary below; full output: <path>]
      <kept lines, gaps as "… [N lines omitted] …">
      [reduce-token-usage: add "# full-output" to the command to get the whole output]
    """
    if not isinstance(output, str):
        return None
    text = clean_output(output)
    lines = split_lines(text) if text else []
    base = Summary(text="", orig_chars=len(text), orig_lines=len(lines), triggered=False)
    if len(text) <= int(cfg["min_chars"]):
        return base
    if has_full_output_tag(command):
        base.skipped_full_output = True
        return base
    head_n, tail_n = int(cfg["head_lines"]), int(cfg["tail_lines"])
    match_n, max_chars = int(cfg["match_lines"]), int(cfg["max_line_chars"])
    regex = focus_regex(command) or DEFAULT_MATCH_RE
    total = len(lines)
    head_end = min(head_n, total)
    tail_start = max(head_end, total - tail_n)
    kept = list(range(head_end))
    if match_n > 0:
        found = 0
        for i in range(head_end, tail_start):
            if regex.search(lines[i]):
                kept.append(i)
                found += 1
                if found >= match_n:
                    break
    kept.extend(range(tail_start, total))
    out = [f"{SUMMARY_HEADER_PREFIX}{total} lines / {len(text)} chars; summary below; "
           f"full output: {full_output_path}]"]
    prev = -1
    for i in kept:
        if i - prev > 1:
            out.append(f"… [{i - prev - 1} lines omitted] …")
        out.append(cut_line(lines[i], max_chars))
        prev = i
    if total - 1 - prev > 0:
        out.append(f"… [{total - 1 - prev} lines omitted] …")
    out.append(f'{MARK} add "{FULL_OUTPUT_TAG}" to the command to get the whole output]')
    summary = "\n".join(out)
    if len(summary) >= len(text):  # never "summarise" into something longer
        return base
    base.text, base.triggered = summary, True
    return base


# ---------------------------------------------------------------- big read

# read_file extracts these; their size on disk says nothing about the lines that reach the chat.
NON_TEXT_EXT = frozenset({
    ".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt", ".odt", ".ods", ".odp", ".rtf", ".epub",
    ".ipynb", ".db", ".sqlite", ".sqlite3", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico",
    ".zip", ".gz", ".tar", ".7z", ".exe", ".dll", ".so", ".dylib", ".bin", ".mp3", ".mp4", ".wav",
})
_SHELL_META = set("|&;<>()$`*?[]{}!\n\r")


def _as_int(v: Any) -> Optional[int]:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and re.fullmatch(r"\s*-?\d+\s*", v):
        return int(v)
    return None


def read_file_target(args: Any) -> Optional[str]:
    """The raw ``path`` of a whole-file ``read_file`` (no offset/limit, or offset 1 and no limit)."""
    if not isinstance(args, dict):
        return None
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        return None
    if args.get("limit") is not None:
        return None
    offset = args.get("offset")
    if offset is not None and _as_int(offset) != 1:
        return None
    return path


def cat_target(command: Any) -> Optional[str]:
    """The file token of a single simple ``cat <file>`` (or ``cat -- <file>``); anything else None.
    Pipes, redirects, globs, chains, options, several files, comments or a parse error: fail open."""
    if not isinstance(command, str) or not command.strip():
        return None
    if any(c in _SHELL_META for c in command) or "#" in command:
        return None
    try:
        parts = shlex.split(command, posix=True)
    except ValueError:
        return None
    if parts[:2] == ["cat", "--"]:
        parts = ["cat"] + parts[2:]
    if len(parts) != 2 or parts[0] != "cat":
        return None
    target = parts[1]
    if not target or target.startswith("-"):
        return None
    return target


def resolve_path(raw: str, cwd: Optional[str], *, windows: Optional[bool] = None) -> Optional[str]:
    """Absolute path string for ``raw`` (``~`` expanded by the caller), relative only against ``cwd``.
    MSYS ``/c/Users/x`` becomes ``C:/Users/x`` on Windows. Pure string work."""
    if not isinstance(raw, str):
        return None
    windows = (os.name == "nt") if windows is None else windows
    raw = raw.strip()
    if not raw:
        return None
    if windows:
        m = re.match(r"^/([a-zA-Z])(/.*)?$", raw)
        if m:
            raw = f"{m.group(1).upper()}:{m.group(2) or '/'}"
        is_abs = bool(re.match(r"^[a-zA-Z]:[\\/]", raw)) or raw.startswith(("\\\\", "//"))
        if not is_abs:
            if not cwd:
                return None
            raw = ntpath.join(cwd, raw)
        return ntpath.normpath(raw)
    if not raw.startswith("/"):
        if not cwd:
            return None
        raw = cwd.rstrip("/") + "/" + raw
    return posixpath.normpath(raw)


def norm_for_match(path: str) -> str:
    return path.replace("\\", "/").lower()


def is_allowed(path: str, globs: Any) -> bool:
    if not isinstance(globs, list):
        return False
    s = norm_for_match(path)
    return any(isinstance(g, str) and fnmatch(s, norm_for_match(g)) for g in globs)


def is_non_text(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in NON_TEXT_EXT


def is_big(lines: Optional[int], cfg: dict[str, Any]) -> bool:
    """``lines`` None = not counted (over ``max_count_bytes``) = treated as big."""
    return lines is None or lines > int(cfg["min_lines"])


def clamp_note(shown: int, total: Optional[int], size: int) -> str:
    of = f"{total} lines" if total is not None else f"a file too big to count ({size} bytes)"
    return f"{MARK} showed first {shown} of {of}; read more with offset/limit or search first]"


def block_message(path: str, total: Optional[int], size: int, cfg: dict[str, Any]) -> str:
    what = f"{total} lines" if total is not None else f"{size} bytes (too big to count)"
    return (f"{MARK} blocked a whole-file read of {path}: {what}, over the {int(cfg['min_lines'])}-line "
            f"limit. Search first (search_files with a regex), or read a range with read_file offset/limit "
            f"of at most {int(cfg['clamp_lines'])} lines.]")


def head_command(file_token: str, n: int) -> str:
    return f"head -n {int(n)} -- {shlex.quote(file_token)}"


def estimate_after_chars(action: str, size: int, total: Optional[int], cfg: dict[str, Any], msg: str) -> int:
    """Chars that reach the chat after the action (bytes ~ chars; labelled estimate)."""
    if action == "block":
        return len(msg)
    clamp = int(cfg["clamp_lines"])
    if total:
        return int(size * min(1.0, clamp / total)) + len(clamp_note(clamp, total, size))
    return len(clamp_note(clamp, total, size))


NOTE_KEY = "reduce_token_usage_note"
_BODY_KEYS = ("content", "output")


def _json_value(result: str) -> tuple[bool, Any]:
    """``(is_json, value)``; only results that look like a JSON object or array are parsed."""
    s = result.lstrip()
    if not s.startswith(("{", "[")):
        return False, None
    try:
        return True, json.loads(result)
    except (ValueError, TypeError, RecursionError):
        return False, None


def add_note_to_result(result: str, note: str) -> Optional[str]:
    """Put ``note`` into any tool result without breaking it (Hermes parses JSON results after
    ``transform_tool_result`` to classify failures, agent/display.py ``_detect_tool_failure``):
    JSON object with a ``content``/``output`` string -> appended inside it; other JSON object -> a separate
    ``reduce_token_usage_note`` key; other JSON (array, scalar) -> None (no safe place: the caller waits for
    another result); plain text -> appended on a new line."""
    is_json, obj = _json_value(result)
    if is_json:
        if not isinstance(obj, dict):
            return None
        for key in _BODY_KEYS:
            if isinstance(obj.get(key), str):
                obj[key] = (obj[key].rstrip("\n") + "\n\n" + note) if obj[key] else note
                return json.dumps(obj, ensure_ascii=False)
        obj[NOTE_KEY] = note
        return json.dumps(obj, ensure_ascii=False)
    return (result.rstrip("\n") + "\n\n" + note) if result else note


def add_clamp_note(result: str, note: str, min_lines: int) -> Optional[str]:
    """The clamp note goes ONLY inside the ``content``/``output`` string of a JSON object result, and only
    when that body really holds at least ``min_lines`` lines (a clamped read did happen). Anything else
    (error result, short body, plain text, broken JSON) -> None: leave the result alone."""
    is_json, obj = _json_value(result)
    if not is_json or not isinstance(obj, dict):
        return None
    for key in _BODY_KEYS:
        body = obj.get(key)
        if isinstance(body, str):
            if len(split_lines(body)) < max(1, int(min_lines)):
                return None
            obj[key] = body.rstrip("\n") + "\n\n" + note
            return json.dumps(obj, ensure_ascii=False)
    return None


# ---------------------------------------------------------------- chat length

PARENT_LEVELS = ("warn", "cutoff")
CHILD_LEVELS = ("subagent_warn", "subagent_warn2")


def level_marker(level: str) -> str:
    return f"{MARK} chat-length {level}]"


def chat_length_note(count: int, is_child: bool, cfg: dict[str, Any], done: Any = (),
                     prompt_tokens: Optional[int] = None) -> Optional[tuple[str, str, list[str]]]:
    """``(level, text, levels_covered)`` for the highest level reached and not yet ``done``, else None.

    Parents: ``warn`` at ``warn_messages``, ``cutoff`` at ``cutoff_messages``. Subagents (owner Q4):
    ``subagent_warn`` and ``subagent_warn2``, both warnings, never "stop". The optional
    ``prompt_token_threshold`` (last prompt size) counts as reaching the top level.
    ``levels_covered`` = this level and every lower one (mark them all done)."""
    done = set(done or ())
    threshold = cfg.get("prompt_token_threshold")
    over_tokens = bool(threshold) and isinstance(prompt_tokens, int) and prompt_tokens >= int(threshold)
    if is_child:
        limits = (int(cfg["subagent_warn_messages"]), int(cfg["subagent_second_warn_messages"]))
        levels = CHILD_LEVELS
    else:
        limits = (int(cfg["warn_messages"]), int(cfg["cutoff_messages"]))
        levels = PARENT_LEVELS
    reached = [lvl for lvl, lim in zip(levels, limits) if count >= lim]
    if over_tokens and levels[1] not in reached:
        reached = list(levels)
    if not reached:
        return None
    level = reached[-1]
    if level in done:
        return None
    covered = list(levels[: levels.index(level) + 1])
    size = f"about {count} messages" + (f" and a {prompt_tokens}-token prompt" if over_tokens else "")
    if is_child:
        # owner decision (d): a warning only, so a subagent never stops mid-run
        text = (f"{level_marker(level)} This subagent has {size}; every step re-sends all of it. "
                f"Keep going and finish the task; keep tool outputs small (search or read ranges) and "
                f"avoid side tasks.")
    elif level == "warn":
        text = (f"{level_marker(level)} This chat has {size} (wrap-up point: {limits[1]}). Every step "
                f"re-sends the whole chat. Plan to wrap up: avoid new sub-tasks and keep outputs small.")
    else:
        text = (f"{level_marker(level)} This chat has {size}; every step re-sends the whole chat. "
                f"Wrap up at the next clean point: finish or park the current step, give the user a "
                f"one-line resume note, and suggest continuing in a fresh chat.")
    return level, text, covered


def history_levels(history: Any) -> set[str]:
    """Levels already injected, found by scanning message contents for our markers (survives restarts)."""
    found: set[str] = set()
    if not isinstance(history, list):
        return found
    markers = {lvl: level_marker(lvl) for lvl in PARENT_LEVELS + CHILD_LEVELS}
    for msg in history:
        if not isinstance(msg, dict):
            continue
        texts: list[str] = []
        # Hermes keeps injected pre_llm_call context only in the ``api_content`` sidecar
        # (agent/turn_context.py compose_user_api_content); ``content`` stays what the user typed.
        for field in ("content", "api_content"):
            content = msg.get(field)
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                texts.extend(p.get("text") for p in content
                             if isinstance(p, dict) and isinstance(p.get("text"), str))
        for t in texts:
            if MARK not in t:
                continue
            for lvl, mk in markers.items():
                if mk in t:
                    found.add(lvl)
    return found
