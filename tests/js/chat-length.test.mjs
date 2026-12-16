// Chat length on the Desktop: advice wording (mirrors rtu/tools.py advice) and the subagent notes mode:
// node --import ./tests/js/register.mjs --test tests/js/chat-length.test.mjs
import test from 'node:test'
import assert from 'node:assert/strict'

const { _test: t } = await import('../../desktop/plugin.js')

const chat = over => ({ rule: 'chat_length', mode: 'enforce', events: 12, weekly_projection: 40_000,
  weekly_range: [40_000, 40_000], net_negative_events: 2, ...over })

test('chat_length advice talks about fresh chats, never "Enforce is paying off"', () => {
  const a = t.adviceFor(chat())
  assert.doesNotMatch(a.label, /paying off/i)
  assert.match(a.label, /fresh chat after the cutoff would save ~40k token-eq\/week over 12 long sessions/)
  assert.match(a.label, /restart not worth it in 2/)
  assert.notEqual(a.kind, 'enforce')
})

test('chat_length advice with no saving says the restart is not worth it, in any mode', () => {
  for (const mode of ['observe', 'enforce']) {
    const a = t.adviceFor(chat({ mode, weekly_projection: -3000, weekly_range: [-3000, -3000] }))
    assert.match(a.label, /Restart not worth it here/)
    assert.match(a.label, /over 12 sessions/)
    assert.doesNotMatch(a.label, /paying off|Worth enforcing/i)
  }
})

test('chat_length advice keeps the weak-evidence note and the no-events case', () => {
  assert.match(t.adviceFor(chat({ events: 2 })).label, /weak evidence/)
  assert.equal(t.adviceFor(chat({ events: 0 })).kind, 'none')
})

test('other rules keep the enforce wording', () => {
  assert.match(t.adviceFor(chat({ rule: 'big_output' })).label, /Enforce is paying off/)
})

test('subagent notes mode field: label, help, mode kind', () => {
  const f = t.FIELDS.find(x => x.key === 'rules.chat_length.subagent_mode')
  assert.ok(f, 'subagent_mode field exists')
  assert.equal(f.kind, 'mode')
  assert.equal(f.label, 'Subagent notes')
  assert.equal(f.help, 'Subagents only ever get warnings, never a stop.')
  assert.deepEqual(f.modeLabels, { enforce: 'Send' })
})

test('chat length section shows the subagent mode next to the subagent levels, not the main mode', () => {
  const keys = t.sectionFields('chat_length').map(f => f.key)
  assert.ok(!keys.includes('rules.chat_length.mode'), 'main mode lives in the row action')
  const i = keys.indexOf('rules.chat_length.subagent_mode')
  assert.ok(i >= 0)
  assert.equal(keys[i + 1], 'rules.chat_length.subagent_warn_messages')
  assert.equal(keys[i + 2], 'rules.chat_length.subagent_second_warn_messages')
  assert.ok(!t.sectionFields('big_output').some(f => f.kind === 'mode'))
})

const SETTINGS = { rules: { chat_length: { mode: 'observe', warn_messages: 120, cutoff_messages: 150,
  prompt_token_threshold: null, subagent_mode: 'observe', subagent_warn_messages: 200, subagent_second_warn_messages: 300 } } }

test('subagent mode change goes preview -> diff -> apply as one dotted key', async () => {
  const d = t.draftFrom(SETTINGS)
  assert.equal(d['rules.chat_length.subagent_mode'], 'observe')
  d['rules.chat_length.subagent_mode'] = 'off'
  const { changes, errors } = t.buildChanges(SETTINGS, d)
  assert.deepEqual(errors.filter(e => /Subagent notes/.test(e)), [])
  assert.deepEqual(changes['rules.chat_length.subagent_mode'], 'off')
  const calls = []
  const call = async (method, params) => {
    calls.push([method, params])
    return method.endsWith('preview')
      ? { ok: true, diff: ['rules.chat_length.subagent_mode: "observe" -> "off"'], errors: [], digest: 'dg' }
      : { ok: true, written: true }
  }
  const only = { 'rules.chat_length.subagent_mode': 'off' }
  const pending = await t.previewChanges(only, call)
  assert.deepEqual(pending.diff.map(t.parseDiffLine)[0],
    { key: 'rules.chat_length.subagent_mode', label: 'Chat length: Subagent notes', from: 'observe', to: 'off' })
  await t.applyPending(pending, call)
  assert.deepEqual(calls.map(c => c[0]), ['plugin.reduce-token-usage.settings.preview', 'plugin.reduce-token-usage.settings.apply'])
  assert.deepEqual(calls[1][1], { changes: only, expect: 'dg' })
})

test('a bad subagent mode is refused before any RPC', () => {
  const d = t.draftFrom(SETTINGS)
  d['rules.chat_length.subagent_mode'] = 'stop'
  const { changes, errors } = t.buildChanges(SETTINGS, d)
  assert.ok(!('rules.chat_length.subagent_mode' in changes))
  assert.ok(errors.some(e => /Subagent notes: off, observe or enforce/.test(e)))
})
