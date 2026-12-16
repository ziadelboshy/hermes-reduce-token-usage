// Desktop UI helpers: slider <-> number box, daily chart scaling, copy, scoped stylesheet:
// node --import ./tests/js/register.mjs --test tests/js/ui.test.mjs
import test from 'node:test'
import assert from 'node:assert/strict'

const { _test: t } = await import('../../desktop/plugin.js')
const { default: plugin } = await import('../../desktop/plugin.js')
const field = key => t.FIELDS.find(f => f.key === key)

test('every numeric field has a slider span inside its validation range', () => {
  for (const f of t.FIELDS) {
    if (!['int', 'num', 'optint'].includes(f.kind)) { assert.equal(f.slider, undefined, f.key); continue }
    const s = f.slider
    assert.ok(s && s.max > s.min && s.step > 0, f.key)
    if (f.min !== undefined) assert.ok(s.min >= f.min || (f.kind === 'optint'), f.key)
    if (f.max !== undefined) assert.ok(s.max <= f.max, f.key)
    // both slider ends are values the form accepts
    for (const v of [s.min, s.max]) {
      const r = t.parseField(f, t.fromSlider(f, v))
      assert.ok(!r.error, `${f.key} ${v}: ${r.error}`)
    }
  }
})

test('slider position follows the typed number, clamped to the slider span', () => {
  const f = field('rules.big_output.min_chars') // slider 1000..50000
  assert.equal(t.sliderValue(f, '8000'), 8000)
  assert.equal(t.sliderValue(f, ' 120000 '), 50000)
  assert.equal(t.sliderValue(f, '0'), 1000)
  assert.equal(t.sliderValue(f, ''), 1000)
  assert.equal(t.sliderValue(f, '8k'), 1000)
  assert.equal(t.sliderPct(f, '1000'), 0)
  assert.equal(t.sliderPct(f, '50000'), 100)
  assert.equal(t.sliderPct(f, '25500'), 50)
  assert.equal(t.sliderPct(f, '999999'), 100)
})

test('typing beyond the slider span keeps the exact value when validation allows it', () => {
  const f = field('rules.big_output.min_chars')
  assert.equal(t.beyondSlider(f, '120000'), true)
  assert.equal(t.beyondSlider(f, '8000'), false)
  assert.equal(t.beyondSlider(f, ''), false)
  assert.deepEqual(t.parseField(f, '120000'), { value: 120000 })
  const head = field('rules.big_output.head_lines') // validation max 10000, slider max 200
  assert.deepEqual(t.parseField(head, '5000'), { value: 5000 })
  assert.ok(t.parseField(head, '20000').error)
})

test('slider values become form text: whole ints, step precision for rates, 0 = off for the optional threshold', () => {
  assert.equal(t.fromSlider(field('rules.big_read.min_lines'), '850.4'), '850')
  assert.equal(t.fromSlider(field('rates.followup_rate'), '0.38000000000000006'), '0.38')
  assert.equal(t.fromSlider(field('rates.cache_write'), '1.25'), '1.25')
  assert.equal(t.fromSlider(field('rates.cache_read'), '7'), '1') // clamped to the slider max
  const thr = field('rules.chat_length.prompt_token_threshold')
  assert.equal(t.fromSlider(thr, '0'), '')
  assert.equal(t.fromSlider(thr, '400000'), '400000')
  assert.deepEqual(t.parseField(thr, t.fromSlider(thr, '0')), { value: null })
  assert.equal(thr.label, 'Wrap up above (tokens)')
  assert.equal(thr.placeholder, 'Off')
  // a slider move then round-trips through buildChanges like typed text
  const s = { rules: { chat_length: { prompt_token_threshold: null } } }
  const d = { 'rules.chat_length.prompt_token_threshold': t.fromSlider(thr, '300000') }
  assert.deepEqual(t.buildChanges(s, d).changes, { 'rules.chat_length.prompt_token_threshold': 300000 })
})

