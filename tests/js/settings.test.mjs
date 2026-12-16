// Settings form -> dotted-key payloads, reset diff, diff rendering:
// node --import ./tests/js/register.mjs --test tests/js/settings.test.mjs
import test from 'node:test'
import assert from 'node:assert/strict'

const { _test: t } = await import('../../desktop/plugin.js')

// Contract §2 defaults (rtu/settings.py DEFAULTS).
const DEFAULTS = {
  version: 1,
  scope: 'profile',
  rules: {
    big_output: { mode: 'observe', min_chars: 8000, max_line_chars: 300, head_lines: 15, tail_lines: 25, match_lines: 20 },
    big_read: { mode: 'observe', min_lines: 800, enforce_action: 'clamp', clamp_lines: 200, max_count_bytes: 20000000, allow_globs: [] },
    chat_length: { mode: 'observe', warn_messages: 120, cutoff_messages: 150, prompt_token_threshold: null, subagent_mode: 'observe', subagent_warn_messages: 200, subagent_second_warn_messages: 300 },
  },
  rates: { cache_read: 0.1, cache_write: 1.25, tokens_per_char: 0.25, followup_rate: 0.38 },
  events: { max_file_bytes: 5000000, keep_files: 5 },
}
const clone = o => JSON.parse(JSON.stringify(o))

test('every page field is a known settings leaf (dotted keys, no version)', () => {
  const leaves = Object.keys(t.flatten(DEFAULTS))
  for (const f of t.FIELDS) assert.ok(leaves.includes(f.key), f.key)
  assert.ok(!t.FIELDS.some(f => f.key === 'version'))
})

test('an untouched form produces no changes', () => {
  assert.deepEqual(t.buildChanges(DEFAULTS, t.draftFrom(DEFAULTS)), { changes: {}, errors: [] })
})

test('edits become typed dotted-key changes', () => {
  const d = t.draftFrom(DEFAULTS)
  d['rules.big_read.mode'] = 'enforce'
  d['rules.big_read.enforce_action'] = 'block'
  d['rules.big_output.min_chars'] = ' 12000 '
  d['rules.chat_length.prompt_token_threshold'] = '400000'
  d['rates.followup_rate'] = '0.3'
  d['rules.big_read.allow_globs'] = '**/*.lock\n\n  docs/**  \n'
  const { changes, errors } = t.buildChanges(DEFAULTS, d)
  assert.deepEqual(errors, [])
  assert.deepEqual(changes, {
    'rules.big_output.min_chars': 12000,
    'rules.big_read.mode': 'enforce',
    'rules.big_read.enforce_action': 'block',
    'rules.big_read.allow_globs': ['**/*.lock', 'docs/**'],
    'rules.chat_length.prompt_token_threshold': 400000,
    'rates.followup_rate': 0.3,
  })
})

test('clearing the optional prompt threshold sends null', () => {
  const s = clone(DEFAULTS); s.rules.chat_length.prompt_token_threshold = 300000
  const d = t.draftFrom(s); d['rules.chat_length.prompt_token_threshold'] = ''
  assert.deepEqual(t.buildChanges(s, d).changes, { 'rules.chat_length.prompt_token_threshold': null })
})

test('bad input is caught before any RPC and not sent', () => {
  const d = t.draftFrom(DEFAULTS)
  d['rules.big_output.min_chars'] = '8k'
  d['rules.big_output.max_line_chars'] = '5'
  d['rates.followup_rate'] = '1.5'
  d['rules.big_read.mode'] = 'on'
  const { changes, errors } = t.buildChanges(DEFAULTS, d)
  assert.deepEqual(changes, {})
  assert.equal(errors.length, 4)
})

test('reset to defaults: only differing leaves, version and unknown keys untouched', () => {
  const s = clone(DEFAULTS)
  s.rules.big_read.mode = 'enforce'
  s.rules.big_read.allow_globs = ['x/**']
  s.rates.followup_rate = 0.5
  s.events.keep_files = 9
  s.custom_key = { keep: true }
  assert.deepEqual(t.resetChanges(s, DEFAULTS), {
    'rules.big_read.mode': 'observe',
    'rules.big_read.allow_globs': [],
    'rates.followup_rate': 0.38,
    'events.keep_files': 5,
  })
  assert.deepEqual(t.resetChanges(clone(DEFAULTS), DEFAULTS), {})
})

test('reset to defaults never touches scope (it changes on its own, from the Scope tile)', () => {
  const s = clone(DEFAULTS)
  s.scope = 'shared'
  s.rules.chat_length.mode = 'off'
  assert.deepEqual(t.resetChanges(s, DEFAULTS), { 'rules.chat_length.mode': 'observe' })
  assert.ok(!t.FIELDS.some(f => f.key === 'scope'), 'scope is not a form field')
})

test('scope switch payload, labels and the Scope tile text', () => {
  assert.deepEqual(t.SCOPES, ['profile', 'shared'])
  assert.deepEqual(t.scopeChange('shared'), { scope: 'shared' })
  assert.deepEqual(t.parseDiffLine('scope: "profile" -> "shared"'), { key: 'scope', label: 'Scope', from: 'profile', to: 'shared' })
  assert.equal(t.profileList(['a']), '1 profile: a')
  assert.equal(t.profileList(['a', 'b']), '2 profiles: a, b')
  assert.equal(t.profileList(null), '')
  assert.equal(t.profileList([]), '')
  assert.equal(t.profileList(['every profile set to shared']), 'every profile set to shared')
  assert.equal(t.scopeOf({ scope: 'shared' }), 'shared')
  assert.equal(t.scopeOf({ scope: 'profile' }), 'profile')
  assert.equal(t.scopeOf({ 'rules.big_read.mode': 'off' }), null)
  assert.equal(t.scopeOf({ scope: 'bogus' }), null)
  assert.equal(t.scopeOf(null), null)
  assert.match(t.scopeText({ scope: 'profile', shared_by: [] }), /^These settings apply to this profile only\. Choose Shared/)
  assert.match(t.scopeText({ scope: 'profile', shared_by: ['a', 'b'] }), /Shared settings are used by 2 profiles: a, b\./)
  assert.match(t.scopeText({ scope: 'shared', applies_to: ['a', 'b'] }), /changes them for 2 profiles: a, b\./)
  assert.match(t.scopeText({ scope: 'shared', applies_to: null }), /changes them for every profile set to shared\./)
})

test('mode switch payload is one dotted key', () => {
  assert.deepEqual(t.modeChange('big_output', 'enforce'), { 'rules.big_output.mode': 'enforce' })
})

test('diff lines from the Python side render as label, old, new', () => {
  assert.deepEqual(t.parseDiffLine('rules.big_read.mode: "observe" -> "enforce"'),
    { key: 'rules.big_read.mode', label: 'Big read: Mode', from: 'observe', to: 'enforce' })
  assert.equal(t.parseDiffLine('rates.cache_read: 0.1 -> 0.2').label, 'Rates: Cache read weight')
  assert.equal(t.parseDiffLine('events.keep_files: 5 -> 9').label, 'events.keep_files')
  assert.equal(t.parseDiffLine('garbage').label, 'garbage')
})
