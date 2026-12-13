"""Hook kwargs exactly as Hermes v1.0.0 (local 2e0157dd9307) passes them. Built from the call sites;
each builder cites file:line in the installed hermes-agent tree. No live Hermes run.

Common ids for tool hooks come from ``CallIds.hook_kwargs()`` (tools/context.py:539-548): task_id,
session_id, tool_call_id, turn_id, api_request_id, conversation_id, None -> "".
"""

from __future__ import annotations

import json
from typing import Any


def call_ids(session_id: str = "sess-1", tool_call_id: str = "call-1", task_id: str = "task-1") -> dict[str, Any]:
    # tools/context.py:539-548
    return {"task_id": task_id, "session_id": session_id, "tool_call_id": tool_call_id, "turn_id": "turn-1",
            "api_request_id": "req-1", "conversation_id": ""}


def pre_tool_call(tool_name: str, args: dict, **ids: Any) -> dict[str, Any]:
    # hermes_cli/plugins.py:1308-1311 (invoke_lifecycle_hook("pre_tool_call", ...)); args is always a dict
    return {"tool_name": tool_name, "args": args, **call_ids(**ids), "middleware_trace": []}


def transform_tool_result(tool_name: str, args: dict, result: str, **ids: Any) -> dict[str, Any]:
    # tools/calls.py:374-376 (invoke_hook("transform_tool_result", ...)); status from
    # _tool_result_observer_fields; result is the tool's JSON string
    return {"tool_name": tool_name, "args": args, "result": result, **call_ids(**ids), "duration_ms": 12,
            "status": "ok", "error_type": None, "error_message": None}


def transform_terminal_output(command: str, output: str, tool_call_id: str = "call-1",
                              task_id: str = "task-1", returncode: int = 0) -> dict[str, Any]:
    # tools/terminal_tool_result.py:162-164: NO session_id; output is RAW (before strip_ansi and
    # redact_terminal_output at :255-261); tool_call_id from approval.context._approval_tool_call_id
    return {"command": command, "output": output, "returncode": returncode, "task_id": task_id,
            "env_type": "local", "tool_call_id": tool_call_id}


def terminal_result(output: str, exit_code: int = 0, full_output_path: str | None = None) -> str:
    # tools/terminal_tool_result.py:263-287: result_dict {"output", "exit_code", "error"} + optional
    # fields; spill metadata (:211) only when the capture window overflowed
    d: dict[str, Any] = {"output": output, "exit_code": exit_code, "error": None}
    if full_output_path:
        d["output_total_chars"] = 123456
        d["full_output_path"] = full_output_path
        d["truncation_note"] = "Output exceeded the capture window (head+tail shown)."
    return json.dumps(d, ensure_ascii=False)


def read_file_result(content: str, total_lines: int) -> str:
    # tools/file_tools.py:666 read_file_tool -> json.dumps(result_dict, ensure_ascii=False) (:823)
    return json.dumps({"content": content, "total_lines": total_lines}, ensure_ascii=False)


def pre_llm_call(history: list, session_id: str = "sess-1", parent_session_id: str = "") -> dict[str, Any]:
    # agent/turn_context.py:944-956: conversation_history=list(messages), parent_session_id "" when none
    return {"session_id": session_id, "task_id": "task-1", "turn_id": "turn-1", "user_message": "hi",
            "conversation_history": history, "is_first_turn": not history, "model": "m-1",
            "platform": "cli", "parent_session_id": parent_session_id, "sender_id": ""}


def usage(inp: int = 100, out: int = 20, cache_read: int = 5000, cache_write: int = 300) -> dict[str, Any]:
    # agent/api_request_hooks.py:35-49: asdict(CanonicalUsage) minus raw_usage, plus prompt/total tokens
    # (agent/usage_pricing.py:67-86)
    return {"input_tokens": inp, "output_tokens": out, "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write, "reasoning_tokens": 0, "request_count": 1,
            "cache_write_by_ttl": [], "prompt_tokens": inp + cache_read + cache_write,
            "total_tokens": inp + cache_read + cache_write + out}


def post_api_request(session_id: str = "sess-1", api_call_count: int = 3, message_count: int = 40,
                     usage_value: Any = "default") -> dict[str, Any]:
    # agent/turn_response_intake.py:81-111 (kwargs list); response/assistant_message are objects
    return {"task_id": "task-1", "turn_id": "turn-1", "api_request_id": "req-1", "session_id": session_id,
            "platform": "cli", "model": "m-1", "provider": "prov-1", "base_url": "https://example.invalid",
            "api_mode": "chat_completions", "api_call_count": api_call_count, "api_duration": 1.5,
            "started_at": 1.0, "ended_at": 2.5, "first_chunk_at": None, "finish_reason": "stop",
            "message_count": message_count, "response_model": "m-1", "response": {},
            "usage": usage() if usage_value == "default" else usage_value, "context_length": 200000,
            "assistant_message": object(), "assistant_content_chars": 10, "assistant_tool_call_count": 0,
            "moa_references": None}


def post_compaction(session_id: str = "sess-2", old_session_id: str = "sess-1") -> dict[str, Any]:
    # agent/compaction_events.py:248-251
    return {"session_id": session_id, "old_session_id": old_session_id, "kind": "summary", "reason": "auto",
            "before_tokens": 180000, "after_tokens": 30000, "messages_removed": 90}


# Malformed variants: every hook must return None, log nothing and write no event row.
MALFORMED: dict[str, list[dict[str, Any]]] = {
    "pre_tool_call": [{}, {"tool_name": None}, {"tool_name": 5, "args": {}},
                      {"tool_name": "read_file", "args": "x"}, {"tool_name": "terminal", "args": None},
                      {"tool_name": "read_file", "args": {"path": 7}},
                      {"tool_name": "terminal", "args": {"command": ["cat", "x"]}},
                      {"tool_name": "token_usage_settings", "args": "apply"}],
    "transform_tool_result": [{}, {"tool_name": "terminal", "result": None}, {"tool_name": 3, "result": "x"},
                              {"tool_name": "terminal", "result": {"output": "x"}}],
    "transform_terminal_output": [{}, {"command": "ls", "output": None}, {"command": None, "output": 42},
                                  {"command": 5, "output": b"bytes"}],
    "pre_llm_call": [{}, {"conversation_history": "x"}, {"conversation_history": None, "session_id": 4},
                     {"conversation_history": {"a": 1}}],
    "post_api_request": [{}, {"usage": "bad"}, {"usage": 5, "session_id": "s"}, {"session_id": None, "usage": {}},
                         {"session_id": 3}],
    "post_compaction": [{}, {"session_id": None}, {"session_id": "s", "old_session_id": 1}],
}