test('daily chart: bars = live + legacy rule events, line = token_eq, both scaled to the plot', () => {
  const daily = [
    { date: '2026-12-11', token_eq: 0, api_calls: 0, rule_events: 1, legacy_events: 3 },
    { date: '2026-12-12', token_eq: 500, api_calls: 2, rule_events: 0, legacy_events: 0 },
    { date: '2026-12-13', token_eq: 1000, api_calls: 4, rule_events: 2, legacy_events: 0 },
  ]
  const m = t.chartModel(daily, { w: 300, h: 100, pt: 10, pb: 0 })
  assert.equal(m.n, 3)
  assert.equal(m.maxBar, 4)
  assert.equal(m.maxEq, 1000)
  assert.deepEqual(m.bars.map(b => b.h), [90, 0, 45])
  assert.deepEqual(m.bars.map(b => b.y), [10, 100, 55])
  assert.deepEqual(m.bars.map(b => b.x), [20, 120, 220])
  assert.deepEqual(m.points, [[50, 100], [150, 55], [250, 10]])
  assert.equal(m.line, 'M50 100 L150 55 L250 10')
  assert.ok(m.area.startsWith(m.line) && m.area.endsWith('Z'))
})

test('daily chart: empty, all-zero and junk input never divide by zero', () => {
  assert.equal(t.chartModel(undefined).n, 0)
  assert.equal(t.chartModel([]).line, '')
  const z = t.chartModel([{ date: 'a' }, { date: 'b', token_eq: -5, rule_events: 'x' }], { w: 200, h: 50, pt: 0, pb: 0 })
  assert.deepEqual(z.bars.map(b => b.h), [0, 0])
  assert.deepEqual(z.points.map(p => p[1]), [50, 50])
  assert.equal(z.maxEq, 0)
})

test('day labels anchor on the newest day and thin out on long windows', () => {
  const mk = n => Array.from({ length: n }, (_, i) => ({ date: `2026-12-${String(i + 1).padStart(2, '0')}` }))
  assert.deepEqual(t.dayLabels(mk(3)), ['12-01', '12-02', '12-03'])
  const l15 = t.dayLabels(mk(15))
  assert.equal(l15[14], '12-15')
  assert.equal(l15[13], '')
  assert.equal(l15.filter(Boolean).length, 8)
  const l31 = t.dayLabels(mk(31))
  assert.equal(l31[30], '12-31')
  assert.ok(l31.filter(Boolean).length <= 8)
})

test('day tooltip text', () => {
  assert.equal(t.dayTip({ date: '2026-12-13', token_eq: 695495, api_calls: 1, rule_events: 0, legacy_events: 147 }),
    '2026-12-13 · 695k token-eq · 1 API call · 0 rule events · 147 legacy')
  assert.equal(t.dayTip({ date: '2026-12-01', token_eq: 0, api_calls: 0, rule_events: 1, legacy_events: 0 }),
    '2026-12-01 · no API calls · 1 rule event')
  assert.equal(t.tipAlign(0, 15), 'start')
  assert.equal(t.tipAlign(7, 15), 'center')
  assert.equal(t.tipAlign(14, 15), 'end')
})

test('count-up eases out over 900 ms and lands exactly on the target', () => {
  assert.equal(t.countFrame(87398, 0), 0)
  assert.equal(t.countFrame(87398, 900), 87398)
  assert.equal(t.countFrame(87398, 5000), 87398)
  const half = t.countFrame(1000, 450)
  assert.ok(half > 500 && half < 1000, half) // ease-out: past halfway at half time
  assert.equal(t.countFrame(-200, 900), -200)
})

