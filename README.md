# Reduce Token Usage

A [Hermes Agent](https://github.com/NousResearch/hermes-agent) plugin that measures where your
tokens go, shows what each saving rule would have saved **net of the follow-up calls it causes**,
and lets you switch on, rule by rule, only the ones that pay off for you.

Every rule starts in **observe** mode: it logs what it would have done and changes nothing. After a
few days the report tells you which rules are worth enforcing on your own work.

| Rule | Hook | Enforce does |
|---|---|---|
| **big_output** | `transform_terminal_output` | Terminal output above 8,000 chars becomes a short summary: the first 15 lines, up to 20 error/warning lines from the middle, the last 25 lines (each kept line cut to 300 chars). The full output is saved, force-redacted, to a scratch file named in the summary. |
| **big_read** | `pre_tool_call` | A whole-file read (`read_file` with no offset/limit, or a plain `cat <file>`) of a file over 800 lines is clamped to its first 200 lines plus a note with the total (default; a `cat` becomes `head -n 200`), or blocked with a "search first or read a range" message. |
| **chat_length** | `post_api_request`, `transform_tool_result`, `pre_llm_call` | Main chats: one note at 120 messages and one wrap-up note at 150 (give a resume line, continue in a fresh chat). The note rides on the next tool result, so it arrives mid-turn too. Each note is added once per chat. **Subagents** have their own mode (`subagent_mode`) and levels (200 and 300 messages), and only ever get warnings ("keep going and finish the task, keep outputs small"), never a stop. |

Each rule has its own mode: `off`, `observe` or `enforce`. All thresholds are settings.

## Install

Once the plugin is listed in the Hermes plugin catalog:

```bash
hermes plugins install reduce-token-usage
```

Until then, from this repository:

```bash
hermes plugins install ziadelboshy/hermes-reduce-token-usage
```

Then enable it (`hermes plugins enable reduce-token-usage`) and restart Hermes (and the gateway, if
you use one) so the hooks load. Enable it in every profile you want measured: the event log is per
profile. Requires Hermes 1.0.0 or newer. The Desktop pages need the Hermes desktop app; the hooks,
tools and skill work without it.

## Using it

**In the Desktop app**

- **Token usage** page (sidebar row, or the command palette's "Reduce Token Usage: token usage"):
  rules ranked by projected weekly net saving with a low–high range, advice per rule, top costly
  tools, commands, files and sessions, uncovered costs (for example `skill_view`), the chat-length
  estimate, and the event-log size. Window 7, 14 or 30 days. The report covers the profile the page
  is used for (on Hermes 1.0.3+ the focused chat's profile); every page request names that profile.
- **Settings → Plugins → Reduce Token Usage** (palette: "Reduce Token Usage: settings"): mode and
  thresholds per rule, and the weighting rates. Every change shows a diff before it is saved.
  Settings are **per profile** by default. The **Scope** tile lets a profile opt into the **shared**
  settings instead, so profiles that run the same rules keep one copy (see [Settings scope](#settings-scope)).
  The page shows which profile it is for; a review made for one profile is never applied to another (a
  profile switch drops an open review, and the backend refuses a request that reached another profile).

**By asking Hermes**

- `token_usage_report` (read-only): the same report as the page, summary or full.
- `token_usage_settings`: shows or changes settings in two steps. `apply: false` returns the diff;
  `apply: true` writes it, and only after Hermes' own approval prompt (the plugin asks Hermes for it
  through `pre_tool_call`, so the model cannot write through this tool without it; like any file, the
  settings files themselves can still be edited by the agent's file or terminal tools). The prompt lists
  every change in full (at most 4 keys and 300 characters; anything bigger is refused with "split the
  change"; a scope switch that changes more than 3 values is refused too: switch on the settings page,
  which lists them all). The tool re-reads the settings when it writes and refuses if the change differs
  in any way from the one shown (for example because the settings changed while the prompt was open, also
  from another Hermes process). Unattended runs (cron, single-query) follow Hermes' own approval policy
  for those modes, which declines by default. Choosing "always" (or "session") at the prompt covers later
  changes to this profile's own settings only: a scope switch, or any write to the shared settings, gets a
  prompt of its own every time unless it is exactly the same change for exactly the same profiles.
- The bundled skill `reduce-token-usage:guide` tells the agent how to read the report and when to
  recommend enforce: only when a rule's weekly saving is still positive with the full follow-up
  penalty.

### Settings scope

- **Per profile (default).** Each profile reads `<profile home>/plugin-data/reduce-token-usage/settings.json`.
  A change in one profile never changes what models see in another.
- **Shared (opt-in, per profile).** Set `scope` to `shared` in a profile (Scope tile, or
  `token_usage_settings` with `{"scope": "shared"}`; it needs the same approval as any other change).
  That profile then uses `<Hermes root>/plugin-data/reduce-token-usage/shared-settings.json`. The
  `scope` key lives only in the profile's own file, so no profile can switch another one over.
- The first profile to share seeds the shared file with its own values. A profile that joins later
  takes the shared values; the review and the approval prompt list every value that changes for it.
- Every save to the shared settings names the profiles it reaches: the review panel shows them, and the
  approval prompt reads, for example, `(shared settings, applies to 3 profiles: a, b, c)`. If another
  profile joins between the prompt and the write, the tool writes nothing and returns an error; the agent
  has to call it again, which shows a new prompt. The settings page works the same way: Apply writes only
  if the change and the profile list still match its review. If the profiles cannot be listed, the agent
  tool refuses to write the shared settings; use the settings page.
- A profile joining while another profile already shares (but the shared file is missing) takes the
  defaults those profiles run on; it never seeds the file over them.
- `scope` changes on its own, never together with other keys. Switching back to per profile restores
  that profile's own values; the shared file and the other profiles are left as they are.
- Upgrading from 0.1.0: the old settings file is the default profile's file, so the default profile
  keeps its settings. Other profiles start from the defaults (every rule in observe) until you change
  them or set them to shared.

**Escape hatches in a command**

- `# full-output` anywhere in a terminal command: big_output leaves that output alone.
- `# focus: <text>`: big_output keeps the middle lines containing that text (plain text, not a regex;
  separate alternatives with `|`; up to 200 chars) instead of the default error pattern.
- `rules.big_read.allow_globs`: files big_read never touches.

## How savings are measured

All numbers are **token-equivalents**: one uncached input token = 1, cache reads weighted 0.1 and
cache writes 1.25 by default (`rates.*`; set them to your provider's ratios). They are estimates from
metadata, not bills.

- Per API call: `P = input + cache_read + cache_write`, `E = input + 0.1·cache_read + 1.25·cache_write`.
- A rule hit removes `ΔT ≈ 0.25 × (chars before − chars after)` tokens from every later call of that
  chat until it ends or compacts, each weighted by that call's `E/P`. The first call after the hit
  is weighted as a cache write when it wrote cache.
- From that it subtracts the follow-up cost. **Enforce:** each later call that names the spill file
  or the clamped/blocked path costs one median call. **Observe:** nothing was changed, so the plugin
  charges a follow-up rate of 0.38 (measured on real terminal outputs over 8,000 chars: how often the
  fixed summary dropped a line the next step needed) and shows the range from that full penalty to
  none.
- Chat length compares each call after the cutoff with a fresh chat (median first-call size plus a
  3,000-token handoff), minus the cost of starting over. A negative result means a restart was not
  worth it for those chats.

The report reproduces from the raw log with no Hermes running:

```bash
python -m rtu.analytics <events dir> --days 14 --settings <profile home>/plugin-data/reduce-token-usage/settings.json
```

(run from the plugin folder; the events dir is `<profile home>/plugin-data/reduce-token-usage/events`;
without `--settings` the default rates are used). `--settings` reads the one file you name and does not
follow `scope`: for a profile set to shared, pass `<Hermes root>/plugin-data/reduce-token-usage/shared-settings.json`.

## Disclosure

**Network:** none. The plugin's code makes no network calls and starts no subprocesses or
background processes. No telemetry.

**What it reads**

- Hook arguments Hermes passes: tool names and arguments, every tool result (to measure its size and
  to add a note), terminal output (to measure and summarise it), per-call token usage and message
  counts, the conversation history Hermes passes before a turn (to count messages and find notes
  already added), compaction events.
- For big_read only: the size of the file a whole-file read targets on the local filesystem, and its
  line count (the file is read once to count lines, only under 20 MB, and counting stops after about
  one second). Network paths (`\\server\...`, `//...`, mapped network drives on Windows), PDFs, images and
  binary files are skipped, and so is everything when the terminal backend is not `local` (docker, ssh,
  modal, ...: the path names a file in that environment, not on this machine).
- Its own settings file, and its own event log. Only a profile set to shared (or a preview of switching
  to shared) also reads the shared settings file and, to name the profiles that share (on the settings
  page, in that preview and in an approval prompt), this plugin's settings file in each profile under
  `<Hermes root>/profiles/` (only the `scope` value is used). It writes no other profile's files.
- This profile's Hermes config (`terminal.backend`, through Hermes' own config loader).

**What it writes**

- `<profile home>/plugin-data/reduce-token-usage/settings.json`: this profile's rule modes,
  thresholds, rates, and its `scope`. For the default profile the profile home is the Hermes root.
- `<Hermes root>/plugin-data/reduce-token-usage/shared-settings.json`: only once a profile sets `scope`
  to `shared`; read by every profile that did. If either file is not valid JSON, it is reported on the
  settings page and copied to `<name>.broken-<time>` (next to it, never overwriting an earlier copy)
  before anything overwrites it.
- `<profile home>/plugin-data/reduce-token-usage/events/events.jsonl` (rotated at 5 MB; the active file
  plus 5 rotated files, up to about 30 MB): **metadata only** — event type, timestamps, session and
  tool-call ids, profile name, model/provider, token counts, sizes (chars, lines), tool name, rule,
  mode, action, the first word of a command big_output flagged, and the absolute path of a file
  big_read flagged. Never output text, file contents, prompts or full commands.
- Tool calls an `execute_code` script makes (no tool-call id) are left alone: no rule acts on them, no
  note rides on them, and they are not logged, because their results go to the script, not the model.
- `<profile home>/cache/scratch/reduce-token-usage/<id>.txt`: in **enforce** mode only, the full
  output of each summarised command, ANSI-stripped and passed through Hermes' redaction with
  `force=True` (secrets are masked even if you turned redaction off). If Hermes kept its own copy of
  the output, the summary points to that file and the plugin's copy is deleted. On each write the
  plugin deletes its own spill files older than 24 hours and keeps the folder under 200 MB.

**What it changes in a chat** (enforce mode only, per rule)

- big_output replaces what the model sees of a long terminal output with the summary.
- big_read changes a whole-file read's arguments to a clamped range (a `cat <file>` command is
  rewritten to `head -n <clamp_lines> -- <file>`), or blocks the call, and adds a note to the result.
- chat_length adds its note to the next tool result (or, if none comes, to the next turn's context)
  at each level.
- The settings tool asks Hermes for its approval prompt before it writes; the Desktop settings page
  writes when you click Apply.

## How it differs from other catalog plugins

- **tokenjuice**, **fail-shrink**, **ctxprune**, **progress-squash**: shrink tool output. Reduce
  Token Usage's big_output summary is simpler; what it adds is the measurement: observe mode first,
  then a per-rule net saving that charges the follow-up calls a summary causes, so you enforce only
  what pays off. It also covers whole-file reads and chat length.
- **chat-length**, **tidy-context**: long-chat notices and compaction tips. Here chat length is one
  rule among three, with a measured saving estimate for restarting after the cutoff.
- **token-lens**: detailed per-call token analytics and suggestions. Reduce Token Usage records less
  (metadata only) and ties every number to a rule you can switch on or off.
- **token-usage**: read-only totals from `state.db` (per model, per session, cost). Reduce Token Usage
  records its own events from hooks and turns them into per-rule savings you can act on.
- **agentread**: blocks printing secret files and, optionally, raw grep/find/cat over big folders.
  big_read targets whole-file reads of big files (`read_file` and the `cat` family), starts in observe
  mode, and clamps by default instead of blocking.
- **costguard**: a dollar budget brake. Reduce Token Usage never blocks work for spend; it removes
  bulk from the context.
- **data-lens**: replaces large CSV/JSON reads with structural maps. big_read works on any text file,
  clamps or blocks, and is measured.

## Known limits

- Savings are estimates (token-equivalents from character counts), labelled as such everywhere.
- The report reads only the window: a chat that started before the window can skew its baseline.
- The message count comes from the history Hermes passes before a turn and is usually one high (it
  counts the new user message).
- Rotation of the event log is coordinated across Hermes processes of the same Windows login session;
  a writer running in another session (for example a Windows service) is not covered.
- In enforce mode, another plugin that also rewrites terminal output may win; the plugin records a
  summary as applied only when its marker reaches the final result.
- If another plugin also asks Hermes for approval on the same settings call and is checked first,
  Hermes shows that plugin's prompt instead of this one. The settings tool still writes only the exact
  change this plugin computed, but you may not have seen it listed.
- Two settings changes in one parallel tool batch: only the last one prompted can be written; the
  other is refused and the agent calls again.
- big_read decides "local or not" from `terminal.backend` in the profile's config; a backend chosen
  another way (for example only through the `TERMINAL_ENV` variable, or a per-task device binding) is not
  seen, and big_read may then measure a host file of the same path (observe) or clamp the call (enforce).
- Backend changes load when Hermes/the gateway restarts; the Desktop half with a plugin rescan or an
  app restart.

## Development

```text
plugin.yaml          manifest
__init__.py          register(): hooks, tools, skill, Desktop RPC methods
rtu/settings.py      settings store (validation, atomic writes, reload on change)
rtu/events.py        event log (append, rotate, read)
rtu/rules.py         pure rule logic (summary, read clamp, chat-length notes)
rtu/hooks.py         hook callbacks
rtu/analytics.py     report formulas; also a CLI
rtu/tools.py         token_usage_report, token_usage_settings
rtu/rpc.py           Desktop RPC methods (plugin.reduce-token-usage.*)
skills/guide/        bundled skill
desktop/plugin.js    Desktop pages, nav row, palette commands
tests/               offline Python tests; tests/js/ node:test tests for the Desktop half
```

The tests are offline (no network, no real Hermes home; Hermes modules are faked). From the plugin
folder:

```bash
(cd tests && python -m pytest -q)
node --import ./tests/js/register.mjs --test tests/js/format.test.mjs   # Node 20.6+, one file per run
```

Validate the package the way the catalog does:

```bash
hermes plugins validate .
```

## License

MIT, see [LICENSE](LICENSE). Copyright (c) 2026 Ziad Osama El-Boshy.
