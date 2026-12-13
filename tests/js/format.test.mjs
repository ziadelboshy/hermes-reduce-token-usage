// Number formatting and the advice rule:
// node --import ./tests/js/register.mjs --test tests/js/format.test.mjs
import test from 'node:test'
import assert from 'node:assert/strict'

const { _test: { fmtTok, fmtRange, fmtBytes, fmtTs, tone, adviceFor } } = await import('../../desktop/plugin.js')
const M = '\u2212'

test('token-equivalents use k and M', () => {
  assert.equal(fmtTok(0), '0')
  assert.equal(fmtTok(999), '999')
  assert.equal(fmtTok(1000), '1k')
  assert.equal(fmtTok(8240), '8.2k')
  assert.equal(fmtTok(18_600), '19k')
  assert.equal(fmtTok(186_000), '186k')
  assert.equal(fmtTok(999_700), '1M')
  assert.equal(fmtTok(1_250_000), '1.3M')
  assert.equal(fmtTok(240_000_000), '240M')
})

test('negative values carry a real minus sign; tiny negatives round to plain 0', () => {
  assert.equal(fmtTok(-18_600), `${M}19k`)
  assert.equal(fmtTok(-12), `${M}12`)
  assert.equal(fmtTok(-0.2), '0')
  assert.equal(tone(-5), 'neg')
  assert.equal(tone(5), 'pos')
  assert.equal(tone(0.3), 'zero')
})

test('missing numbers show a dash, never NaN', () => {
  for (const v of [null, undefined, '', 'x', NaN]) assert.equal(fmtTok(v), '—')
  assert.equal(fmtRange(null), '—')
  assert.equal(fmtBytes(undefined), '—')
  assert.equal(fmtTs(null), '—')
})

test('ranges read "low to high" and collapse when both ends agree', () => {
  assert.equal(fmtRange([-4200, 31_000]), `${M}4.2k to 31k`)
  assert.equal(fmtRange([12_000, 12_000]), '12k')
  assert.equal(fmtRange([1200, 1240]), '1.2k')  // same at display precision
})

test('bytes and timestamps', () => {
  assert.equal(fmtBytes(512), '512 B')
  assert.equal(fmtBytes(2048), '2.0 KB')
  assert.equal(fmtBytes(5_000_000), '4.8 MB')
  assert.equal(fmtTs('2026-12-13T09:41:07.123Z'), '2026-12-13 09:41 UTC')
})

const rule = over => ({ rule: 'big_output', mode: 'observe', events: 40, weekly_projection: 9000, weekly_range: [-500, 20_000], net_negative_events: 3, ...over })

test('advice: enforce only when the LOW end of weekly_range is positive', () => {
  assert.equal(adviceFor(rule({ weekly_range: [1, 20_000] })).kind, 'enforce')
  assert.equal(adviceFor(rule({ weekly_range: [0, 20_000] })).kind, 'keep')
  assert.equal(adviceFor(rule({ weekly_range: [-500, 20_000], weekly_projection: 9000 })).kind, 'keep')
  assert.match(adviceFor(rule({ weekly_range: [-500, 20_000] })).label, /Keep observe/)
  assert.match(adviceFor(rule({ weekly_range: [-900, -100] })).label, /Would not save/)
})

test('advice: a high point estimate alone never suggests enforce', () => {
  assert.notEqual(adviceFor(rule({ weekly_projection: 1e6, weekly_range: [-1, 2e6] })).kind, 'enforce')
})

test('advice: enforce rows that lose tokens suggest observe; no events = no advice', () => {
  assert.equal(adviceFor(rule({ mode: 'enforce', weekly_range: [-300, -300] })).kind, 'observe')
  assert.equal(adviceFor(rule({ mode: 'enforce', weekly_range: [300, 300] })).kind, 'keep')
  assert.equal(adviceFor(rule({ events: 0 })).kind, 'none')
  assert.equal(adviceFor(null).kind, 'none')
})

test('advice: few events are flagged as weak evidence', () => {
  assert.match(adviceFor(rule({ events: 2, weekly_range: [10, 20] })).label, /weak evidence/)
  assert.doesNotMatch(adviceFor(rule({ events: 50, weekly_range: [10, 20] })).label, /weak evidence/)
})
