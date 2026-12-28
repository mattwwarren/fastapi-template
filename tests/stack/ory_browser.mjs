// Transport, discovery, tenant and failure checks the companion scenario does not make.
//
// Runs in a real Chromium against the live edge. ORY_GATE_WEB_PROJECT supplies
// Playwright, ORY_GATE_CHROMIUM_ARGS the host mapping and trust for the run.
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { join } from 'node:path'
import { ask } from './ory_harness.mjs'

const require = createRequire(join(process.env.ORY_GATE_WEB_PROJECT, 'package.json'))
const { chromium } = require('@playwright/test')

const origin = process.env.ORY_GATE_ORIGIN
const passed = []

async function check(name, body) {
  await body()
  passed.push(name)
  console.log(`ORY_GATE_BROWSER_PASS ${name}`)
}

const call = (page, path, options = {}) =>
  page.evaluate(
    async ({ url, init }) => {
      const response = await fetch(url, { credentials: 'include', ...init })
      const text = await response.text()
      return { status: response.status, text }
    },
    { url: path, init: options }
  )

const socket = (page, organizationId) =>
  page.evaluate(
    ({ url, organization }) =>
      new Promise((done) => {
        const connection = new WebSocket(url)
        const timer = setTimeout(() => done('timeout'), 10_000)
        const finish = (outcome) => {
          clearTimeout(timer)
          done(outcome)
        }
        connection.onerror = () => finish('refused')
        connection.onmessage = ({ data }) => {
          if (data.startsWith('0')) connection.send(`40${JSON.stringify({ org_id: organization })}`)
          else if (data.startsWith('40')) {
            // Left open so that worker events have somewhere to be delivered.
            window.gateSockets = [...(window.gateSockets ?? []), connection]
            finish('admitted')
          } else if (data.startsWith('44')) finish('denied')
        }
      }),
    { url: `${origin.replace('https:', 'wss:')}/ws/socket.io/?EIO=4&transport=websocket`, organization: organizationId }
  )

async function signIn(context, { email, password }) {
  const page = await context.newPage()
  await page.goto(`${origin}/login`)
  await page.getByLabel(/e[-\s]?mail/i).fill(email)
  await page.getByLabel(/password/i).fill(password)
  await page.getByRole('button', { name: /^sign in/i }).click()
  await page.getByRole('heading', { name: /dashboard/i }).waitFor()
  return page
}

const fixtures = await ask('provision')
const orgA = fixtures.organizations['org-a'].id
const orgB = fixtures.organizations['org-b'].id
const nonmember = fixtures.organizations.nonmember.id
const identity = fixtures.transportIdentity
const selected = { headers: { 'X-Selected-Org': orgA } }
const browser = await chromium.launch({ args: JSON.parse(process.env.ORY_GATE_CHROMIUM_ARGS) })
try {
  const context = await browser.newContext()
  const page = await signIn(context, identity)

  await check('discovery-is-metadata-only', async () => {
    const response = await call(page, '/api/organizations')
    assert.equal(response.status, 200)
    assert.ok(!response.text.includes(identity.email), 'discovery returned a member email')
    const body = JSON.parse(response.text)
    const organizations = body.items ?? body
    assert.ok(organizations.length >= 2)
    assert.ok(organizations.every((item) => (item.users ?? []).length === 0))
  })

  await check('selected-organization-pagination', async () => {
    assert.equal((await call(page, '/api/memberships')).status, 400)
    const first = JSON.parse((await call(page, '/api/memberships?page=1&size=1', selected)).text)
    const all = JSON.parse((await call(page, '/api/memberships?page=1&size=100', selected)).text)
    assert.equal(first.items.length, 1)
    assert.equal(first.total, all.items.length)
    assert.ok(all.items.every((item) => item.organization_id === orgA))
    assert.equal((await call(page, `/api/organizations/${orgB}`, selected)).status, 404)
    const outsider = { headers: { 'X-Selected-Org': nonmember } }
    assert.equal((await call(page, '/api/memberships', outsider)).status, 403)
  })

  await check('administrator-cannot-grant-owner', async () => {
    const count = async () =>
      JSON.parse((await call(page, '/api/memberships?page=1&size=100', selected)).text).total
    const before = await count()
    const refused = await call(page, '/api/memberships', {
      method: 'POST',
      headers: { 'X-Selected-Org': orgA, 'Content-Type': 'application/json' },
      body: JSON.stringify({ user_id: identity.user_id, organization_id: orgA, role: 'owner' }),
    })
    assert.equal(refused.status, 403)
    assert.equal(await count(), before)
  })

  await check('credential-and-identity-overrides', async () => {
    const forged = { headers: { 'X-Selected-Org': orgA, 'X-User-ID': orgB, 'X-User-Role': 'owner' } }
    const plain = await call(page, '/api/memberships?page=1&size=100', selected)
    const spoofed = await call(page, '/api/memberships?page=1&size=100', forged)
    assert.deepEqual([spoofed.status, spoofed.text], [200, plain.text])
    for (const headers of [{ 'X-Session-Token': 'forged' }, { Authorization: 'Bearer forged' }]) {
      const response = await call(page, '/api/memberships', {
        headers: { 'X-Selected-Org': orgA, ...headers },
      })
      assert.equal(response.status, 403)
    }
    assert.equal((await call(page, '/api/memberships?session_token=forged', selected)).status, 403)
    assert.equal((await call(page, '/api/_admin/internal/check-service')).status, 403)
  })

  await check('socket-admission-and-event-isolation', async () => {
    assert.equal(await socket(page, orgA), 'admitted')
    assert.equal(await socket(page, orgB), 'admitted')
    assert.equal(await socket(page, nonmember), 'denied')
    const events = await ask('events', { after: 0 })
    for (const alias of ['org-a', 'org-b']) {
      assert.ok(
        events.some((item) => item.organizationAlias === alias && item.eventDelivery === 'delivered'),
        `no worker event reached ${alias}`
      )
    }
    assert.ok(events.every((item) => item.organizationAlias !== 'nonmember' || !item.admittedOrganizationId))
  })

  await check('anonymous-is-refused', async () => {
    const anonymous = await browser.newContext()
    const visitor = await anonymous.newPage()
    await visitor.goto(`${origin}/login`)
    assert.equal((await call(visitor, '/api/organizations')).status, 401)
    assert.equal(await socket(visitor, orgA), 'refused')
    await anonymous.close()
  })

  await check('identity-outage-fails-closed', async () => {
    await ask('kratos_stop')
    try {
      const response = await call(page, '/api/memberships', selected)
      assert.ok(response.status >= 400, `an outage returned ${response.status}`)
    } finally {
      await ask('kratos_start')
    }
    assert.equal((await call(page, '/api/memberships', selected)).status, 200)
  })
} finally {
  await browser.close()
}
console.log(`ORY_GATE_BROWSER_SUMMARY passed=${passed.length}`)
