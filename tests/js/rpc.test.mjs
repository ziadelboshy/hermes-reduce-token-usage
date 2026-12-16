// RPC payloads, preview -> apply flow, error and empty-state detection:
// node --import ./tests/js/register.mjs --test tests/js/rpc.test.mjs
import test from 'node:test'
import assert from 'node:assert/strict'

const { host } = await import('@hermes/plugin-sdk')
const { _test: t } = await import('../../desktop/plugin.js')

const P = 'plugin.reduce-token-usage.'

function spy(answers) {
  const calls = []
  const fn = async (method, params) => {
    calls.push([method, params])
    const a = answers[method]
    if (a instanceof Error) throw a
    return typeof a === 'function' ? a(params) : a
  }
  fn.calls = calls
  return fn
}

test('method names are plugin.reduce-token-usage.<name> (rtu/rpc.py METHODS)', () => {
  for (const m of ['report', 'settings.get', 'settings.preview', 'settings.apply', 'events.summary'])
    assert.equal(t.rpcMethod(m), `${P}${m}`)
})

test('preview then apply send the same {changes} with dotted keys', async () => {
  const changes = { 'rules.big_read.mode': 'enforce' }
  const call = spy({
    [`${P}settings.preview`]: { ok: true, diff: ['rules.big_read.mode: "observe" -> "enforce"'], errors: [], digest: 'd1' },
    [`${P}settings.apply`]: { ok: true, written: true, diff: ['x'], settings: {} },
  })
  const pending = await t.previewChanges(changes, call)
  assert.equal(call.calls.length, 1, 'preview never applies')
  assert.deepEqual(call.calls[0], [`${P}settings.preview`, { changes }])
  assert.equal(pending.empty, false)
  const res = await t.applyPending(pending, call)
  assert.deepEqual(call.calls[1], [`${P}settings.apply`, { changes, expect: 'd1' }])
  assert.equal(res.written, true)
})

test('apply sends back the digest of the preview it reviews', async () => {
  const call = spy({ [`${P}settings.preview`]: { ok: true, diff: ['x: 1 -> 2'], errors: [], digest: 'abc' }, [`${P}settings.apply`]: { ok: true } })
  const pending = await t.previewChanges({ x: 2 }, call)
  assert.equal(pending.digest, 'abc')
  await t.applyPending(pending, call)
  assert.deepEqual(call.calls[1][1], { changes: { x: 2 }, expect: 'abc' })
})

test('a preview of the shared settings carries the profiles it applies to', async () => {
  const call = spy({ [`${P}settings.preview`]: { ok: true, diff: ['rules.big_read.mode: "observe" -> "enforce"'], errors: [], applies_to: ['a', 'b'] } })
  assert.deepEqual((await t.previewChanges({ 'rules.big_read.mode': 'enforce' }, call)).appliesTo, ['a', 'b'])
  const own = spy({ [`${P}settings.preview`]: { ok: true, diff: ['x: 1 -> 2'], errors: [], applies_to: null } })
  assert.equal((await t.previewChanges({ x: 2 }, own)).appliesTo, null)
})

test('a preview with errors shows them and cannot be applied', async () => {
  const call = spy({ [`${P}settings.preview`]: { ok: false, diff: [], errors: ['rules.x: not a setting that can be changed'] } })
  const pending = await t.previewChanges({ 'rules.x': 1 }, call)
  assert.deepEqual(pending.errors, ['rules.x: not a setting that can be changed'])
  await assert.rejects(t.applyPending(pending, call), /preview first/)
  assert.equal(call.calls.length, 1)
})

test('empty change sets never hit the backend (the RPC rejects empty changes)', async () => {
  const call = spy({})
  const pending = await t.previewChanges({}, call)
  assert.equal(pending.empty, true)
  assert.equal(call.calls.length, 0)
  await assert.rejects(t.applyPending(pending, call), /preview first/)
  await assert.rejects(t.applyPending(null, call), /preview first/)
})

test('a preview with no diff (already at those values) cannot be applied', async () => {
  const call = spy({ [`${P}settings.preview`]: { ok: true, diff: [], errors: [] } })
  const pending = await t.previewChanges({ 'rules.big_read.mode': 'observe' }, call)
  assert.equal(pending.empty, true)
  await assert.rejects(t.applyPending(pending, call))
  assert.equal(call.calls.length, 1)
})

test('ok:false from apply or a raised preview error surfaces the text', async () => {
  await assert.rejects(t.previewChanges({ a: 1 }, spy({ [`${P}settings.preview`]: { ok: false, error: 'changes must be a non-empty object' } })), /non-empty/)
  const pending = { changes: { a: 1 }, diff: ['a'], errors: [], empty: false }
  await assert.rejects(t.applyPending(pending, spy({ [`${P}settings.apply`]: { ok: false, error: 'nothing written: x' } })), /nothing written/)
})

test('rpc() goes through host.request and turns ok:false into an error', async () => {
  const orig = host.request
  try {
    host.request = spy({ [`${P}report`]: p => ({ ok: true, days: p.days }) })
    assert.deepEqual(await t.rpc('report', { days: 7 }), { ok: true, days: 7 })
    assert.deepEqual(host.request.calls[0], [`${P}report`, { days: 7 }])
    host.request = spy({ [`${P}report`]: { ok: false, error: 'days must be an integer from 1 to 90' } })
    await assert.rejects(t.rpc('report', { days: 0 }), /from 1 to 90/)
    host.request = spy({ [`${P}report`]: null })
    await assert.rejects(t.rpc('report'), /No answer/)
  } finally { host.request = orig }
})

function withProfileAtom(name, fn) {
  const orig = host.state
  let value = name
  host.state = { profile: { get: () => value, listen: () => () => {} } }
  return Promise.resolve(fn(v => { value = v })).finally(() => { host.state = orig })
}

