/**
 * Reduce Token Usage: Desktop half.
 *
 * Surfaces:
 *   - Settings -> Plugins -> Reduce Token Usage (ctx.registerSettingsPage; shared by the classic and the
 *     redesigned Settings): per-rule mode with its projected weekly saving, thresholds, rates.
 *   - "Token usage" page at /reduce-token-usage (ROUTES_AREA) with a SIDEBAR_NAV_AREA row, which the
 *     classic sidebar and the redesign rail both list.
 *   - Two command-palette rows.
 *
 * Data: the plugin's own Python RPC methods over the gateway socket (host.request
 * 'plugin.reduce-token-usage.<name>', served by rtu/rpc.py). Every settings change goes
 * settings.preview (diff shown) -> settings.apply. Numbers are token-equivalents (estimates from
 * metadata, not bills). The event log and report are per profile; settings are per profile too unless a
 * profile opts into the shared settings (Scope tile; every save then names the profiles it reaches).
 *
 * Styling: one scoped stylesheet (<style id="rtu-styles">, every class prefixed rtu-), injected in
 * register() and removed on dispose. Theme tokens only (var(--ui-*)), so both shells, light and dark mode
 * and every theme/accent reskin it; layout follows the page width through container queries.
 */
import {
  Button, Codicon, EmptyState, ErrorState, Input, PALETTE_AREA, ROUTES_AREA, SETTINGS_PLUGINS_AREA,
  SIDEBAR_NAV_AREA, Textarea, cn, host, pluginSettingsHref, queryClient, useQuery,
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'
import { useEffect, useRef, useState, useSyncExternalStore } from 'react'

const ID = 'reduce-token-usage'
const ROUTE = '/reduce-token-usage'
const REPORT_KEY = ['rtu-report']
const SUMMARY_KEY = ['rtu-events-summary']
const SETTINGS_KEY = ['rtu-settings']
const DAY_OPTIONS = [7, 14, 30]
const DEFAULT_DAYS = 14
const FEW_EVENTS = 5
const COUNT_UP_MS = 900
const MODES = ['off', 'observe', 'enforce']
const MODE_ICONS = { off: 'circle-slash', observe: 'eye', enforce: 'zap', clamp: 'fold', block: 'circle-slash' }
const RULE_NAMES = { big_output: 'Big output', big_read: 'Big read', chat_length: 'Chat length' }
const RULE_HELP = {
  big_output: 'Terminal output above the size limit is replaced by a short summary (head, error lines, tail). The full output stays in a redacted scratch file. "# full-output" in a command skips it.',
  big_read: 'A whole-file read (read_file without offset or limit, or a plain cat) of a big file is clamped to its first lines or blocked.',
  chat_length: 'A one-time note at the warn level and a wrap-up note at the cutoff suggesting a fresh chat. Subagents have their own mode and only ever get warnings.',
}
const MODE_HELP = 'Off: nothing. Observe: log what the rule would do, change nothing. Enforce: act and log.'
const UNITS = 'Token-equivalents: one uncached input token = 1; cache reads and writes weighted by the rates. Estimates from metadata, not exact bills.'

// ── active profile ───────────────────────────────────────────────────────────────
// host.state.profile = the profile the page is used for (Hermes >= 1.0.3: the focused chat's owner). host.request
// goes to the window socket's home, so every RPC names that profile (`profile` param): the gateway routes a
// host-scoped call to it, and our backend refuses a call that reached another profile.
const NO_PROFILE = { get: () => '', listen: () => () => {} }
function profileAtom() {
  const a = host.state?.profile
  return a && typeof a.get === 'function' && typeof a.listen === 'function' ? a : NO_PROFILE
}
const subscribeProfile = cb => profileAtom().listen(cb)
const currentProfile = () => String(profileAtom().get() || '')
const useProfile = () => useSyncExternalStore(subscribeProfile, currentProfile)

// ── formatting ────────────────────────────────────────────────────────────────

const MINUS = '\u2212'

/** Token-equivalents with k / M; negative values get a real minus sign. */
function fmtTok(n) {
  const v = Number(n)
  if (n === null || n === undefined || n === '' || !Number.isFinite(v)) return '—'
  const a = Math.abs(v)
  let s
  if (a < 1000) s = String(Math.round(a))
  else if (a < 10_000) s = `${(a / 1000).toFixed(1).replace(/\.0$/, '')}k`
  else if (a < 999_500) s = `${Math.round(a / 1000)}k`
  else if (a < 100_000_000) s = `${(a / 1e6).toFixed(1).replace(/\.0$/, '')}M`
  else s = `${Math.round(a / 1e6)}M`
  return v < 0 && s !== '0' ? `${MINUS}${s}` : s
}

/** "low to high"; one value when both ends agree (enforce rows). */
function fmtRange(range) {
  if (!Array.isArray(range) || range.length !== 2) return '—'
  const [lo, hi] = range
  return fmtTok(lo) === fmtTok(hi) ? fmtTok(lo) : `${fmtTok(lo)} to ${fmtTok(hi)}`
}

/** "range a–b", or '' when both ends agree at display precision (nothing worth a second number). */
function rangeLabel(range) {
  if (!Array.isArray(range) || range.length !== 2) return ''
  const [lo, hi] = range.map(fmtTok)
  return lo === hi || lo === '—' || hi === '—' ? '' : `range ${lo}\u2013${hi}`
}

function fmtCount(n) {
  const v = Number(n)
  return Number.isFinite(v) ? Math.round(v).toLocaleString('en-US') : '—'
}

/** "1 long session", "3 long sessions". */
function plural(n, one, many = `${one}s`) {
  const v = Math.round(Number(n))
  return `${fmtCount(n)} ${v === 1 ? one : many}`
}

function fmtBytes(n) {
  const v = Number(n)
  if (!Number.isFinite(v) || v < 0) return '—'
  if (v < 1024) return `${v} B`
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`
  return `${(v / 1024 / 1024).toFixed(1)} MB`
}

function fmtTs(iso) {
  if (typeof iso !== 'string' || !iso) return '—'
  return `${iso.slice(0, 16).replace('T', ' ')} UTC`
}

/** 'neg' | 'pos' | 'zero' for colouring a saving. */
function tone(n) {
  const v = Number(n)
  if (!Number.isFinite(v) || Math.round(v) === 0) return 'zero'
  return v < 0 ? 'neg' : 'pos'
}

const TONE_CLASS = { neg: 'rtu-neg', pos: 'rtu-pos', zero: 'rtu-zero' }
const num = v => (Number.isFinite(Number(v)) ? Number(v) : 0)

// ── advice (contract §5: enforce only when the LOW end of weekly_range is positive) ──

function adviceFor(rule) {
  if (!rule || typeof rule !== 'object') return { kind: 'none', label: '' }
  const events = Number(rule.events) || 0
  const [lo, hi] = Array.isArray(rule.weekly_range) ? rule.weekly_range.map(Number) : [NaN, NaN]
  if (!events) return { kind: 'none', label: 'No events yet' }
  const weak = events < FEW_EVENTS ? ' (few events, weak evidence)' : ''
  if (rule.rule === 'chat_length') {
    // events = sessions over the cutoff; the saving is what a fresh chat there would have saved, in any
    // mode (same wording as rtu/tools.py advice), so it never says whether enforce "is paying off".
    const wk = Number(rule.weekly_projection)
    const neg = Number(rule.net_negative_events) || 0
    return wk > 0
      ? { kind: 'keep', label: `A fresh chat after the cutoff would save ~${fmtTok(wk)} token-eq/week over ${plural(events, 'long session')}${neg ? `; restart not worth it in ${fmtCount(neg)}` : ''}${weak}` }
      : { kind: 'keep', label: `Restart not worth it here (~${fmtTok(wk)} token-eq/week over ${plural(events, 'session')})${weak}` }
  }
  if (rule.mode === 'enforce') {
    return lo < 0
      ? { kind: 'observe', label: `Costs more than it saves: consider observe${weak}` }
      : { kind: 'keep', label: `Enforce is paying off${weak}` }
  }
  if (lo > 0) return { kind: 'enforce', label: `Worth enforcing: positive even with the full follow-up penalty${weak}` }
  if (hi > 0) return { kind: 'keep', label: `Keep observe: turns negative with the full follow-up penalty${weak}` }
  return { kind: 'keep', label: `Would not save tokens: keep observe or turn it off${weak}` }
}

/** Status badge of a rule card: { tone: info|good|warn|bad|off, label }. */
function ruleBadge(rule) {
  if (!rule || rule.mode === 'off') return { tone: 'off', label: 'Off' }
  const events = Number(rule.events) || 0
  if (adviceFor(rule).kind === 'observe') return { tone: 'bad', label: 'Losing tokens' }
  if (events > 0 && events < FEW_EVENTS) return { tone: 'warn', label: 'Weak evidence' }
  return rule.mode === 'enforce' ? { tone: 'good', label: 'Enforcing' } : { tone: 'info', label: 'Observing' }
}

/** Projection chip on a settings tile: { tone: accent|pos|neg, text, advice }. */
function impactFor(rule, { error = false, days = DEFAULT_DAYS } = {}) {
  if (error) return { tone: 'accent', text: 'Projection unavailable', advice: '' }
  if (!rule) return { tone: 'accent', text: 'Loading projection…', advice: '' }
  if (!(Number(rule.events) > 0)) return { tone: 'accent', text: 'No events yet · the projection appears after the first one', advice: '' }
  const wk = Number(rule.weekly_projection)
  const range = rangeLabel(rule.weekly_range)
  return {
    tone: tone(wk) === 'zero' ? 'accent' : tone(wk),
    text: `\u2248 ${fmtTok(wk)} token-eq / week${range ? ` · ${range}` : ''} · last ${days} days`,
    advice: adviceFor(rule).label,
  }
}

/** Ring-gauge share of each rule in the positive weekly total: { rule: 0..1 }. */
function gaugeFracs(rules) {
  const list = Array.isArray(rules) ? rules : []
  const total = list.reduce((s, r) => s + Math.max(0, num(r?.weekly_projection)), 0)
  return Object.fromEntries(list.map(r => [r?.rule, total > 0 ? Math.max(0, num(r?.weekly_projection)) / total : 0]))
}

/** Hero number: the summed weekly projection of every rule, and the evidence behind it. */
function heroTotals(rules) {
  const list = Array.isArray(rules) ? rules : []
  return {
    weekly: list.reduce((s, r) => s + num(r?.weekly_projection), 0),
    events: list.reduce((s, r) => s + num(r?.events), 0),
  }
}

/** "N legacy rows imported from an older log (M in this window), not counted in savings" or ''. */
function legacyLine(report, summary) {
  const inWin = num(report?.legacy?.rows)
  const total = Number(summary?.legacy_rows)
  const all = Number.isFinite(total) && total >= inWin ? total : inWin
  if (!all) return ''
  let s = `${plural(all, 'legacy row')} imported from an older log (${fmtCount(inWin)} in this window), not counted in savings`
  const removed = num(report?.legacy?.est_tokens_removed)
  if (Math.round(removed) > 0) s += ` · about ${fmtTok(removed)} tokens removed (legacy estimate)`
  return s
}

// ── count-up and chart helpers ────────────────────────────────────────────────

const easeOut = k => 1 - Math.pow(1 - Math.min(1, Math.max(0, k)), 3)

/** Value shown `elapsed` ms into a count-up to `to`. */
function countFrame(to, elapsed, duration = COUNT_UP_MS) {
  const v = num(to)
  if (!(duration > 0) || elapsed >= duration) return v
  return v * easeOut(num(elapsed) / duration)
}

const r1 = x => Math.round(x * 10) / 10

/** Bars = rule events (live + legacy) per day, line/area = token_eq per day, in a w x h viewBox. */
function chartModel(daily, { w = 640, h = 150, pt = 12, pb = 2 } = {}) {
  const days = Array.isArray(daily) ? daily.filter(d => d && typeof d === 'object') : []
  const n = days.length
  if (!n) return { n: 0, w, h, bars: [], points: [], line: '', area: '', maxBar: 0, maxEq: 0 }
  const vals = days.map(d => ({ bar: Math.max(0, num(d.rule_events)) + Math.max(0, num(d.legacy_events)), eq: Math.max(0, num(d.token_eq)) }))
  const maxBar = Math.max(...vals.map(v => v.bar))
  const maxEq = Math.max(...vals.map(v => v.eq))
  const bw = w / n
  const ih = h - pt - pb
  const base = h - pb
  const bars = vals.map((v, i) => {
    const bh = maxBar > 0 ? (ih * v.bar) / maxBar : 0
    return { i, x: r1(i * bw + bw * 0.2), w: r1(bw * 0.6), y: r1(base - bh), h: r1(bh) }
  })
  const points = vals.map((v, i) => [r1(i * bw + bw / 2), r1(maxEq > 0 ? pt + ih * (1 - v.eq / maxEq) : base)])
  const line = points.map((p, i) => `${i ? 'L' : 'M'}${p[0]} ${p[1]}`).join(' ')
  const area = `${line} L${points[n - 1][0]} ${base} L${points[0][0]} ${base} Z`
  return { n, w, h, bars, points, line, area, maxBar, maxEq }
}

/** Day labels under the chart: 'MM-DD' every k-th day counted back from the newest, '' elsewhere. */
function dayLabels(daily) {
  const days = Array.isArray(daily) ? daily : []
  const n = days.length
  const k = n <= 8 ? 1 : n <= 16 ? 2 : Math.ceil(n / 8)
  return days.map((d, i) => ((n - 1 - i) % k === 0 ? String(d?.date || '').slice(5) : ''))
}

/** Tooltip text for one day. */
function dayTip(d) {
  if (!d || typeof d !== 'object') return ''
  const calls = num(d.api_calls)
  const parts = [calls ? `${fmtTok(d.token_eq)} token-eq · ${plural(calls, 'API call')}` : 'no API calls',
    plural(num(d.rule_events), 'rule event')]
  if (num(d.legacy_events)) parts.push(`${fmtCount(d.legacy_events)} legacy`)
  return `${d.date || '—'} · ${parts.join(' · ')}`
}

const tipAlign = (i, n) => (n > 2 && i < n * 0.15 ? 'start' : n > 2 && i > n * 0.85 - 1 ? 'end' : 'center')

// ── settings fields, draft, dotted-key payloads ─────────────────────────────────

/** Every editable setting on the page, by its dotted key (same keys as the settings tool). `slider` is the
 *  slider's span only: the number box beside it accepts any value inside min/max validation. */
const FIELDS = [
  { key: 'rules.big_output.mode', kind: 'mode', label: 'Mode' },
  { key: 'rules.big_output.min_chars', kind: 'int', min: 0, label: 'Trigger above (chars)', slider: { min: 1000, max: 50000, step: 500 } },
  { key: 'rules.big_output.max_line_chars', kind: 'int', min: 20, label: 'Max line length (chars)', slider: { min: 80, max: 2000, step: 10 } },
  { key: 'rules.big_output.head_lines', kind: 'int', min: 0, max: 10000, label: 'Head lines', slider: { min: 0, max: 200, step: 1 } },
  { key: 'rules.big_output.match_lines', kind: 'int', min: 0, max: 10000, label: 'Matching lines', slider: { min: 0, max: 200, step: 1 } },
  { key: 'rules.big_output.tail_lines', kind: 'int', min: 0, max: 10000, label: 'Tail lines', slider: { min: 0, max: 200, step: 1 } },
  { key: 'rules.big_read.mode', kind: 'mode', label: 'Mode' },
  { key: 'rules.big_read.min_lines', kind: 'int', min: 1, label: 'Trigger above (lines)', slider: { min: 100, max: 5000, step: 50 } },
  { key: 'rules.big_read.enforce_action', kind: 'choice', options: ['clamp', 'block'], label: 'Enforce action' },
  { key: 'rules.big_read.clamp_lines', kind: 'int', min: 1, label: 'Clamp to (lines)', slider: { min: 50, max: 2000, step: 10 } },
  { key: 'rules.big_read.allow_globs', kind: 'globs', label: 'Never touch (globs, one per line)' },
  { key: 'rules.chat_length.mode', kind: 'mode', label: 'Mode' },
  { key: 'rules.chat_length.warn_messages', kind: 'int', min: 1, label: 'Warn at (messages)', slider: { min: 20, max: 400, step: 5 } },
  { key: 'rules.chat_length.cutoff_messages', kind: 'int', min: 1, label: 'Wrap-up note at (messages)', slider: { min: 40, max: 500, step: 5 } },
  { key: 'rules.chat_length.prompt_token_threshold', kind: 'optint', label: 'Wrap up above (tokens)', placeholder: 'Off', slider: { min: 0, max: 1_000_000, step: 10_000 } },
  { key: 'rules.chat_length.subagent_mode', kind: 'mode', label: 'Subagent notes', help: 'Subagents only ever get warnings, never a stop.', modeLabels: { enforce: 'Send' }, modeIcons: { enforce: 'send' } },
  { key: 'rules.chat_length.subagent_warn_messages', kind: 'int', min: 1, label: 'Subagent first warning (messages)', slider: { min: 50, max: 600, step: 10 } },
  { key: 'rules.chat_length.subagent_second_warn_messages', kind: 'int', min: 1, label: 'Subagent second warning (messages)', slider: { min: 100, max: 800, step: 10 } },
  { key: 'rates.cache_read', kind: 'num', min: 0, max: 100, label: 'Cache read weight', slider: { min: 0, max: 1, step: 0.01 } },
  { key: 'rates.cache_write', kind: 'num', min: 0, max: 100, label: 'Cache write weight', slider: { min: 0.5, max: 3, step: 0.05 } },
  { key: 'rates.tokens_per_char', kind: 'num', min: 0, max: 10, label: 'Tokens per char', slider: { min: 0.1, max: 1, step: 0.01 } },
  { key: 'rates.followup_rate', kind: 'num', min: 0, max: 1, label: 'Follow-up rate (0 to 1)', slider: { min: 0, max: 1, step: 0.01 } },
]
const FIELD_BY_KEY = Object.fromEntries(FIELDS.map(f => [f.key, f]))

/** Fields under a rule's tile; its main mode sits in the tile header, other mode fields (subagent notes) stay. */
const sectionFields = rule => FIELDS.filter(f => f.key.startsWith(`rules.${rule}.`) && f.key !== `rules.${rule}.mode`)

function getPath(obj, key) {
  return key.split('.').reduce((o, k) => (o && typeof o === 'object' ? o[k] : undefined), obj)
}

/** Leaves of a nested object as dotted keys (arrays are leaves, like the Python side). */
function flatten(obj, prefix = '') {
  const out = {}
  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return prefix ? { [prefix]: obj } : out
  for (const [k, v] of Object.entries(obj)) {
    const p = prefix ? `${prefix}.${k}` : k
    if (v && typeof v === 'object' && !Array.isArray(v)) Object.assign(out, flatten(v, p))
    else out[p] = v
  }
  return out
}

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b)

/** Form text for every field, from the current settings. */
function draftFrom(settings) {
  const d = {}
  for (const f of FIELDS) {
    const v = getPath(settings, f.key)
    if (f.kind === 'globs') d[f.key] = Array.isArray(v) ? v.join('\n') : ''
    else d[f.key] = v === null || v === undefined ? '' : String(v)
  }
  return d
}

/** One form value -> the JSON value the RPC expects, or an error text. */
function parseField(field, raw) {
  const s = typeof raw === 'string' ? raw.trim() : raw
  const range = v => {
    if (field.min !== undefined && v < field.min) return { error: `${field.label}: at least ${field.min}` }
    if (field.max !== undefined && v > field.max) return { error: `${field.label}: at most ${field.max}` }
    return { value: v }
  }
  switch (field.kind) {
    case 'mode':
      return MODES.includes(s) ? { value: s } : { error: `${field.label}: off, observe or enforce` }
    case 'choice':
      return field.options.includes(s) ? { value: s } : { error: `${field.label}: ${field.options.join(' or ')}` }
    case 'int':
      return /^\d+$/.test(String(s)) ? range(parseInt(s, 10)) : { error: `${field.label}: a whole number` }
    case 'optint':
      if (s === '' || s === null || s === undefined) return { value: null }
      return /^\d+$/.test(String(s)) && parseInt(s, 10) > 0 ? { value: parseInt(s, 10) } : { error: `${field.label}: a positive whole number or empty` }
    case 'num': {
      const v = Number(s)
      return s !== '' && Number.isFinite(v) ? range(v) : { error: `${field.label}: a number` }
    }
    case 'globs':
      return { value: String(s || '').split(/\r?\n/).map(g => g.trim()).filter(Boolean) }
    default:
      return { error: `${field.key}: unknown field` }
  }
}

// ── slider <-> number box ─────────────────────────────────────────────────────

const stepDecimals = step => { const s = String(step); const i = s.indexOf('.'); return i < 0 ? 0 : s.length - i - 1 }

/** Slider position for the form text: clamped to the slider span; empty or invalid text sits at its min. */
function sliderValue(field, raw) {
  const s = field?.slider
  if (!s) return null
  const t = String(raw ?? '').trim()
  const v = Number(t)
  if (t === '' || !Number.isFinite(v)) return s.min
  return Math.min(s.max, Math.max(s.min, v))
}

/** Filled share of the slider track, 0..100. */
function sliderPct(field, raw) {
  const s = field?.slider
  if (!s || !(s.max > s.min)) return 0
  return ((sliderValue(field, raw) - s.min) / (s.max - s.min)) * 100
}

/** Slider value -> form text (whole numbers for int fields, step precision for num, 0 = off for optint). */
function fromSlider(field, value) {
  const s = field.slider
  let x = Number(value)
  if (!Number.isFinite(x)) x = s.min
  x = Math.min(s.max, Math.max(s.min, x))
  if (field.kind === 'optint' && x <= 0) return ''
  if (field.kind === 'num') return String(Number(x.toFixed(stepDecimals(s.step))))
  return String(Math.round(x))
}

/** A typed value outside the slider span (still valid if parseField accepts it). */
function beyondSlider(field, raw) {
  const s = field?.slider
  const t = String(raw ?? '').trim()
  if (!s || t === '' || !Number.isFinite(Number(t))) return false
  return Number(t) < s.min || Number(t) > s.max
}

/** Dotted-key changes between the saved settings and the form (only fields that differ). */
function buildChanges(settings, draft) {
  const changes = {}
  const errors = []
  for (const f of FIELDS) {
    if (!(f.key in (draft || {}))) continue
    const r = parseField(f, draft[f.key])
    if (r.error) { errors.push(r.error); continue }
    if (!same(r.value, getPath(settings, f.key))) changes[f.key] = r.value
  }
  return { changes, errors }
}

/** Dotted-key changes that put every setting back to its default (version, scope and unknown keys left alone:
 *  scope is not a value to reset, and it must change on its own). */
function resetChanges(settings, defaults) {
  const changes = {}
  for (const [key, value] of Object.entries(flatten(defaults))) {
    if (key === 'version' || key === 'scope') continue
    if (!same(getPath(settings, key), value)) changes[key] = value
  }
  return changes
}

// ── scope (per profile by default; sharing is an opt-in per profile) ─────────────

const SCOPES = ['profile', 'shared']
const SCOPE_LABELS = { profile: 'This profile', shared: 'Shared' }
const SCOPE_ICONS = { profile: 'account', shared: 'organization' }
const scopeChange = scope => ({ scope })
/** The scope a change set switches to (a scope change is always on its own), or null. */
const scopeOf = changes => (changes && SCOPES.includes(changes.scope) ? changes.scope : null)

const UNKNOWN_SHARERS = 'every profile set to shared'  // rtu/settings.py UNKNOWN_SHARERS

/** "1 profile: a" / "3 profiles: a, b, c"; the backend's "cannot list" marker as is; '' when empty/unknown. */
function profileList(names) {
  if (!Array.isArray(names) || !names.length) return ''
  if (names.length === 1 && names[0] === UNKNOWN_SHARERS) return UNKNOWN_SHARERS
  return `${plural(names.length, 'profile')}: ${names.join(', ')}`
}

/** The scope tile's description, from settings.get (scope, applies_to, shared_by; shared_by is null when this
 *  profile does not share: other profiles' files are only read after the opt-in). */
function scopeText(data) {
  if (data?.scope === 'shared') {
    const who = profileList(data.applies_to)
    return `This profile uses the shared settings. Saving here changes them for ${who || UNKNOWN_SHARERS}. Switch back to use this profile's own settings again.`
  }
  const who = profileList(data?.shared_by)
  return `These settings apply to this profile only.${who ? ` Shared settings are used by ${who}.` : ''} Choose Shared to use one set of rules across every profile that opts in (the review lists them).`
}