test('copy: plurals, range label only when the ends differ, no zero "not worth it" clause', () => {
  assert.equal(t.plural(1, 'long session'), '1 long session')
  assert.equal(t.plural(3, 'long session'), '3 long sessions')
  assert.equal(t.plural(1602, 'legacy row'), '1,602 legacy rows')
  assert.equal(t.rangeLabel([87398, 87398]), '')
  assert.equal(t.rangeLabel([-4200, 31000]), 'range \u22124.2k\u201331k')
  assert.equal(t.rangeLabel(null), '')
  const chat = { rule: 'chat_length', mode: 'observe', events: 1, weekly_projection: 87398, weekly_range: [87398, 87398], net_negative_events: 0 }
  const a = t.adviceFor(chat).label
  assert.match(a, /over 1 long session \(few events/)
  assert.doesNotMatch(a, /not worth it/)
  assert.match(t.adviceFor({ ...chat, events: 6, net_negative_events: 2 }).label, /over 6 long sessions; restart not worth it in 2$/)
  assert.match(t.adviceFor({ ...chat, weekly_projection: -10 }).label, /over 1 session\)/)
})

test('legacy footer line: totals, window count, no "0 tokens removed"', () => {
  const report = { legacy: { rows: 1510, est_tokens_removed: 0 } }
  assert.equal(t.legacyLine(report, { legacy_rows: 1602 }),
    '1,602 legacy rows imported from an older log (1,510 in this window), not counted in savings')
  assert.equal(t.legacyLine({ legacy: { rows: 1, est_tokens_removed: 2500 } }, null),
    '1 legacy row imported from an older log (1 in this window), not counted in savings · about 2.5k tokens removed (legacy estimate)')
  assert.equal(t.legacyLine({ legacy: { rows: 0 } }, { legacy_rows: 0 }), '')
  assert.equal(t.legacyLine({ legacy: { rows: 0 } }, { legacy_rows: 40 }),
    '40 legacy rows imported from an older log (0 in this window), not counted in savings')
})

test('rule badge, gauge shares, hero total and settings impact chip', () => {
  const r = over => ({ rule: 'big_output', mode: 'observe', events: 40, weekly_projection: 9000, weekly_range: [1, 20000], net_negative_events: 0, ...over })
  assert.deepEqual(t.ruleBadge(r({ mode: 'off' })), { tone: 'off', label: 'Off' })
  assert.equal(t.ruleBadge(r()).label, 'Observing')
  assert.equal(t.ruleBadge(r({ events: 2 })).tone, 'warn')
  assert.equal(t.ruleBadge(r({ mode: 'enforce', weekly_range: [-3, -3] })).tone, 'bad')
  assert.equal(t.ruleBadge(r({ mode: 'enforce', weekly_range: [3, 3] })).label, 'Enforcing')
  const rules = [r({ rule: 'a', weekly_projection: 3000 }), r({ rule: 'b', weekly_projection: 1000 }), r({ rule: 'c', weekly_projection: -500 })]
  assert.deepEqual(t.gaugeFracs(rules), { a: 0.75, b: 0.25, c: 0 })
  assert.deepEqual(t.gaugeFracs([r({ rule: 'a', weekly_projection: 0 })]), { a: 0 })
  assert.deepEqual(t.heroTotals(rules), { weekly: 3500, events: 120 })
  assert.equal(t.impactFor(null, { error: true }).text, 'Projection unavailable')
  assert.match(t.impactFor(r({ events: 0 })).text, /No events yet/)
  const im = t.impactFor(r({ weekly_projection: 87398, weekly_range: [87398, 87398] }), { days: 14 })
  assert.equal(im.tone, 'pos')
  assert.equal(im.text, '\u2248 87k token-eq / week · last 14 days')
  assert.match(t.impactFor(r({ weekly_range: [-500, 20000] })).text, /range \u2212500\u201320k/)
})

test('save bar summary names the first changes and counts the rest', () => {
  const s = { rules: { big_read: { min_lines: 800, allow_globs: [] }, chat_length: { prompt_token_threshold: null } }, rates: { followup_rate: 0.38 } }
  assert.equal(t.changeSummary(s, { 'rules.big_read.min_lines': 1000 }), 'Big read: Trigger above (lines) 800 \u2192 1000')
  assert.equal(t.changeSummary(s, { 'rules.big_read.min_lines': 1000, 'rules.chat_length.prompt_token_threshold': 400000, 'rates.followup_rate': 0.3, 'rules.big_read.allow_globs': ['a', 'b'] }),
    'Big read: Trigger above (lines) 800 \u2192 1000; Chat length: Wrap up above (tokens) off \u2192 400000 +2 more')
  assert.equal(t.changeSummary(s, {}), '')
})

