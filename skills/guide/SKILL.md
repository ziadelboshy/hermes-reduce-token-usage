---
name: guide
description: "Read the token usage report and advise on rules."
version: 0.2.0
author: Ziad Osama El-Boshy (ziadelboshy)
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [tokens, cost, context, usage]
---

# Reduce Token Usage guide

Use this when the user asks where their tokens go, what the Reduce Token Usage plugin would save, or
wants to switch one of its rules on or off.

## The three rules

- **big_output**: terminal output above `min_chars` is replaced by a short summary (head, error lines,
  tail). The full output is kept in a redacted scratch file named in the summary. Adding
  `# full-output` to a command skips it; `# focus: <text>` picks which middle lines to keep (plain
  text, not a regex, case-insensitive; separate alternatives with a vertical bar).
- **big_read**: a whole-file read (`read_file` without offset or limit, or a plain `cat`) of a file above
  `min_lines`. The enforce action is either clamp (show the first `clamp_lines` lines plus a note) or
  block (refuse and ask the agent to search or read a range).
- **chat_length**: a one-time note at `warn_messages` and a wrap-up note at `cutoff_messages`
  suggesting a fresh chat. It is checked on every model call, so a note can arrive on a tool result
  mid-task. Subagents have their own `subagent_mode` and limits and only ever get warnings that say
  to keep going and finish the task, never a stop.

Each rule has its own mode: off (nothing), observe (log what it would do, change nothing) or enforce
(act and log). Every rule starts in observe.

## Reading the report

Call `token_usage_report` (default 14 days, summary). Numbers are token-equivalents: one uncached
input token = 1, cache reads and writes weighted by the configured rates.

- `saved_eq` is the point estimate over the window; `weekly_projection` scales it to 7 days by the days of live data
  (`window.data_days`: at least 7, at most the window), so a young log reads the same in every window.
- `saved_range` is [low, high]. For observe rows, low charges the full follow-up penalty (the
  benchmark follow-up rate times a typical call) and high charges none. Enforce rows use the
  follow-up calls actually observed, so low equals high.
- `net_negative_events` counts hits where the rule cost more than it saved (for example a summary
  so small that one follow-up call costs more). Negative numbers are real results, not errors.
- `top_uncovered` lists the biggest tool outputs no rule covers (for example skill_view).
- `chat_length` estimates a fresh chat after the cutoff; a negative value means a restart is not
  worth it for those sessions.

## How to advise

- Recommend enforce for a rule only when its weekly projection is positive at the low end of
  `weekly_range` (the full-penalty end). Positive only at the high end: keep observe and say why.
- Quote the numbers and the window; say they are estimates from metadata, not exact bills.
- Few events means weak evidence: suggest waiting for more data before switching.

## Changing settings

1. Always ask the user first and name the exact change.
2. Call `token_usage_settings` with the change and `apply` false. Show the returned diff and any
   errors. Unknown or invalid keys are rejected and nothing is written.
3. Only after the user agrees, call it again with the same change and `apply` true. Hermes shows
   its own approval prompt; if it is declined, stop. Only the exact change shown in that prompt is
   written. A change too long for one prompt (more than 4 keys or 300 characters) is refused: split it
   into smaller calls, one call at a time; long `allow_globs` lists belong on the settings page.

Keys are dotted, for example `{"rules.big_read.mode": "enforce"}` or
`{"rules.big_read.enforce_action": "block"}`. Modes are the words off, observe or enforce.

Settings are per profile unless the user opts a profile into the shared settings with
`{"scope": "shared"}` (on its own, never with other keys). When the preview returns `applies_to`, the
change reaches every profile listed there: tell the user which profiles before asking to apply. A
scope switch also lists every value that changes for this profile.

## Privacy

The event log holds metadata only: sizes, counts, ids, rule names and file paths, never output
text, file contents or full commands (only the first word of a flagged command). Spill files are force-redacted. The plugin makes no network calls.