test('every RPC names the profile the page shows (the gateway routes it there)', () => withProfileAtom('alpha', async () => {
  const orig = host.request
  try {
    host.request = spy({ [`${P}settings.get`]: { ok: true, profile: 'alpha' } })
    await t.rpc('settings.get')
    assert.deepEqual(host.request.calls[0], [`${P}settings.get`, { profile: 'alpha' }])
  } finally { host.request = orig }
  const call = spy({ [`${P}settings.preview`]: { ok: true, diff: ['x: 1 -> 2'], errors: [], digest: 'd', profile: 'alpha' },
                     [`${P}settings.apply`]: { ok: true, written: true, profile: 'alpha' } })
  const pending = await t.previewChanges({ x: 2 }, call)
  assert.deepEqual(call.calls[0][1], { changes: { x: 2 }, profile: 'alpha' })
  assert.equal(pending.profile, 'alpha')
  await t.applyPending(pending, call)
  assert.deepEqual(call.calls[1][1], { changes: { x: 2 }, expect: 'd', profile: 'alpha' })
}))

test('an answer from another profile is refused, and so is a review made for another profile', () => withProfileAtom('alpha', async setProfile => {
  const orig = host.request
  try {
    host.request = spy({ [`${P}settings.get`]: { ok: true, profile: 'beta' } })
    await assert.rejects(t.rpc('settings.get'), /profile alpha, but profile beta answered/)
  } finally { host.request = orig }
  const wrong = spy({ [`${P}settings.preview`]: { ok: true, diff: ['x: 1 -> 2'], errors: [], digest: 'd', profile: 'beta' } })
  await assert.rejects(t.previewChanges({ x: 2 }, wrong), /answered/)
  const call = spy({ [`${P}settings.preview`]: { ok: true, diff: ['x: 1 -> 2'], errors: [], digest: 'd', profile: 'alpha' },
                     [`${P}settings.apply`]: { ok: true } })
  const pending = await t.previewChanges({ x: 2 }, call)
  setProfile('beta')  // the user focused another profile's chat while the review was open
  await assert.rejects(t.applyPending(pending, call), /profile changed since this review/)
  assert.equal(call.calls.length, 1, 'nothing sent')
}))

test('review rows come from structured items, so values with " -> " stay whole', () => {
  const pending = { diff: ['rules.big_read.allow_globs: [] -> ["a -> b"]'],
                    items: [{ key: 'rules.big_read.allow_globs', from: [], to: ['a -> b'] }] }
  assert.deepEqual(t.reviewRows(pending).map(r => [r.key, r.from, r.to]), [['rules.big_read.allow_globs', '[]', '["a -> b"]']])
  assert.deepEqual(t.reviewRows({ diff: ['rules.big_read.mode: "observe" -> "enforce"'] }).map(r => [r.from, r.to]), [['observe', 'enforce']])
  assert.equal(t.diffValue('enforce'), 'enforce')
  assert.equal(t.diffValue(null), 'null')
  assert.equal(t.diffValue(['a\u202eb']), '["a\\u202eb"]')  // bidi override shown escaped, like the prompt
  assert.equal(t.parseDiffLine('k: "x\u202e" -> "y"').from, 'x\\u202e')
  const big = 'k: ' + ' ->\n'.repeat(40000)  // the old regex fallback was quadratic here
  const t0 = Date.now(); t.parseDiffLine(big); assert.ok(Date.now() - t0 < 500)
})

test('errorText: disabled plugin / missing gateway explain how to enable it', () => {
  assert.match(t.errorText(new Error('Method not found (-32601)')), /hermes plugins enable reduce-token-usage/)
  assert.match(t.errorText(new Error('Hermes gateway unavailable')), /not reachable/)
  assert.match(t.errorText(Object.assign(new Error('plugin.reduce-token-usage.report'), { code: -32601 })), /not reachable/)
  assert.equal(t.errorText(new Error('boom')), 'boom')
  assert.match(t.errorText(new Error('profile_mismatch')), /cannot reach that profile's backend/)
  assert.equal(t.errorText(null), 'Something went wrong')
})

const report = rows => ({ window: { days: 14, rows }, rules: [], breakdowns: { by_tool: [] } })

test('page state: loading, error, empty, quiet, ready', () => {
  assert.equal(t.pageState({ loading: true }), 'loading')
  assert.equal(t.pageState({ error: new Error('x') }), 'error')
  assert.equal(t.pageState({ loading: false }), 'error')
  assert.equal(t.pageState({ report: report(0), summary: { rows: 0 } }), 'empty')
  assert.equal(t.pageState({ report: report(0) }), 'empty')
  assert.equal(t.pageState({ report: report(0), summary: { rows: 50 } }), 'quiet')
  assert.equal(t.pageState({ report: report(12), summary: { rows: 50 } }), 'ready')
  assert.equal(t.pageState({ report: report(12), error: new Error('stale refetch') }), 'ready')
})

test('top uncovered costs skip tools a rule covers; advice lines pair with rules in order', () => {
  const r = {
    breakdowns: { by_tool: [
      { tool: 'terminal', covered_by: 'big_output' }, { tool: 'skill_view', covered_by: null },
      { tool: 'read_file', covered_by: 'big_read' }, { tool: 'web_extract', covered_by: null }] },
    rules: [{ rule: 'big_read' }, { rule: 'big_output' }], advice: ['A', 'B'],
  }
  assert.deepEqual(t.topUncovered(r).map(b => b.tool), ['skill_view', 'web_extract'])
  assert.deepEqual(t.ruleRows(r).map(x => [x.rule, x.advice_text]), [['big_read', 'A'], ['big_output', 'B']])
  assert.deepEqual(t.topUncovered(undefined), [])
})