test('stylesheet: theme tokens only, every class rtu- prefixed, motion off under reduced motion', () => {
  assert.doesNotMatch(t.CSS, /#[0-9a-f]{3,8}\b|\brgba?\(|\bhsla?\(|\b(white|black)\b(?!-)/i)
  const classes = [...t.CSS.matchAll(/\.(-?[a-zA-Z_][\w-]*)/g)].map(m => m[1])
  assert.ok(classes.length > 50)
  assert.deepEqual([...new Set(classes.filter(c => !c.startsWith('rtu-') && c !== 'dark'))], [])
  assert.match(t.CSS, /container:rtu\/inline-size/)
  assert.match(t.CSS, /@container rtu \(max-width:719px\)/)
  assert.match(t.CSS, /:root:not\(\.dark\) \.rtu-root/)
  assert.match(t.CSS, /@media \(prefers-reduced-motion:reduce\)\{[^}]*animation:none!important;transition:none!important/)
  assert.doesNotMatch(t.CSS, /grid-cols-\[/)
})

function fakeDoc() {
  const nodes = []
  const head = {
    appendChild(el) { nodes.push(el); el.parentNode = head },
  }
  return {
    nodes, head,
    createElement: () => ({ id: '', textContent: '', parentNode: null, remove() { const i = nodes.indexOf(this); if (i >= 0) nodes.splice(i, 1); this.parentNode = null } }),
    getElementById: id => nodes.find(n => n.id === id) || null,
  }
}

test('styles: injected once, a hot reload replaces the old copy, dispose removes only its own', () => {
  const doc = fakeDoc()
  const off1 = t.injectStyles(doc)
  assert.equal(doc.nodes.length, 1)
  assert.equal(doc.nodes[0].id, 'rtu-styles')
  assert.equal(doc.nodes[0].textContent, t.CSS)
  const off2 = t.injectStyles(doc) // hot reload before the old dispose ran
  assert.equal(doc.nodes.length, 1)
  off1() // late dispose of the old copy leaves the new one alone
  assert.equal(doc.nodes.length, 1)
  off2()
  assert.equal(doc.nodes.length, 0)
  assert.equal(typeof t.injectStyles(null), 'function')
})

test('register() wires the stylesheet remover to ctx.onDispose', () => {
  const doc = fakeDoc()
  const prev = globalThis.document
  globalThis.document = doc
  try {
    const disposers = []
    const ctx = { register() { return () => {} }, registerSettingsPage() { return () => {} }, onDispose: fn => disposers.push(fn) }
    plugin.register(ctx)
    assert.equal(doc.nodes.length, 1)
    assert.equal(disposers.length, 1)
    disposers.forEach(fn => fn())
    assert.equal(doc.nodes.length, 0)
  } finally {
    if (prev === undefined) delete globalThis.document
    else globalThis.document = prev
  }
})

test('diff values drop JSON quotes; numbers and lists stay as they are', () => {
  const r = t.parseDiffLine('rules.big_read.mode: "observe" -> "enforce"')
  assert.equal(r.from, 'observe'); assert.equal(r.to, 'enforce')
  assert.equal(t.parseDiffLine('rules.big_read.min_lines: 800 -> 1000').to, '1000')
  assert.equal(t.unquote('["a"]'), '["a"]')
})

test('hero notes a young log only when it is shorter than the window', () => {
  assert.equal(t.dataDaysNote({ window: { data_days: 7 } }, 30), ' (weekly from 7 days of data)')
  assert.equal(t.dataDaysNote({ window: { data_days: 7 } }, 7), '')
  assert.equal(t.dataDaysNote({ window: {} }, 14), '')
})