const modeChange = (rule, mode) => ({ [`rules.${rule}.mode`]: mode })
const rpcMethod = name => `plugin.${ID}.${name}`
/** params + `profile` (the profile the page shows), left out when the host gives none. */
const withProfile = (params, profile) => (profile ? { ...params, profile } : params)
const previewPayload = (changes, profile = '') => withProfile({ changes }, profile)
const applyPayload = (changes, expect, profile = '') => withProfile({ changes, expect }, profile)

/** Readable label of a dotted settings key. */
function labelFor(key) {
  if (key === 'scope') return 'Scope'
  const f = FIELD_BY_KEY[key]
  const rule = String(key).split('.')[1]
  return f ? (key.startsWith('rules.') ? `${RULE_NAMES[rule] || rule}: ${f.label}` : `Rates: ${f.label}`) : key
}

/** "rules.big_read.mode: \"observe\" -> \"enforce\"" -> parts for display. */
const unquote = s => (/^"[^"]*"$/.test(s) ? s.slice(1, -1) : s)

/** Every non-printable or non-ASCII character as \uXXXX (like the approval prompt's _plain), so a bidi
 * override in a value can never reorder the review text. */
const escapeText = s => String(s).replace(/[^\x20-\x7e]/g, c => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'))

/** Fallback only (reviewRows prefers structured items). indexOf-based, so it is linear on any input. */
function parseDiffLine(line) {
  const s = String(line)
  const colon = s.indexOf(': ')
  const arrow = s.lastIndexOf(' -> ')
  if (colon <= 0 || arrow < colon + 1) return { key: '', label: escapeText(s), from: '', to: '' }
  const key = s.slice(0, colon)
  return { key, label: labelFor(key), from: escapeText(unquote(s.slice(colon + 2, arrow))), to: escapeText(unquote(s.slice(arrow + 4))) }
}

/** A review value: strings as they are, anything else as JSON (lists show every item); always escaped. */
const diffValue = v => escapeText(typeof v === 'string' ? v : JSON.stringify(v ?? null))

/** Review rows: the preview's structured items (a value may contain " -> "); diff lines only as a fallback. */
function reviewRows(pending) {
  const items = Array.isArray(pending?.items) ? pending.items : null
  if (items && items.length === (pending.diff || []).length) {
    return items.map(it => ({ key: String(it.key), label: labelFor(String(it.key)), from: diffValue(it.from), to: diffValue(it.to) }))
  }
  return (pending?.diff || []).map(parseDiffLine)
}

const showValue = v => (v === null || v === undefined || v === '' ? 'off' : Array.isArray(v) ? plural(v.length, 'glob') : String(v))

/** Save-bar summary of unsaved changes: the first `max` as "Label old → new", then "+N more". */
function changeSummary(settings, changes, max = 2) {
  const keys = Object.keys(changes || {})
  const shown = keys.slice(0, max).map(k => `${labelFor(k)} ${showValue(getPath(settings, k))} \u2192 ${showValue(changes[k])}`)
  return shown.join('; ') + (keys.length > max ? ` +${keys.length - max} more` : '')
}

// ── RPC ───────────────────────────────────────────────────────────────────────

class RpcError extends Error {
  constructor(message, errors = []) { super(message); this.errors = errors }
}

/** host.request to our own Python half, for the profile the page shows; ok:false becomes a thrown RpcError. */
async function rpc(name, params = {}, profile = currentProfile()) {
  const res = await host.request(rpcMethod(name), withProfile(params, profile))
  if (!res || typeof res !== 'object') throw new RpcError('No answer from the Reduce Token Usage backend')
  if (res.ok === false) {
    const errors = Array.isArray(res.errors) ? res.errors : []
    throw new RpcError(res.error || errors.join('; ') || 'Request failed', errors)
  }
  checkServed(res, profile)
  return res
}

/** The backend answers with the profile that served the call; a different one is never shown or written. */
function checkServed(res, profile) {
  if (profile && typeof res?.profile === 'string' && res.profile && res.profile !== profile) {
    throw new RpcError(`This page is for profile ${profile}, but profile ${res.profile} answered. Nothing was changed; reload the page.`)
  }
}

const UNREACHABLE = 'Reduce Token Usage backend not reachable. Enable it with: hermes plugins enable reduce-token-usage, then restart Hermes.'

function errorText(e) {
  if (e && typeof e === 'object' && e.code === -32601) return UNREACHABLE
  const msg = String(e?.message || e || '')
  if (!msg) return 'Something went wrong'
  if (/-32601|method not found|unknown method|no such method|gateway unavailable/i.test(msg)) return UNREACHABLE
  if (/profile_mismatch|profile_not_served|profile_starting/i.test(msg)) return `This window cannot reach that profile's backend (${msg}). Nothing was read or changed; open the page from a window of that profile, or focus one of its chats.`
  return msg
}

/** Preview one change set for `profile`: never writes. Returns what the review panel shows. */
async function previewChanges(changes, call = host.request, profile = currentProfile()) {
  if (!changes || !Object.keys(changes).length) return { changes: {}, diff: [], errors: [], empty: true, profile }
  const res = await call(rpcMethod('settings.preview'), previewPayload(changes, profile))
  if (!res || typeof res !== 'object') throw new RpcError('No answer from the Reduce Token Usage backend')
  const errors = Array.isArray(res.errors) ? res.errors : []
  if (res.ok === false && !errors.length) throw new RpcError(res.error || 'Preview failed')
  checkServed(res, profile)
  const diff = Array.isArray(res.diff) ? res.diff : []
  const items = Array.isArray(res.items) ? res.items : null
  const appliesTo = Array.isArray(res.applies_to) ? res.applies_to : null
  const digest = typeof res.digest === 'string' ? res.digest : ''
  return { changes, diff, items, errors, empty: !errors.length && !diff.length, appliesTo, digest, profile }
}

/** Apply exactly the previewed change set to the profile it was reviewed for (the backend checks it against the
 *  preview's digest, which names the change set, the profiles it reaches and the target file, so anything that
 *  moved since the review is refused); refuses a preview with errors or nothing to change, or one made for
 *  another profile than the page shows now. */
async function applyPending(pending, call = host.request) {
  if (!pending || pending.empty || (pending.errors || []).length) throw new RpcError('Nothing to apply: preview first')
  if (pending.profile !== undefined && pending.profile !== currentProfile()) {
    throw new RpcError('The profile changed since this review: nothing was saved. Review the change again.')
  }
  const res = await call(rpcMethod('settings.apply'), applyPayload(pending.changes, pending.digest, pending.profile || ''))
  if (!res || res.ok === false) throw new RpcError(res?.error || 'Could not apply', res?.errors || [])
  checkServed(res, pending.profile || '')
  return res
}

// ── page state ────────────────────────────────────────────────────────────────

/** 'loading' | 'error' | 'empty' (no events at all) | 'quiet' (none in this window) | 'ready'. */
function pageState({ report, summary, error, loading }) {
  if (error && !report) return 'error'
  if (!report) return loading === false ? 'error' : 'loading'
  if (summary && Number(summary.rows) === 0) return 'empty'
  if (!Number(report?.window?.rows)) return summary ? 'quiet' : 'empty'
  return 'ready'
}

function topUncovered(report, n = 5) {
  return (report?.breakdowns?.by_tool || []).filter(t => !t.covered_by).slice(0, n)
}

function ruleRows(report) {
  const advice = Array.isArray(report?.advice) ? report.advice : []
  return (report?.rules || []).map((r, i) => ({ ...r, advice_text: advice[i] || '' }))
}

async function invalidateAll() {
  await queryClient.invalidateQueries({ queryKey: SETTINGS_KEY })
  await queryClient.invalidateQueries({ queryKey: REPORT_KEY })
}

// ── scoped stylesheet ─────────────────────────────────────────────────────────

const STYLE_ID = 'rtu-styles'
const CSS = `
.rtu-root{container:rtu/inline-size;color:var(--ui-text-primary);
  --rtu-warn:var(--ui-status-warning,var(--ui-yellow));
  --rtu-glow:0 0 0 1px color-mix(in srgb,var(--ui-accent) 25%,transparent),0 20px 60px -20px color-mix(in srgb,var(--ui-accent) 55%,transparent);
  --rtu-glow-sm:0 6px 20px color-mix(in srgb,var(--ui-accent) 40%,transparent);
  --rtu-text-glow:0 0 40px color-mix(in srgb,var(--ui-accent) 45%,transparent);
  --rtu-tint-a:color-mix(in srgb,var(--ui-accent) 32%,transparent);
  --rtu-tint-b:color-mix(in srgb,var(--ui-blue) 16%,transparent);
  --rtu-blur:10px;--rtu-blur-sm:5px}
:root:not(.dark) .rtu-root{
  --rtu-glow:0 0 0 1px color-mix(in srgb,var(--ui-accent) 18%,transparent),0 10px 28px -18px color-mix(in srgb,var(--ui-accent) 35%,transparent);
  --rtu-glow-sm:0 2px 8px color-mix(in srgb,var(--ui-accent) 22%,transparent);
  --rtu-text-glow:none;
  --rtu-tint-a:color-mix(in srgb,var(--ui-accent) 13%,transparent);
  --rtu-tint-b:color-mix(in srgb,var(--ui-blue) 7%,transparent);
  --rtu-blur:3px;--rtu-blur-sm:2px}
.rtu-scroll{height:100%;overflow-y:auto}
.rtu-page{max-width:1120px;margin:0 auto;padding:24px 28px 40px}
.rtu-num{font-variant-numeric:tabular-nums}
.rtu-pos{color:var(--ui-green)}.rtu-neg{color:var(--ui-red)}.rtu-zero{color:var(--ui-text-tertiary)}
.rtu-caption{font-size:12px;color:var(--ui-text-tertiary)}
.rtu-code{font-family:var(--font-mono,monospace);font-size:12.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.rtu-empty{font-size:12.5px;color:var(--ui-text-tertiary);padding:10px 0}

.rtu-head{display:grid;gap:10px;margin-bottom:20px}
@container rtu (min-width:720px){.rtu-head{padding-right:150px}}
.rtu-title{margin:0;font-size:34px;font-weight:700;line-height:1.05;letter-spacing:.02em;text-transform:uppercase;
  background:linear-gradient(90deg,var(--ui-text-primary),color-mix(in srgb,var(--ui-accent) 75%,var(--ui-text-primary)) 60%,color-mix(in srgb,var(--ui-blue) 70%,var(--ui-text-primary)));
  -webkit-background-clip:text;background-clip:text;color:transparent}
.rtu-toolbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.rtu-chips{display:inline-flex;gap:4px;padding:4px;border-radius:999px;background:color-mix(in srgb,var(--ui-base) 4%,transparent);border:1px solid var(--ui-stroke-tertiary)}
.rtu-chip{border:0;background:none;padding:5px 14px;border-radius:999px;font:inherit;font-size:12.5px;font-weight:600;color:var(--ui-text-tertiary);cursor:pointer;transition:background .15s,color .15s,box-shadow .15s}
.rtu-chip:hover{color:var(--ui-text-primary)}
.rtu-chip[aria-pressed=true]{background:color-mix(in srgb,var(--ui-accent) 24%,transparent);color:var(--ui-text-primary);box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--ui-accent) 55%,transparent),var(--rtu-glow-sm)}
.rtu-chip:focus-visible,.rtu-mode:focus-visible{outline:2px solid var(--ui-accent);outline-offset:2px}

.rtu-hero{position:relative;overflow:hidden;border-radius:20px;padding:24px 26px 14px;box-shadow:var(--rtu-glow);
  border:1px solid color-mix(in srgb,var(--ui-accent) 22%,var(--ui-stroke-secondary));
  background:radial-gradient(120% 140% at 0% 0%,var(--rtu-tint-a),transparent 55%),radial-gradient(90% 120% at 100% 100%,var(--rtu-tint-b),transparent 60%),var(--ui-bg-card)}
.rtu-hero::after{content:"";position:absolute;inset:0;pointer-events:none;
  background-image:linear-gradient(color-mix(in srgb,var(--ui-base) 4%,transparent) 1px,transparent 1px),linear-gradient(90deg,color-mix(in srgb,var(--ui-base) 4%,transparent) 1px,transparent 1px);
  background-size:28px 28px;-webkit-mask-image:linear-gradient(180deg,var(--ui-base),transparent 80%);mask-image:linear-gradient(180deg,var(--ui-base),transparent 80%)}
.rtu-hero-top{position:relative;z-index:1;display:flex;flex-wrap:wrap;justify-content:space-between;gap:20px}
.rtu-eyebrow{font-size:11px;letter-spacing:.14em;text-transform:uppercase;font-weight:700;color:color-mix(in srgb,var(--ui-accent) 70%,var(--ui-text-primary))}
.rtu-big{font-size:72px;font-weight:700;line-height:1;margin:8px 0 6px;letter-spacing:-.02em;text-shadow:var(--rtu-text-glow);font-variant-numeric:tabular-nums}
.rtu-big small{font-size:18px;font-weight:400;letter-spacing:0;color:var(--ui-text-secondary);margin-left:8px;text-shadow:none}
.rtu-sub{font-size:13.5px;color:var(--ui-text-secondary)}
.rtu-warn-text{color:var(--rtu-warn)}
.rtu-stats{display:grid;grid-template-columns:repeat(2,minmax(120px,auto));gap:10px 26px;align-content:center}
.rtu-stat{font-size:12px;color:var(--ui-text-tertiary)}
.rtu-stat b{display:block;font-size:22px;font-weight:600;color:var(--ui-text-primary);font-variant-numeric:tabular-nums}
.rtu-stat small{font-size:11px}
.rtu-chart{position:relative;z-index:1;margin-top:12px}
.rtu-legend{display:flex;flex-wrap:wrap;gap:6px 14px;font-size:11.5px;color:var(--ui-text-tertiary);margin-bottom:4px}
.rtu-legend span::before{content:"";display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:6px;background:var(--rtu-c)}
.rtu-legend-line{--rtu-c:var(--ui-accent)}.rtu-legend-bar{--rtu-c:color-mix(in srgb,var(--ui-text-tertiary) 45%,transparent)}
.rtu-plot{position:relative}
.rtu-plot svg{display:block;width:100%;height:150px;overflow:visible}
.rtu-axis{stroke:var(--ui-stroke-tertiary)}
.rtu-bar{fill:url(#rtu-grad-bar)}
.rtu-bar-hover{fill:color-mix(in srgb,var(--ui-text-tertiary) 60%,transparent)}
.rtu-stop-bar-a{stop-color:var(--ui-text-tertiary);stop-opacity:.38}.rtu-stop-bar-b{stop-color:var(--ui-text-tertiary);stop-opacity:.08}
.rtu-stop-area-a{stop-color:var(--ui-accent);stop-opacity:.42}.rtu-stop-area-b{stop-color:var(--ui-accent);stop-opacity:0}
.rtu-area{fill:url(#rtu-grad-area)}
.rtu-line{fill:none;stroke:var(--ui-accent);stroke-width:2;filter:drop-shadow(0 0 var(--rtu-blur-sm) color-mix(in srgb,var(--ui-accent) 70%,transparent))}
.rtu-hit{fill:transparent;cursor:crosshair}
.rtu-dot{position:absolute;width:9px;height:9px;border-radius:50%;background:var(--ui-bg-card);border:2px solid var(--ui-accent);transform:translate(-50%,-50%);pointer-events:none;box-shadow:0 0 var(--rtu-blur) color-mix(in srgb,var(--ui-accent) 60%,transparent)}
.rtu-days{display:grid;margin-top:4px;font-size:10px;text-align:center;color:var(--ui-text-quaternary);font-variant-numeric:tabular-nums}
.rtu-days span{overflow:visible;white-space:nowrap}
.rtu-tip{position:absolute;top:0;z-index:5;pointer-events:none;transform:translate(-50%,0);white-space:nowrap;font-size:12px;color:var(--ui-text-secondary);
  background:var(--ui-bg-elevated);border:1px solid var(--ui-stroke-secondary);border-radius:8px;padding:6px 9px;box-shadow:0 8px 24px color-mix(in srgb,var(--ui-base) 16%,transparent)}
.rtu-tip-start{transform:translate(0,0)}.rtu-tip-end{transform:translate(-100%,0)}

.rtu-h2{font-size:18px;font-weight:600;letter-spacing:.04em;text-transform:uppercase;color:var(--ui-text-secondary);margin:30px 0 4px}
.rtu-note{font-size:12px;color:var(--ui-text-tertiary);margin:0 0 12px}
.rtu-rules{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}
.rtu-rule{position:relative;display:grid;gap:12px;align-content:start;border-radius:18px;padding:18px;border:1px solid var(--ui-stroke-secondary);
  background:linear-gradient(180deg,color-mix(in srgb,var(--ui-base) 4%,var(--ui-bg-card)),var(--ui-bg-card));transition:transform .2s ease,box-shadow .2s ease,border-color .2s}
.rtu-rule:hover{transform:translateY(-2px);box-shadow:var(--rtu-glow)}
.rtu-rule-foot{display:flex;align-items:center;justify-content:space-between;gap:10px;padding-top:12px;border-top:1px solid var(--ui-stroke-tertiary);font-size:12.5px;color:var(--ui-text-tertiary)}
.rtu-rule-foot b{color:var(--ui-text-primary);font-weight:600}
.rtu-rule-mode{display:inline-flex;align-items:center;gap:6px}
.rtu-rule-top{display:flex;gap:14px;align-items:center}
.rtu-rule-name{margin:0;font-size:15px;font-weight:600}
.rtu-rule-v{font-size:28px;font-weight:700;line-height:1.1;font-variant-numeric:tabular-nums;white-space:nowrap}
.rtu-savebar-rest{display:flex;justify-content:flex-end;margin-top:14px}
.rtu-rule-v small{font-size:12px;font-weight:500;color:var(--ui-text-tertiary)}
.rtu-range{font-size:11.5px;color:var(--ui-text-tertiary)}
.rtu-badge{margin-left:auto;align-self:flex-start;display:inline-flex;align-items:center;gap:6px;white-space:nowrap;font-size:10.5px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;
  padding:3px 9px;border-radius:999px;color:var(--rtu-tone);background:color-mix(in srgb,var(--rtu-tone) 14%,transparent)}
.rtu-badge i{width:6px;height:6px;border-radius:50%;background:currentColor;box-shadow:0 0 var(--rtu-blur-sm) currentColor;animation:rtu-pulse 2s ease-in-out infinite}
.rtu-badge-off i{animation:none;box-shadow:none}
@keyframes rtu-pulse{50%{opacity:.35}}
.rtu-tone-info{--rtu-tone:var(--ui-blue)}.rtu-tone-good,.rtu-tone-pos{--rtu-tone:var(--ui-green)}.rtu-tone-warn{--rtu-tone:var(--rtu-warn)}
.rtu-tone-bad,.rtu-tone-neg{--rtu-tone:var(--ui-red)}.rtu-tone-off{--rtu-tone:var(--ui-text-tertiary)}.rtu-tone-accent{--rtu-tone:var(--ui-accent)}
.rtu-gauge{flex:none}
.rtu-gauge-track{fill:none;stroke:color-mix(in srgb,var(--ui-base) 8%,transparent);stroke-width:7}
.rtu-gauge-arc{fill:none;stroke:var(--ui-accent);stroke-width:7;stroke-linecap:round;transition:stroke-dashoffset .9s ease-out;filter:drop-shadow(0 0 var(--rtu-blur-sm) color-mix(in srgb,var(--ui-accent) 70%,transparent))}
.rtu-gauge-neg{stroke:var(--ui-red);filter:none}
.rtu-gauge-text{fill:var(--ui-text-primary);font-size:13px;font-weight:700}
.rtu-facts{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:12px;color:var(--ui-text-tertiary)}
.rtu-facts b{margin-left:4px;font-weight:600;color:var(--ui-text-primary);font-variant-numeric:tabular-nums}
.rtu-advice{display:flex;gap:6px;align-items:flex-start;min-height:38px;font-size:13px;color:var(--ui-text-secondary)}
.rtu-modes{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px}
.rtu-modes-2{grid-template-columns:repeat(2,minmax(0,1fr))}
.rtu-mode{display:grid;justify-items:center;gap:2px;padding:8px 4px;border-radius:10px;border:1px solid var(--ui-stroke-secondary);background:color-mix(in srgb,var(--ui-base) 3%,transparent);
  color:var(--ui-text-tertiary);font:inherit;font-size:12px;font-weight:600;cursor:pointer;transition:background .15s,box-shadow .15s,color .15s,border-color .15s}
.rtu-mode:hover:not(:disabled){color:var(--ui-text-primary);border-color:var(--ui-stroke-primary)}
.rtu-mode[aria-pressed=true]{color:var(--ui-text-primary);border-color:color-mix(in srgb,var(--ui-accent) 60%,transparent);box-shadow:var(--rtu-glow-sm);
  background:linear-gradient(135deg,color-mix(in srgb,var(--ui-accent) 32%,transparent),color-mix(in srgb,var(--ui-accent) 14%,transparent))}
.rtu-mode:disabled{opacity:.55;cursor:default}

.rtu-two{display:grid;grid-template-columns:minmax(0,1.2fr) minmax(0,1fr);gap:14px}
.rtu-panel{border-radius:18px;padding:6px 18px;border:1px solid var(--ui-stroke-tertiary);background:color-mix(in srgb,var(--ui-base) 2.5%,var(--ui-bg-card))}
.rtu-row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:4px 12px;align-items:baseline;padding:9px 0;border-bottom:1px solid var(--ui-stroke-tertiary)}
.rtu-row:last-child{border-bottom:0}
.rtu-row-meta{font-size:12.5px;color:var(--ui-text-secondary);text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.rtu-row-note{grid-column:1/-1;font-size:12px;color:var(--ui-text-tertiary)}
.rtu-row-warn{color:var(--rtu-warn)}
.rtu-track{grid-column:1/-1;height:5px;border-radius:3px;overflow:hidden;background:color-mix(in srgb,var(--ui-base) 6%,transparent)}
.rtu-track b{--rtu-c:var(--ui-accent);display:block;height:100%;border-radius:3px;background:linear-gradient(90deg,var(--ui-accent),var(--ui-blue));box-shadow:0 0 var(--rtu-blur) color-mix(in srgb,var(--rtu-c) 55%,transparent)}
.rtu-track b.rtu-track-cov{--rtu-c:var(--ui-green);background:linear-gradient(90deg,var(--ui-green),var(--ui-blue))}
.rtu-track b.rtu-track-warn{--rtu-c:var(--rtu-warn);background:linear-gradient(90deg,var(--rtu-warn),var(--ui-red))}
.rtu-tag{display:inline-block;margin-left:6px;padding:0 6px;border-radius:5px;font-family:var(--font-sans,sans-serif);font-size:11px;border:1px solid var(--ui-stroke-secondary);color:var(--ui-text-tertiary)}
.rtu-tag-cov{color:var(--ui-green);border-color:color-mix(in srgb,var(--ui-green) 40%,transparent)}
.rtu-statgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(9.5rem,1fr));gap:12px 20px;padding:12px 0}
.rtu-statgrid .rtu-stat b{font-size:18px}
.rtu-foot{margin-top:24px;padding-top:14px;border-top:1px solid var(--ui-stroke-tertiary);display:flex;flex-wrap:wrap;gap:6px 18px;font-size:12px;color:var(--ui-text-tertiary)}

.rtu-review{display:grid;gap:8px;margin-top:14px;padding:14px 16px;border-radius:14px;background:var(--ui-bg-elevated);
  border:1px solid color-mix(in srgb,var(--ui-accent) 40%,var(--ui-stroke-secondary));box-shadow:var(--rtu-glow)}
.rtu-review-title{font-size:13px;font-weight:600}
.rtu-review-scope{font-size:12.5px;color:var(--rtu-warn)}
.rtu-review-row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px;align-items:baseline;font-size:12px}
.rtu-review-row>span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.rtu-diff{font-family:var(--font-mono,monospace)}
.rtu-diff-from,.rtu-diff-to{padding:0 4px;border-radius:4px}
.rtu-diff-from{color:var(--ui-text-tertiary);background:color-mix(in srgb,var(--ui-base) 6%,transparent)}
.rtu-diff-to{color:var(--ui-green);background:color-mix(in srgb,var(--ui-green) 14%,transparent)}
.rtu-error{font-size:12px;color:var(--ui-red)}
.rtu-actions{display:flex;flex-wrap:wrap;justify-content:flex-end;gap:8px}

.rtu-intro{margin:0 0 14px;font-size:12.5px;color:var(--ui-text-tertiary)}
.rtu-alert{display:grid;gap:4px;margin-bottom:14px;padding:12px 14px;border-radius:12px;border:1px solid var(--rtu-warn);background:color-mix(in srgb,var(--rtu-warn) 10%,transparent)}
.rtu-alert-title{font-size:13px;font-weight:600}
.rtu-tiles{display:grid;gap:14px}
.rtu-tile{border-radius:18px;padding:20px;border:1px solid var(--ui-stroke-secondary);background:linear-gradient(180deg,color-mix(in srgb,var(--ui-base) 4%,var(--ui-bg-card)),var(--ui-bg-card))}
.rtu-tile-h{display:grid;grid-template-columns:minmax(0,1fr) minmax(240px,300px);gap:20px;align-items:start}
.rtu-tile-title{margin:0 0 6px;font-size:19px;font-weight:600;letter-spacing:.03em;text-transform:uppercase}
.rtu-tile-desc{margin:0;font-size:13px;color:var(--ui-text-tertiary)}
.rtu-impact{display:inline-flex;margin-top:10px;padding:6px 10px;border-radius:10px;font-size:12.5px;
  color:color-mix(in srgb,var(--rtu-tone) 80%,var(--ui-text-primary));background:color-mix(in srgb,var(--rtu-tone) 13%,transparent)}
.rtu-tile-advice{margin-top:6px;font-size:12px;color:var(--ui-text-tertiary)}
.rtu-sliders{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:18px 24px;margin-top:20px}
.rtu-subgroup{padding-top:18px;border-top:1px dashed var(--ui-stroke-secondary)}
.rtu-sl{display:grid;gap:8px;align-content:start;min-width:0}
.rtu-sl-wide{grid-column:1/-1}
.rtu-sl-h{display:flex;align-items:center;min-height:32px;justify-content:space-between;gap:10px;font-size:12.5px;color:var(--ui-text-secondary)}
.rtu-numbox{width:6rem;height:32px;flex:none;text-align:right;font-variant-numeric:tabular-nums;border:1px solid var(--ui-stroke-secondary);border-radius:8px;
  background:color-mix(in srgb,var(--ui-base) 5%,transparent);padding:0 10px;transition:border-color .15s,box-shadow .15s}
.rtu-numbox:focus{outline:none;border-color:var(--ui-accent);box-shadow:0 0 0 3px color-mix(in srgb,var(--ui-accent) 25%,transparent)}
.rtu-dirty .rtu-numbox{border-color:var(--rtu-warn)}
.rtu-hint{font-size:11.5px;color:var(--ui-text-tertiary)}
.rtu-hint-warn{color:var(--rtu-warn)}.rtu-hint-err{color:var(--ui-red)}
.rtu-textarea{font-family:var(--font-mono,monospace);font-size:12px}
.rtu-slider{-webkit-appearance:none;appearance:none;width:100%;height:6px;margin:6px 0;border-radius:3px;outline:none;cursor:pointer;
  background:linear-gradient(90deg,var(--ui-accent) var(--rtu-p,0%),color-mix(in srgb,var(--ui-base) 10%,transparent) var(--rtu-p,0%))}
.rtu-slider::-webkit-slider-thumb{-webkit-appearance:none;appearance:none;width:18px;height:18px;border-radius:50%;background:var(--ui-bg-elevated);border:4px solid var(--ui-accent);
  box-shadow:0 0 0 4px color-mix(in srgb,var(--ui-accent) 22%,transparent),0 0 var(--rtu-blur) color-mix(in srgb,var(--ui-accent) 60%,transparent)}
.rtu-slider::-moz-range-thumb{width:10px;height:10px;border-radius:50%;background:var(--ui-bg-elevated);border:4px solid var(--ui-accent);
  box-shadow:0 0 0 4px color-mix(in srgb,var(--ui-accent) 22%,transparent),0 0 var(--rtu-blur) color-mix(in srgb,var(--ui-accent) 60%,transparent)}
.rtu-slider:focus-visible::-webkit-slider-thumb{box-shadow:0 0 0 6px color-mix(in srgb,var(--ui-accent) 40%,transparent)}
.rtu-savebar{position:sticky;bottom:16px;z-index:3;display:grid;gap:10px;margin-top:18px;padding:12px 14px 12px 18px;border-radius:16px;
  background:var(--ui-bg-elevated);border:1px solid var(--ui-stroke-secondary);-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px)}
.rtu-savebar-dirty{border-color:color-mix(in srgb,var(--ui-accent) 45%,transparent);box-shadow:var(--rtu-glow);
  background:linear-gradient(135deg,color-mix(in srgb,var(--ui-accent) 20%,var(--ui-bg-elevated)),var(--ui-bg-elevated))}
.rtu-savebar .rtu-review{margin-top:0;box-shadow:none}
.rtu-savebar-row{display:flex;flex-wrap:wrap;align-items:center;gap:10px 12px}
.rtu-savebar-text{display:grid;gap:2px;margin-right:auto;min-width:0;font-size:13px}
.rtu-savebar-text span{font-size:12.5px;color:var(--ui-text-secondary)}
.rtu-savebar-dot{width:8px;height:8px;border-radius:50%;flex:none;background:var(--rtu-warn);box-shadow:0 0 var(--rtu-blur-sm) var(--rtu-warn);animation:rtu-pulse 2s ease-in-out infinite}

@container rtu (max-width:719px){
  .rtu-page{padding:18px 16px 32px}
  .rtu-big{font-size:54px}
  .rtu-stats{width:100%}
  .rtu-rules,.rtu-two,.rtu-tile-h{grid-template-columns:minmax(0,1fr)}
}
@media (prefers-reduced-motion:reduce){
  .rtu-root,.rtu-root *{animation:none!important;transition:none!important}
  .rtu-rule:hover{transform:none}
}
`

/** Add the plugin stylesheet once (a hot reload replaces the old copy); returns the remover for onDispose. */
function injectStyles(doc = globalThis.document) {
  if (!doc || !doc.head || typeof doc.createElement !== 'function') return () => {}
  const old = doc.getElementById?.(STYLE_ID)
  if (old) old.remove()
  const el = doc.createElement('style')
  el.id = STYLE_ID
  el.textContent = CSS
  doc.head.appendChild(el)
  return () => { if (el.parentNode) el.remove() }
}

// ── shared UI pieces ──────────────────────────────────────────────────────────

const reducedMotion = () => {
  try { return !!globalThis.matchMedia?.('(prefers-reduced-motion: reduce)').matches } catch { return false }
}

/** Counts up to `target` once per mount (first load); later changes show at once. */
function useCountUp(target) {
  const done = useRef(false)
  const animate = !done.current && Number.isFinite(Number(target)) && !reducedMotion() && typeof requestAnimationFrame === 'function'
  const [value, setValue] = useState(animate ? 0 : target)
  useEffect(() => {
    if (done.current || !animate) { done.current = true; setValue(target); return undefined }
    done.current = true
    let raf = 0
    let t0 = null
    const step = t => {
      if (t0 === null) t0 = t
      const el = t - t0
      setValue(countFrame(target, el))
      if (el < COUNT_UP_MS) raf = requestAnimationFrame(step)
    }
    raf = requestAnimationFrame(step)
    return () => { cancelAnimationFrame(raf); setValue(target) }
  }, [target])
  return value
}

function Num({ value, className }) {
  return jsx('span', { className: cn('rtu-num', TONE_CLASS[tone(value)], className), children: fmtTok(value) })
}

function ModeButtons({ value, onChange, disabled, label, options = MODES, labels = {}, icons = {} }) {
  return jsx('div', {
    className: cn('rtu-modes', options.length === 2 && 'rtu-modes-2'), role: 'group', 'aria-label': label,
    children: options.map(m => jsxs('button', {
      type: 'button', className: 'rtu-mode', disabled, 'aria-pressed': value === m ? 'true' : 'false',
      onClick: () => { if (m !== value) onChange(m) },
      children: [jsx(Codicon, { name: icons[m] || MODE_ICONS[m] || 'circle-filled' }), labels[m] || m[0].toUpperCase() + m.slice(1)],
    }, m)),
  })
}

function Badge({ rule }) {
  const b = ruleBadge(rule)
  return jsxs('span', { className: cn('rtu-badge', `rtu-tone-${b.tone}`, b.tone === 'off' && 'rtu-badge-off'), children: [jsx('i', {}), b.label] })
}

function Gauge({ frac, neg }) {
  const r = 26
  const c = 2 * Math.PI * r
  const f = Math.min(1, Math.max(0, num(frac)))
  return jsxs('svg', { className: 'rtu-gauge', width: 66, height: 66, viewBox: '0 0 66 66', role: 'img', 'aria-label': `${Math.round(f * 100)}% of the projected saving`,
    children: [
      jsx('circle', { className: 'rtu-gauge-track', cx: 33, cy: 33, r }),
      jsx('circle', { className: cn('rtu-gauge-arc', neg && 'rtu-gauge-neg'), cx: 33, cy: 33, r, strokeDasharray: c, strokeDashoffset: neg ? 0 : c * (1 - f), transform: 'rotate(-90 33 33)', style: neg ? { strokeOpacity: 0.35 } : undefined }),
      jsx('text', { className: 'rtu-gauge-text', x: 33, y: 37, textAnchor: 'middle', children: `${Math.round(f * 100)}%` }),
    ] })
}

/** Inline review of a previewed change: diff lines, errors, Apply / Cancel. */
function ReviewPanel({ pending, busy, onApply, onCancel }) {
  if (!pending) return null
  const rows = reviewRows(pending)
  return jsxs('div', {
    className: 'rtu-review', role: 'region', 'aria-label': 'Review changes',
    children: [
      jsx('div', { className: 'rtu-review-title', children: pending.errors.length ? 'These changes cannot be saved' : pending.empty ? 'Nothing changes' : 'Review changes' }),
      pending.appliesTo && !pending.errors.length && !pending.empty
        ? jsx('div', { className: 'rtu-review-scope', children: `Shared settings: applies to ${profileList(pending.appliesTo)}` }) : null,
      ...pending.errors.map((e, i) => jsx('div', { className: 'rtu-error', children: e }, `e${i}`)),
      ...rows.map((r, i) => jsxs('div', {
        className: 'rtu-review-row',
        children: [
          jsx('span', { title: r.key, children: r.label }),
          jsxs('span', { className: 'rtu-diff', children: [
            jsx('span', { className: 'rtu-diff-from', children: r.from }), ' \u2192 ', jsx('span', { className: 'rtu-diff-to', children: r.to }),
          ] }),
        ],
      }, `d${i}`)),
      jsxs('div', { className: 'rtu-actions', children: [
        jsx(Button, { variant: 'ghost', size: 'sm', disabled: busy, onClick: onCancel, children: 'Cancel' }),
        jsx(Button, { size: 'sm', disabled: busy || pending.empty || pending.errors.length > 0, onClick: onApply, children: busy ? 'Applying…' : 'Apply' }),
      ] }),
    ],
  })
}

/** preview -> review -> apply, shared by both pages. Every start/cancel (also a profile switch or an edit) begins a
 *  new generation; an answer from an older one is dropped, so a review or result never lands on another profile's
 *  page or over a newer edit. */
function useChangeFlow(onDone) {
  const [pending, setPending] = useState(null)
  // the change set being previewed or reviewed, from the click on (pending arrives only after the RPC);
  // the UI shows it as chosen until it is applied (then the refetched settings show it) or cancelled
  const [requested, setRequested] = useState(null)
  const [busy, setBusy] = useState(false)
  const gen = useRef(0)
  async function start(changes) {
    const g = ++gen.current
    setBusy(true)
    setRequested(changes)
    setPending(null)
    try {
      const p = await previewChanges(changes)
      if (g !== gen.current) return
      if (p.empty) {  // nothing would change (e.g. reset while already on defaults): no review to show
        setRequested(null)
        host.notify({ kind: 'info', message: 'Nothing to change: these are already the saved settings' })
      } else setPending(p)
    } catch (e) {
      if (g !== gen.current) return
      setRequested(null)
      host.notify({ kind: 'error', message: `Could not preview: ${errorText(e)}` })
    } finally { if (g === gen.current) setBusy(false) }
  }
  async function apply() {
    const g = ++gen.current
    const reviewed = pending
    setBusy(true)
    try {
      const res = await applyPending(reviewed)
      await invalidateAll()  // settings refetched before the choice is dropped: no flicker back
      const where = reviewed?.profile ? ` for profile ${reviewed.profile}` : ''
      host.notify({ kind: 'success', message: res.written ? `Reduce Token Usage settings saved${where}` : 'Nothing changed' })
      if (g !== gen.current) return  // switched or edited meanwhile: the page shows the refetched settings
      setPending(null)
      setRequested(null)
      onDone?.(res)
    } catch (e) {
      host.notify({ kind: 'error', message: `Could not save: ${errorText(e)}` })
    } finally { if (g === gen.current) setBusy(false) }
  }
  const cancel = () => { gen.current++; setPending(null); setRequested(null); setBusy(false) }
  return { pending, requested, busy, start, apply, cancel }
}

function useReport(days) {
  const profile = useProfile()
  return useQuery({ queryKey: [...REPORT_KEY, days, profile], queryFn: () => rpc('report', { days }), staleTime: 30_000, refetchOnWindowFocus: false })
}

// ── settings page ─────────────────────────────────────────────────────────────

const fieldId = key => `rtu-f-${key.replace(/\./g, '-')}`

function NumberField({ field, value, dirty, onChange }) {
  const id = fieldId(field.key)
  const parsed = parseField(field, value)
  const hint = parsed.error ? jsx('span', { className: 'rtu-hint rtu-hint-err', children: parsed.error })
    : beyondSlider(field, value) ? jsx('span', { className: 'rtu-hint rtu-hint-warn', children: 'Beyond the slider range' })
      : field.help ? jsx('span', { className: 'rtu-hint', children: field.help }) : null
  return jsxs('div', { className: cn('rtu-sl', dirty && 'rtu-dirty'), children: [
    jsxs('div', { className: 'rtu-sl-h', children: [
      jsx('label', { htmlFor: id, children: field.label }),
      jsx(Input, { id, className: 'rtu-numbox', value: value ?? '', placeholder: field.placeholder, inputMode: field.kind === 'num' ? 'decimal' : 'numeric', onChange: e => onChange(e.target.value) }),
    ] }),
    jsx('input', { type: 'range', className: 'rtu-slider', min: field.slider.min, max: field.slider.max, step: field.slider.step,
      value: sliderValue(field, value), style: { '--rtu-p': `${sliderPct(field, value)}%` }, 'aria-label': field.label,
      onChange: e => onChange(fromSlider(field, e.target.value)) }),
    hint,
  ] })
}

function SettingField({ field, value, dirty, onChange }) {
  if (field.slider) return jsx(NumberField, { field, value, dirty, onChange })
  const head = jsx('div', { className: 'rtu-sl-h', children: jsx('span', { children: field.label }) })
  const help = field.help ? jsx('span', { className: 'rtu-hint', children: field.help }) : null
  if (field.kind === 'mode' || field.kind === 'choice') {
    return jsxs('div', { className: cn('rtu-sl', dirty && 'rtu-dirty'), children: [head,
      jsx(ModeButtons, { value, onChange, label: field.label, options: field.kind === 'choice' ? field.options : MODES, labels: field.modeLabels, icons: field.modeIcons }),
      help] })
  }
  if (field.kind === 'globs') {
    const id = fieldId(field.key)
    return jsxs('div', { className: cn('rtu-sl', 'rtu-sl-wide', dirty && 'rtu-dirty'), children: [
      jsx('label', { htmlFor: id, className: 'rtu-sl-h', children: field.label }),
      jsx(Textarea, { id, className: 'rtu-textarea', rows: 3, placeholder: '**/*.lock', value: value ?? '', onChange: e => onChange(e.target.value) }),
    ] })
  }
  return null
}

function Impact({ rule, error }) {
  const im = impactFor(rule, { error, days: DEFAULT_DAYS })
  return jsxs('div', { children: [
    jsx('div', { className: cn('rtu-impact', `rtu-tone-${im.tone}`), children: im.text }),
    im.advice ? jsx('div', { className: 'rtu-tile-advice', children: im.advice }) : null,
  ] })
}

function Tile({ title, desc, impact, action, children }) {
  return jsxs('section', { className: 'rtu-tile', children: [
    jsxs('div', { className: 'rtu-tile-h', children: [
      jsxs('div', { children: [jsx('h3', { className: 'rtu-tile-title', children: title }), jsx('p', { className: 'rtu-tile-desc', children: desc }), impact] }),
      action || null,
    ] }),
    children,
  ] })
}

/** Nearest scrolling ancestor's bottom padding: sticky stops above it (Settings' scroller has pb-20). */
function scrollPadBottom(el) {
  for (let p = el?.parentElement; p; p = p.parentElement) {
    const s = getComputedStyle(p)
    if (/(auto|scroll)/.test(s.overflowY)) return parseFloat(s.paddingBottom) || 0
  }
  return 0
}

function SaveBar({ settings, defaults, changes, errors, flow, onDiscard }) {
  const n = Object.keys(changes).length
  const switching = scopeOf(flow.requested)
  const ref = useRef(null)
  const show = n > 0 || !!flow.pending || errors.length > 0
  useEffect(() => { if (show && ref.current) ref.current.style.bottom = `${16 - scrollPadBottom(ref.current)}px` }, [show])
  if (!show) return jsx('div', { className: 'rtu-savebar-rest', children:
    jsx(Button, { variant: 'ghost', size: 'sm', disabled: flow.busy, onClick: () => flow.start(resetChanges(settings, defaults)), children: 'Reset to defaults…' }) })
  return jsxs('div', { ref, className: cn('rtu-savebar', n > 0 && 'rtu-savebar-dirty'), children: [
    jsx(ReviewPanel, { pending: flow.pending, busy: flow.busy, onApply: flow.apply, onCancel: flow.cancel }),
    ...errors.map((e, i) => jsx('div', { className: 'rtu-error', children: e }, `err${i}`)),
    jsxs('div', { className: 'rtu-savebar-row', children: [
      n ? jsx('span', { className: 'rtu-savebar-dot' }) : null,
      jsxs('div', { className: 'rtu-savebar-text', children: [
        jsx('b', { children: n ? plural(n, 'unsaved change') : switching ? `Switch to ${SCOPE_LABELS[switching]}` : 'No unsaved changes' }),
        n ? jsx('span', { children: changeSummary(settings, changes) })
          : switching ? jsx('span', { children: 'Apply to switch, Cancel to stay as you are.' }) : null,
      ] }),
      jsx(Button, { variant: 'ghost', size: 'sm', disabled: flow.busy, onClick: () => flow.start(resetChanges(settings, defaults)), children: 'Reset to defaults…' }),
      jsx(Button, { variant: 'outline', size: 'sm', disabled: !n || flow.busy, onClick: onDiscard, children: 'Discard' }),
      jsx(Button, { size: 'sm', disabled: flow.busy || !n || errors.length > 0, onClick: () => flow.start(changes), children: 'Review & apply' }),
    ] }),
  ] })
}

function SettingsPage() {
  const [draft, setDraft] = useState(null)
  const profile = useProfile()
  const settingsQ = useQuery({ queryKey: [...SETTINGS_KEY, profile], queryFn: () => rpc('settings.get'), staleTime: 0, refetchOnWindowFocus: false })
  const reportQ = useReport(DEFAULT_DAYS)
  const data = settingsQ.data
  const flow = useChangeFlow(res => { if (res?.settings) setDraft(draftFrom(res.settings)) })

  useEffect(() => { if (data?.settings && !draft) setDraft(draftFrom(data.settings)) }, [data, draft])
  // another profile: its own settings, so the form starts again from them
  const shownProfile = useRef(profile)
  useEffect(() => {
    if (shownProfile.current === profile) return
    shownProfile.current = profile
    setDraft(null)
    flow.cancel()
  }, [profile])

  if (settingsQ.error && !data) return jsx(ErrorState, { title: 'Could not load settings', description: errorText(settingsQ.error) })
  if (!data || !draft) return jsx('div', { className: 'rtu-root rtu-empty', children: 'Loading…' })

  const { changes, errors } = buildChanges(data.settings, draft)
  // any edit closes an open review and drops a preview still in flight: it showed a different change set (and
  // applying a scope switch would reload the form and drop the edit); the Scope tile is disabled while there
  // are edits. An apply already sent still lands; its result then never resets the form over this edit.
  const set = (key, v) => {
    if (flow.requested || flow.busy) flow.cancel()
    setDraft(d => ({ ...d, [key]: v }))
  }
  const byRule = Object.fromEntries(ruleRows(reportQ.data).map(r => [r.rule, r]))
  const fieldGrid = (fields, extra) => jsx('div', { className: cn('rtu-sliders', extra), children:
    fields.map(f => jsx(SettingField, { field: f, value: draft[f.key], dirty: f.key in changes, onChange: v => set(f.key, v) }, f.key)) })

  function ruleTile(rule) {
    const fields = sectionFields(rule)
    const main = fields.filter(f => !f.key.includes('.subagent_'))
    const sub = fields.filter(f => f.key.includes('.subagent_'))
    const modeKey = `rules.${rule}.mode`
    return jsx(Tile, {
      title: RULE_NAMES[rule], desc: RULE_HELP[rule],
      impact: jsx(Impact, { rule: byRule[rule], error: !!reportQ.error }),
      action: jsx(ModeButtons, { value: draft[modeKey], onChange: v => set(modeKey, v), label: `${RULE_NAMES[rule]} mode` }),
      children: [fieldGrid(main), sub.length ? fieldGrid(sub, 'rtu-subgroup') : null],
    }, rule)
  }

  const problems = Array.isArray(data.problems) ? data.problems : []
  const savedScope = data.scope === 'shared' ? 'shared' : 'profile'
  const scopeChoice = scopeOf(flow.requested)  // a scope switch under review shows as chosen until applied/cancelled
  const scope = scopeChoice || savedScope
  const unsaved = Object.keys(changes).length > 0
  return jsxs('div', {
    className: 'rtu-root rtu-settings',
    children: [
      data.profile ? jsx('p', { className: 'rtu-caption', children: `Profile: ${data.profile}` }) : null,
      jsx('p', { className: 'rtu-intro', children: `Each rule has its own mode; every rule starts in observe. ${MODE_HELP} ${UNITS}` }),
      problems.length ? jsxs('div', { className: 'rtu-alert', role: 'alert', children: [
        jsx('div', { className: 'rtu-alert-title', children: 'Some saved values were invalid and are using defaults' }),
        ...problems.map((p, i) => jsx('div', { className: 'rtu-code', children: p }, i)),
      ] }) : null,
      jsxs('div', { className: 'rtu-tiles', children: [
        jsx(Tile, { title: 'Scope', desc: scopeText(data),
          impact: unsaved ? jsx('div', { className: 'rtu-hint', children: 'Save or discard your changes before switching.' }) : null,
          action: jsx(ModeButtons, { value: scope, disabled: flow.busy || unsaved,
            // back to the saved scope = undo the pending switch, nothing to review
            onChange: v => (v === savedScope ? flow.cancel() : flow.start(scopeChange(v))),
            label: 'Settings scope', options: SCOPES, labels: SCOPE_LABELS, icons: SCOPE_ICONS }) }, 'scope'),
        ruleTile('big_output'),
        ruleTile('big_read'),
        ruleTile('chat_length'),
        jsx(Tile, { title: 'Rates', desc: 'Weights behind every estimate: cache reads and writes relative to one uncached input token, characters per token, and the follow-up rate charged to observe-mode savings.',
          children: fieldGrid(FIELDS.filter(f => f.key.startsWith('rates.'))) }, 'rates'),
      ] }),
      jsx(SaveBar, { settings: data.settings, defaults: data.defaults, changes, errors, flow,
        onDiscard: () => { flow.cancel(); setDraft(draftFrom(data.settings)) } }),
    ],
  })
}

// ── Token usage page ──────────────────────────────────────────────────────────

function Chart({ daily }) {
  const [hover, setHover] = useState(null)
  const m = chartModel(daily)
  if (!m.n) return null
  const labels = dayLabels(daily)
  const last = m.points[m.n - 1]
  const align = hover === null ? 'center' : tipAlign(hover, m.n)
  return jsxs('div', { className: 'rtu-chart', children: [
    jsxs('div', { className: 'rtu-legend', children: [
      jsx('span', { className: 'rtu-legend-line', children: 'Token-eq per day' }),
      jsx('span', { className: 'rtu-legend-bar', children: 'Rule events per day (incl. legacy)' }),
    ] }),
    jsxs('div', { className: 'rtu-plot', onMouseLeave: () => setHover(null), children: [
      jsxs('svg', { viewBox: `0 0 ${m.w} ${m.h}`, preserveAspectRatio: 'none', role: 'img', 'aria-label': 'Token-equivalents and rule events per day',
        children: [
          jsxs('defs', { children: [
            jsxs('linearGradient', { id: 'rtu-grad-area', x1: 0, y1: 0, x2: 0, y2: 1, children: [jsx('stop', { offset: 0, className: 'rtu-stop-area-a' }), jsx('stop', { offset: 1, className: 'rtu-stop-area-b' })] }),
            jsxs('linearGradient', { id: 'rtu-grad-bar', x1: 0, y1: 0, x2: 0, y2: 1, children: [jsx('stop', { offset: 0, className: 'rtu-stop-bar-a' }), jsx('stop', { offset: 1, className: 'rtu-stop-bar-b' })] }),
          ] }),
          jsx('line', { className: 'rtu-axis', x1: 0, x2: m.w, y1: m.h - 2, y2: m.h - 2, vectorEffect: 'non-scaling-stroke' }),
          jsx('g', { children: m.bars.map(b => jsx('rect', { className: cn('rtu-bar', hover === b.i && 'rtu-bar-hover'), x: b.x, y: b.y, width: b.w, height: b.h, rx: 3 }, `b${b.i}`)) }),
          m.maxEq > 0 ? jsx('path', { className: 'rtu-area', d: m.area }) : null,
          m.maxEq > 0 ? jsx('path', { className: 'rtu-line', d: m.line, vectorEffect: 'non-scaling-stroke' }) : null,
          jsx('g', { children: m.bars.map(b => jsx('rect', { className: 'rtu-hit', x: r1((b.i * m.w) / m.n), y: 0, width: r1(m.w / m.n), height: m.h,
            onMouseEnter: () => setHover(b.i) }, `h${b.i}`)) }),
        ] }),
      m.maxEq > 0 ? jsx('span', { className: 'rtu-dot', style: { left: `${(last[0] / m.w) * 100}%`, top: `${last[1]}px` } }) : null,
      hover !== null ? jsx('div', { className: cn('rtu-tip', align === 'start' && 'rtu-tip-start', align === 'end' && 'rtu-tip-end'),
        style: { left: `${((hover + (align === 'start' ? 0 : align === 'end' ? 1 : 0.5)) / m.n) * 100}%` }, children: dayTip(daily[hover]) }) : null,
    ] }),
    jsx('div', { className: 'rtu-days', style: { gridTemplateColumns: `repeat(${m.n}, minmax(0, 1fr))` }, children: labels.map((l, i) => jsx('span', { children: l }, i)) }),
  ] })
}

/** " · based on N days of data" when the log is younger than the window. */
function dataDaysNote(report, days) {
  const dd = Number(report?.window?.data_days)
  return Number.isFinite(dd) && dd < days ? ` (weekly from ${Math.round(dd)} days of data)` : ''
}

function Hero({ report, days }) {
  const t = report.totals || {}
  const bc = report.base_context || {}
  const h = heroTotals(report.rules)
  const shown = useCountUp(h.weekly)
  const weak = h.events > 0 && h.events < FEW_EVENTS
  return jsxs('div', { className: 'rtu-hero', children: [
    jsxs('div', { className: 'rtu-hero-top', children: [
      jsxs('div', { children: [
        jsx('div', { className: 'rtu-eyebrow', children: 'Projected saving' }),
        jsxs('div', { className: cn('rtu-big', h.weekly < 0 && 'rtu-neg'), children: [fmtTok(shown), jsx('small', { children: 'token-eq / week' })] }),
        jsxs('div', { className: 'rtu-sub', children: [`across every rule · last ${days} days${dataDaysNote(report, days)}`,
          weak ? jsx('span', { className: 'rtu-warn-text', children: ` · ${plural(h.events, 'event')}, weak evidence` }) : null] }),
      ] }),
      jsxs('div', { className: 'rtu-stats', children: [
        jsxs('div', { className: 'rtu-stat', children: ['Token-eq spent', jsx('b', { children: fmtTok(t.token_eq) }), jsx('small', { children: `of ${fmtTok(t.prompt_tokens)} prompt tokens` })] }),
        jsxs('div', { className: 'rtu-stat', children: ['API calls', jsx('b', { children: fmtCount(t.api_calls) })] }),
        jsxs('div', { className: 'rtu-stat', children: ['Sessions', jsx('b', { children: fmtCount(t.sessions) }),
          num(t.child_sessions) ? jsx('small', { children: plural(t.child_sessions, 'subagent') }) : null] }),
        jsxs('div', { className: 'rtu-stat', children: ['Base context', jsx('b', { children: fmtTok(bc.median_first_call_prompt_tokens) }), jsx('small', { children: 'median first call' })] }),
      ] }),
    ] }),
    jsx(Chart, { daily: (report.daily || []).slice(-days) }),
  ] })
}

const MODE_NAMES = { off: 'Off', observe: 'Observe', enforce: 'Enforce' }

/** Read-only on the usage page: modes change only in Settings (one review flow, one place). */
function RuleCard({ rule, frac, onOpenSettings }) {
  const adv = adviceFor(rule)
  const wk = num(rule.weekly_projection)
  const range = rangeLabel(rule.weekly_range)
  return jsxs('div', { className: 'rtu-rule', children: [
    jsxs('div', { className: 'rtu-rule-top', children: [
      jsx(Gauge, { frac, neg: wk < 0 }),
      jsxs('div', { children: [
        jsx('h3', { className: 'rtu-rule-name', children: RULE_NAMES[rule.rule] || rule.rule }),
        jsxs('div', { className: 'rtu-rule-v', children: [jsx(Num, { value: wk }), ' ', jsx('small', { children: '/ week' })] }),
        range ? jsx('div', { className: 'rtu-range', children: range }) : null,
      ] }),
      jsx(Badge, { rule }),
    ] }),
    jsxs('div', { className: 'rtu-facts', children: [
      jsxs('span', { children: [rule.rule === 'chat_length' ? 'Sessions over cutoff' : 'Events', jsx('b', { children: fmtCount(rule.events) })] }),
      jsxs('span', { children: ['Cost more than saved', jsx('b', { className: num(rule.net_negative_events) > 0 ? 'rtu-neg' : '', children: fmtCount(rule.net_negative_events) })] }),
    ] }),
    jsxs('div', { className: 'rtu-advice', children: [
      jsx(Codicon, { name: adv.kind === 'enforce' ? 'lightbulb' : adv.kind === 'observe' ? 'warning' : 'info' }),
      jsx('span', { children: adv.label }),
    ] }),
    jsxs('div', { className: 'rtu-rule-foot', children: [
      jsxs('span', { className: 'rtu-rule-mode', children: [jsx(Codicon, { name: MODE_ICONS[rule.mode] || 'circle-filled' }), 'Mode', jsx('b', { children: MODE_NAMES[rule.mode] || rule.mode })] }),
      jsx(Button, { variant: 'ghost', size: 'sm', onClick: onOpenSettings, children: 'Change in Settings \u2192' }),
    ] }),
  ] })
}

function Panel({ title, children }) {
  return jsxs('div', { children: [jsx('h2', { className: 'rtu-h2', children: title }), jsx('div', { className: 'rtu-panel', children })] })
}

function BarRow({ name, meta, frac, track, note, noteWarn }) {
  return jsxs('div', { className: 'rtu-row', children: [
    name, jsx('span', { className: 'rtu-row-meta', children: meta }),
    jsx('div', { className: 'rtu-track', children: jsx('b', { className: track, style: { width: `${Math.min(100, Math.max(0, frac * 100))}%` } }) }),
    note ? jsx('span', { className: cn('rtu-row-note', noteWarn && 'rtu-row-warn'), children: note }) : null,
  ] })
}

const emptyRow = jsx('div', { className: 'rtu-empty', children: 'Nothing here in this window.' })
const maxOf = (list, key) => Math.max(0, ...list.map(x => num(x[key])))

function ReportBody({ report, days, state, onOpenSettings }) {
  const ch = report.chat_length || {}
  const bd = report.breakdowns || {}
  const rules = ruleRows(report)
  const fracs = gaugeFracs(rules)
  const tools = (bd.by_tool || []).slice(0, 8)
  const maxTool = maxOf(tools, 'est_tokens')
  const sessions = (bd.top_sessions || []).slice(0, 5)
  const maxSess = maxOf(sessions, 'token_eq')
  const cutoff = num(ch.cutoff_messages)
  const fams = (bd.big_output_by_cmd_family || []).slice(0, 8)
  const paths = (bd.big_read_top_paths || []).slice(0, 8)
  const savedRow = d => `${plural(d.events, 'event')} · saved ${fmtTok(d.saved_eq)}`
  return jsxs('div', { children: [
    state === 'quiet' ? jsx('p', { className: 'rtu-note', children: `No events in the last ${days} days. Try a longer window.` }) : null,
    jsx(Hero, { report, days }),
    jsx('h2', { className: 'rtu-h2', children: 'Rules' }),
    jsx('p', { className: 'rtu-note', children: `Switch a rule's mode here; every change shows a diff before it applies. Weekly = saving \u00d7 7 / days of data (at least 7, at most the window). Enforce is suggested only when the low end of the range is positive.` }),
    jsx('div', { className: 'rtu-rules', children: rules.map(r => jsx(RuleCard, { rule: r, frac: fracs[r.rule], onOpenSettings }, r.rule)) }),
    jsxs('div', { className: 'rtu-two', children: [
      jsx(Panel, { title: 'Where tokens go', children: tools.length ? tools.map(b => jsx(BarRow, {
        name: jsxs('span', { className: 'rtu-code', children: [b.tool, b.covered_by ? jsx('span', { className: 'rtu-tag rtu-tag-cov', children: RULE_NAMES[b.covered_by] || b.covered_by }) : jsx('span', { className: 'rtu-tag', children: 'no rule' })] }),
        meta: `${fmtTok(b.est_tokens)} tok · ${fmtCount(b.results)}\u00d7`, frac: maxTool ? num(b.est_tokens) / maxTool : 0,
        track: b.covered_by ? 'rtu-track-cov' : '' }, b.tool)) : emptyRow }),
      jsx(Panel, { title: 'Heaviest chats', children: sessions.length ? sessions.map(s => {
        const over = !s.is_child && cutoff > 0 && num(s.max_messages) >= cutoff
        const id = String(s.session_id || '')
        return jsx(BarRow, {
          name: jsxs('span', { className: 'rtu-code', title: id, children: [id.length > 10 ? `${id.slice(0, 8)}\u2026` : id, s.is_child ? jsx('span', { className: 'rtu-tag', children: 'subagent' }) : null] }),
          meta: `${fmtTok(s.token_eq)} token-eq`, frac: maxSess ? num(s.token_eq) / maxSess : 0, track: over ? 'rtu-track-warn' : '',
          note: `${plural(s.max_messages, 'message')}${over ? ` · past the ${fmtCount(cutoff)} cutoff` : ''} · ${plural(s.calls, 'call')}`, noteWarn: over,
        }, id)
      }) : emptyRow }),
    ] }),
    jsxs('div', { className: 'rtu-two', children: [
      jsx(Panel, { title: 'Big output by command', children: fams.length ? fams.map(d => jsx(BarRow, {
        name: jsx('span', { className: 'rtu-code', children: d.cmd_family }), meta: savedRow(d), frac: maxOf(fams, 'orig_chars') ? num(d.orig_chars) / maxOf(fams, 'orig_chars') : 0,
      }, d.cmd_family)) : emptyRow }),
      jsx(Panel, { title: 'Big reads by file', children: paths.length ? paths.map(d => jsx(BarRow, {
        name: jsx('span', { className: 'rtu-code', title: d.path, children: d.path }), meta: savedRow(d), frac: maxOf(paths, 'orig_chars') ? num(d.orig_chars) / maxOf(paths, 'orig_chars') : 0,
      }, d.path)) : emptyRow }),
    ] }),
    jsx(Panel, { title: 'Chat length', children: jsxs('div', { className: 'rtu-statgrid', children: [
      jsxs('div', { className: 'rtu-stat', children: [`Over warn (${fmtCount(ch.warn_messages)} msgs)`, jsx('b', { children: fmtCount(ch.sessions_over_warn) })] }),
      jsxs('div', { className: 'rtu-stat', children: [`Over cutoff (${fmtCount(ch.cutoff_messages)} msgs)`, jsx('b', { children: fmtCount(ch.sessions_over_cutoff) })] }),
      jsxs('div', { className: 'rtu-stat', children: ['Subagents over warn', jsx('b', { children: fmtCount(ch.subagent_sessions_over_warn) })] }),
      jsxs('div', { className: 'rtu-stat', children: ['Ended at cutoff', jsx('b', { children: fmtCount(ch.ended_at_cutoff) })] }),
      jsxs('div', { className: 'rtu-stat', children: ['Fresh-chat saving (window)', jsx('b', { children: jsx(Num, { value: ch.saved_eq }) })] }),
      jsxs('div', { className: 'rtu-stat', children: ['Restart not worth it', jsx('b', { children: fmtCount(ch.net_negative_sessions) })] }),
    ] }) }),
  ] })
}

function Footer({ report, summary }) {
  const legacy = legacyLine(report, summary)
  return jsxs('div', { className: 'rtu-foot', children: [
    summary ? jsx('span', { children: `Event log: ${plural(summary.rows, 'row')}, ${fmtBytes(summary.total_bytes)} in ${plural((summary.files || []).length, 'file')} · oldest ${fmtTs(summary.oldest_ts)} · newest ${fmtTs(summary.newest_ts)}` }) : null,
    legacy ? jsx('span', { children: legacy }) : null,
    jsx('span', { children: `${UNITS} Metadata only: sizes, counts, ids, rule names and file paths.` }),
  ] })
}

function UsagePage() {
  const [days, setDays] = useState(DEFAULT_DAYS)
  const profile = useProfile()
  const reportQ = useReport(days)
  const summaryQ = useQuery({ queryKey: [...SUMMARY_KEY, profile], queryFn: () => rpc('events.summary'), staleTime: 30_000, refetchOnWindowFocus: false })
  const report = reportQ.data
  const summary = summaryQ.data
  const state = pageState({ report, summary, error: reportQ.error, loading: reportQ.isLoading ?? !report })
  const openSettings = () => host.navigate(pluginSettingsHref(ID))

  const header = jsxs('header', { className: 'rtu-head', children: [
    jsxs('div', { children: [
      jsx('h1', { className: 'rtu-title', children: 'Token usage' }),
      jsx('div', { className: 'rtu-caption', children: 'What each Reduce Token Usage rule saves, net of follow-up cost. This profile only.' }),
    ] }),
    jsxs('div', { className: 'rtu-toolbar', children: [
      jsx('div', { className: 'rtu-chips', role: 'group', 'aria-label': 'Report window', children: DAY_OPTIONS.map(d => jsx('button', {
        type: 'button', className: 'rtu-chip', 'aria-pressed': d === days ? 'true' : 'false', onClick: () => setDays(d), children: `${d} days` }, d)) }),
      jsx(Button, { variant: 'ghost', size: 'sm', 'aria-label': 'Refresh', title: 'Refresh', onClick: () => { queryClient.invalidateQueries({ queryKey: REPORT_KEY }); queryClient.invalidateQueries({ queryKey: SUMMARY_KEY }) }, children: jsx(Codicon, { name: 'refresh' }) }),
      jsx(Button, { variant: 'outline', size: 'sm', onClick: openSettings, children: 'Settings' }),
    ] }),
  ] })

  let body
  if (state === 'loading') body = jsx('div', { className: 'rtu-empty', children: 'Loading…' })
  else if (state === 'error') body = jsx(ErrorState, { title: 'Could not load the report', description: errorText(reportQ.error) })
  else if (state === 'empty') {
    body = jsx(EmptyState, { title: 'No token data yet', description: 'Every rule starts in observe mode: it logs what it would do and changes nothing. Use Hermes as usual and this page fills in with each rule\u2019s measured saving. Then switch on only the rules that help.',
      action: jsx(Button, { variant: 'outline', onClick: openSettings, children: 'Open settings' }) })
  } else body = jsx(ReportBody, { report, days, state, onOpenSettings: openSettings })

  return jsx('div', { className: 'rtu-root rtu-scroll', children: jsxs('div', {
    className: 'rtu-page',
    children: [header, body, report || summary ? jsx(Footer, { report, summary }) : null],
  }) })
}

// ── registration ──────────────────────────────────────────────────────────────

function register(ctx) {
  const removeStyles = injectStyles()
  if (typeof ctx.onDispose === 'function') ctx.onDispose(removeStyles)
  const page = { id: 'settings', title: 'Reduce Token Usage', icon: 'dashboard', render: () => jsx(SettingsPage, {}) }
  if (ctx.registerSettingsPage) ctx.registerSettingsPage(page)
  else ctx.register({ area: SETTINGS_PLUGINS_AREA, id: page.id, title: page.title, render: page.render, data: { icon: page.icon } })
  ctx.register({ id: 'page', area: ROUTES_AREA, title: 'Token usage', data: { path: ROUTE }, render: () => jsx(UsagePage, {}) })
  ctx.register({ id: 'nav', area: SIDEBAR_NAV_AREA, order: 60, data: { codicon: 'dashboard', label: 'Token usage', path: ROUTE } })
  ctx.register({ id: 'open-settings', area: PALETTE_AREA, data: { id: `${ID}.settings`, label: 'Reduce Token Usage: settings',
    keywords: ['tokens', 'cost', 'context', 'rules', 'enforce', 'observe'], run: () => host.navigate(pluginSettingsHref(ID)) } })
  ctx.register({ id: 'open-usage', area: PALETTE_AREA, data: { id: `${ID}.usage`, label: 'Reduce Token Usage: token usage',
    keywords: ['tokens', 'cost', 'usage', 'report', 'savings'], run: () => host.navigate(ROUTE) } })
}

// Pure helpers, for the offline tests (tests/js/*.test.mjs).
export const _test = {
  ID, ROUTE, FIELDS, fmtTok, fmtRange, rangeLabel, plural, fmtBytes, fmtTs, tone, adviceFor, ruleBadge, impactFor, gaugeFracs,
  heroTotals, legacyLine, countFrame, chartModel, dayLabels, dayTip, tipAlign, flatten, draftFrom, parseField, buildChanges,
  sliderValue, sliderPct, fromSlider, beyondSlider, resetChanges, sectionFields, modeChange, rpcMethod, previewPayload,
  applyPayload, labelFor, parseDiffLine, unquote, dataDaysNote, changeSummary, rpc, errorText, previewChanges, applyPending, pageState, topUncovered,
  ruleRows, currentProfile, CSS, STYLE_ID, injectStyles, SCOPES, scopeChange, scopeOf, profileList, scopeText,
  reviewRows, diffValue, withProfile, checkServed,
}

export default {
  id: ID,
  name: 'Reduce Token Usage',
  description: 'Where your tokens go, what each saving rule would save, and per-rule modes.',
  register,
}
