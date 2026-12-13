# Changelog

## 0.1.0 (unreleased)

First release.

- Desktop: Token usage page and Settings page redesigned (theme tokens only, both shells, light mode, container
  queries): hero with weekly saving and a daily trend chart, rule cards (read-only; modes change in Settings), tool
  and chat breakdowns; Settings tiles with slider + number box per field and a sticky save bar with diff review.
- Report: `daily` series (UTC days, zero-filled) and `window.data_days`; weekly projection = saving x 7 /
  data_days (at least 7, at most the window), so a young log reads the same in every window.

- Three rules, each `off` / `observe` / `enforce`, all starting in observe:
  - **big_output**: summarise terminal output above 8,000 chars (head 15, up to 20 error lines, tail 25,
    300 chars per line); full output kept force-redacted in a scratch file (own files pruned after 24 h /
    200 MB); `# full-output` and `# focus: <text>` in a command.
  - **big_read**: clamp (default) or block whole-file reads of files over 800 lines; allow-globs.
  - **chat_length**: one-time notes at 120 and 150 messages, delivered on the next tool result so they
    arrive mid-turn; subagents have their own mode and levels (200/300) and only ever get warnings.
- Metadata-only event log per profile (API calls, tool-result sizes, compactions, rule hits, follow-ups).
- Report with a net saving per rule that charges follow-up calls, a low–high range for observe mode, a
  weekly projection, breakdowns by tool, command, file and session, and a chat-length restart estimate.
  Also a CLI: `python -m rtu.analytics <events dir>`.
- Agent tools `token_usage_report` and `token_usage_settings` (preview, then write after Hermes' approval
  prompt); bundled skill `reduce-token-usage:guide`.
- Desktop: Settings → Plugins page, a Token usage page with a sidebar row, two palette commands.
- No network calls, no subprocesses. Requires Hermes 1.0.0 or newer.
