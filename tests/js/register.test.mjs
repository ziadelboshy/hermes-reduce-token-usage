// Registration: settings page, route, sidebar/rail row, palette rows:
// node --import ./tests/js/register.mjs --test tests/js/register.test.mjs
import test from 'node:test'
import assert from 'node:assert/strict'

const { host } = await import('@hermes/plugin-sdk')
const { default: plugin } = await import('../../desktop/plugin.js')

function fakeCtx({ settingsPage = true } = {}) {
  const ctx = { registered: [], pages: [], register(c) { this.registered.push(c); return () => {} } }
  if (settingsPage) ctx.registerSettingsPage = p => { ctx.pages.push(p); return () => {} }
  return ctx
}

test('default export: id matches the plugin folder and has register()', () => {
  assert.equal(plugin.id, 'reduce-token-usage')
  assert.equal(typeof plugin.register, 'function')
})

test('settings page goes through ctx.registerSettingsPage', () => {
  const ctx = fakeCtx()
  plugin.register(ctx)
  assert.equal(ctx.pages.length, 1)
  const [p] = ctx.pages
  assert.equal(p.id, 'settings')
  assert.equal(p.title, 'Reduce Token Usage')
  assert.equal(typeof p.render, 'function')
  assert.ok(!ctx.registered.some(c => c.area === 'settings.plugins'))
})

test('older hosts without registerSettingsPage get a settings.plugins contribution', () => {
  const ctx = fakeCtx({ settingsPage: false })
  plugin.register(ctx)
  const c = ctx.registered.find(x => x.area === 'settings.plugins')
  assert.ok(c)
  assert.equal(c.title, 'Reduce Token Usage')
})

test('route /reduce-token-usage and a matching sidebar.nav row (classic sidebar + redesign rail)', () => {
  const ctx = fakeCtx()
  plugin.register(ctx)
  const route = ctx.registered.find(c => c.area === 'routes')
  assert.deepEqual(route.data, { path: '/reduce-token-usage' })
  assert.equal(typeof route.render, 'function')
  const nav = ctx.registered.find(c => c.area === 'sidebar.nav')
  assert.equal(nav.data.label, 'Token usage')
  assert.equal(nav.data.path, '/reduce-token-usage')
  assert.equal(typeof nav.data.codicon, 'string')
  assert.equal(nav.data.tier, undefined, 'no tier: shown in Simple and Advanced mode')
  assert.equal(nav.render, undefined, 'sidebar.nav is a data contribution')
})

test('palette: settings + token usage rows navigate to the right places', () => {
  const ctx = fakeCtx()
  plugin.register(ctx)
  const rows = ctx.registered.filter(c => c.area === 'palette').map(c => c.data)
  assert.deepEqual(rows.map(r => r.label), ['Reduce Token Usage: settings', 'Reduce Token Usage: token usage'])
  const seen = []
  const nav = host.navigate
  host.navigate = p => seen.push(p)
  try { rows.forEach(r => r.run()) } finally { host.navigate = nav }
  assert.deepEqual(seen, ['/settings?plugin=reduce-token-usage', '/reduce-token-usage'])
  assert.equal(new Set(rows.map(r => r.id)).size, 2)
})

test('contribution ids are unique (the host namespaces them per plugin)', () => {
  const ctx = fakeCtx()
  plugin.register(ctx)
  const ids = ctx.registered.map(c => c.id)
  assert.equal(new Set(ids).size, ids.length)
})
