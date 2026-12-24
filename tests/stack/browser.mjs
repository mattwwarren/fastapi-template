import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { randomUUID } from 'node:crypto'
import path from 'node:path'

const require = createRequire(path.join(process.cwd(), 'package.json'))
const { chromium } = require('@playwright/test')

const environment = process.env
const requiredEnvironment = [
  'STACK_GATEWAY_URL',
  'STACK_VITE_URL',
  'STACK_API_ROOT',
  'STACK_WORKER_ROOT',
  'STACK_OPENAPI_PATH',
  'STACK_REDIS_URL',
  'STACK_EVENT_DRIVER',
]
for (const name of requiredEnvironment) {
  assert.ok(environment[name], `${name} must be set`)
}

const gatewayUrl = environment.STACK_GATEWAY_URL
const viteUrl = environment.STACK_VITE_URL
const apiRoot = environment.STACK_API_ROOT
const workerRoot = environment.STACK_WORKER_ROOT
const openapiPath = environment.STACK_OPENAPI_PATH
const redisUrl = environment.STACK_REDIS_URL
const eventDriver = environment.STACK_EVENT_DRIVER
const gatewayIssuer = 'https://stack-gateway.test/'
const organizationA = '1472a612-3626-4a42-ae0d-0b9b25bcb97f'
const organizationB = 'f11800bf-4482-43c5-b365-122f54d47fd8'
const applicationUserA = 'df3dd703-59a7-4b44-9e59-53f22a9e39f3'
const applicationUserB = 'b0ca8732-87d7-4253-bf06-128b920572e4'
const eventNames = [
  'task_status_changed',
  'task_progress',
  'task_completed',
  'task_failed',
]
const browser = await chromium.launch({ headless: true })
const contexts = []

function pageUrl({ organization, task }) {
  const query = new URLSearchParams({ gateway: gatewayUrl, task })
  if (organization) query.set('org', organization)
  return `${viteUrl}/stack-contract.html?${query.toString()}`
}

async function openSession({ session, organization, task }) {
  const context = await browser.newContext()
  contexts.push(context)
  if (session) {
    await context.addCookies([
      {
        name: 'stack_session',
        value: session,
        url: gatewayUrl,
        httpOnly: true,
        sameSite: 'Lax',
      },
    ])
  }
  const page = await context.newPage()
  await page.goto(pageUrl({ organization, task }), { waitUntil: 'domcontentloaded' })
  await page.waitForFunction(
    () => window.__stackContract?.api.users !== null && window.__stackContract?.api.principal !== null,
    null,
    { timeout: 15_000 },
  )
  return { context, page }
}

async function waitForSocket(page, accepted) {
  await page.waitForFunction(
    (shouldConnect) => {
      const status = window.__stackContract?.socket.status
      return shouldConnect ? status === 'connected' : status === 'rejected'
    },
    accepted,
    { timeout: 15_000 },
  )
}

async function snapshot(page) {
  return page.evaluate(() => window.__stackContract)
}

function assertPrincipal(result, expectedStatus, expectedId, expectedSubject, expectedEmail) {
  assert.equal(result.api.principal.status, expectedStatus, 'gateway principal HTTP status')
  if (expectedId) {
    assert.equal(result.api.principal.body.id, expectedId)
    assert.equal(result.api.principal.body.subject, expectedSubject)
    assert.equal(result.api.principal.body.issuer, gatewayIssuer)
    assert.equal(result.api.principal.body.email, expectedEmail)
    assert.equal(result.api.principal.body.organization_id, null)
  }
}

function assertEventRoom(result, taskId) {
  assert.equal(result.events.length, eventNames.length, 'each room receives exactly four task events')
  assert.deepEqual(
    result.events.map((event) => event.eventName),
    eventNames,
  )
  for (const event of result.events) {
    assert.equal(event.type, event.eventName, 'event discriminator matches the Socket.IO event')
    assert.equal(event.task_id, taskId, 'event stays in its selected organization room')
  }
}

try {
  const taskA = randomUUID()
  const taskB = randomUUID()
  const validA = await openSession({
    session: 'session-mismatch',
    organization: organizationA,
    task: taskA,
  })
  const validB = await openSession({
    session: 'session-b',
    organization: organizationB,
    task: taskB,
  })
  await Promise.all([waitForSocket(validA.page, true), waitForSocket(validB.page, true)])

  const validAState = await snapshot(validA.page)
  const validBState = await snapshot(validB.page)
  assert.equal(validAState.listenersReady, true)
  assert.equal(validBState.listenersReady, true)
  assert.equal(validAState.api.users.status, 200)
  assert.equal(validBState.api.users.status, 200)
  assertPrincipal(validAState, 200, applicationUserA, 'e212f2da-2d8c-49c5-a856-0e008fed94c1', 'stack-user-a@example.com')
  assertPrincipal(validBState, 200, applicationUserB, '801a623b-9ea8-42df-8062-dd5f850d7941', 'stack-user-b@example.com')

  const rejectedCases = [
    { name: 'missing gateway identity', session: null, organization: organizationA, users: 401, principal: 401 },
    { name: 'invalid gateway signature', session: 'session-invalid', organization: organizationA, users: 401, principal: 401 },
    { name: 'expired gateway credential', session: 'session-expired', organization: organizationA, users: 401, principal: 401 },
    { name: 'missing organization selector', session: 'session-a', organization: null, users: 200, principal: 200 },
    { name: 'unowned organization selector', session: 'session-a', organization: organizationB, users: 403, principal: 200 },
  ]
  for (const testCase of rejectedCases) {
    const rejected = await openSession({
      session: testCase.session,
      organization: testCase.organization,
      task: randomUUID(),
    })
    await waitForSocket(rejected.page, false)
    const result = await snapshot(rejected.page)
    assert.equal(result.api.users.status, testCase.users, `${testCase.name}: /users status`)
    assertPrincipal(result, testCase.principal)
  }

  const publish = spawnSync(
    'uv',
    [
      'run',
      'python',
      eventDriver,
      '--worker-package',
      environment.STACK_WORKER_PACKAGE ?? 'worker_template',
      '--openapi-path',
      openapiPath,
      '--redis-url',
      redisUrl,
      '--org-a',
      organizationA,
      '--org-b',
      organizationB,
      '--task-a',
      taskA,
      '--task-b',
      taskB,
    ],
    {
      cwd: workerRoot,
      encoding: 'utf8',
      timeout: 120_000,
      env: { ...environment, PYTHONPATH: apiRoot },
    },
  )
  if (publish.error) throw publish.error
  assert.equal(publish.status, 0, `worker event publisher failed:\n${publish.stdout}\n${publish.stderr}`)
  assert.match(publish.stdout, /STACK_EVENTS_PUBLISHED=8/)

  await Promise.all(
    [validA.page, validB.page].map((page) =>
      page.waitForFunction(
        () => window.__stackContract.events.length === 4,
        null,
        { timeout: 15_000 },
      ),
    ),
  )
  assertEventRoom(await snapshot(validA.page), taskA)
  assertEventRoom(await snapshot(validB.page), taskB)
  process.stdout.write('STACK_BROWSER_AUTH_AND_EVENTS=passed\n')
} finally {
  await Promise.allSettled(contexts.map((context) => context.close()))
  await browser.close()
}
