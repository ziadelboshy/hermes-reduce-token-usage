# Changelog

## 0.2.0

- Settings are now **per profile** by default: `<profile home>/plugin-data/reduce-token-usage/settings.json`.
  A change (for example switching a rule to enforce) in one profile no longer changes what models see in
  other profiles.
- New opt-in, per profile: `scope` = `shared` makes a profile use
  `<Hermes root>/plugin-data/reduce-token-usage/shared-settings.json`, for people who run the same rules
  everywhere. The `scope` key lives only in the profile's own file; it changes on its own and needs the
  same approval as any other change. The first profile to share seeds the shared file; a profile joining
  later sees every value that changes for it, and switching back restores its own values.
- Every save to the shared settings names the profiles it reaches (review panel, approval prompt, tool
  result `applies_to`). The agent tool's approval and the Desktop Apply both cover that list and the exact
  change: if either moved since the prompt or review (for example another profile joined), nothing is
  written. If the profiles cannot be listed, the agent tool refuses to write the shared settings.
- A profile can only seed the shared file when no other profile shares; creating it is exclusive, so two
  profiles switching at once cannot overwrite each other.
- Desktop: a Scope tile on the settings page; settings are cached per active profile.
- Settings cache is kept per profile file, so a read error can never return another profile's settings.
- A settings file that is not UTF-8 (for example saved as UTF-16), or JSON nested deeper than 32 levels,
  counts as broken: reported, backed up on the next save, and it never breaks another profile's page.
- Saving never re-creates a deleted profile's home (`hermes_constants.mkdir_under_hermes_home`).
- Approvals: a scope switch or any write to the shared settings gets an approval `rule_key` of its own (from
  the exact change and profile list), so an earlier "always"/"session" for this profile's own settings
  (including one given under 0.1.0) never covers it. The approved digest also names the target settings
  file.
- Saves refuse when another Hermes process wrote the settings between the review and the write.
- Profile isolation: a profile that does not share reads only its own settings file (no shared file, no
  other profile's file); other profiles are listed only for a profile that shares or in a switch preview.
  The profile list keeps core's profile-name rule and skips symlinks; names in a prompt are escaped.
- Desktop: every request names the profile the page is for (Hermes 1.0.3+ routes it there; the backend
  refuses a request that reached another profile and answers with the profile it served). The page shows
  the profile, a profile switch or an edit drops a review or preview still in flight, and the review
  panel shows structured values (a value containing " -> " stays whole).
- big_read and big_output leave `execute_code` script calls alone (no tool-call id: the result goes to the
  script, not the model), so a pending chat-length note is no longer swallowed by a script's call.
- big_read stays out when the terminal backend is not `local` (docker, ssh, modal, ...) and skips mapped
  network drives on Windows.
- Event-log lines, tool results and agent arguments with hostile JSON nesting are treated as not JSON
  (never an exception inside a hook or the report). Script calls never count as a follow-up read.
- Desktop review rows escape non-printable and non-ASCII characters (a bidi override can never reorder the
  review), like the approval prompt.
- The ANSI-escape pattern is linear on hostile output (a run of unterminated `ESC]` sequences was
  quadratic: about 14 s at 100 KB).
- Upgrade note: 0.1.0's settings file is the default profile's file, so the default profile keeps its
  settings; other profiles start from the defaults (every rule in observe).

## 0.1.0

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
