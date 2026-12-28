// OryGatewayHarnessV1 for the companion React gateway scenario.
//
// ORY_GATE_RUN_DIR names the running disposable stack and ORY_GATE_ORIGIN its edge
// origin. Every method asks the private Python collector, which holds all raw
// identifiers, so nothing secret reaches an argument list or this process's output.
import { spawn } from 'node:child_process'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const templateRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..')

function required(name) {
  const value = process.env[name]
  if (!value) throw new Error(`${name} is required by the Ory gateway harness.`)
  return value
}

export function ask(operation, payload = {}) {
  const runDirectory = required('ORY_GATE_RUN_DIR')
  return new Promise((done, failed) => {
    const child = spawn(
      required('ORY_GATE_PYTHON'),
      ['tests/stack/ory_evidence.py', runDirectory],
      { cwd: templateRoot, stdio: ['pipe', 'pipe', 'pipe'] }
    )
    let output = ''
    let errors = ''
    child.stdout.on('data', (chunk) => {
      output += chunk
    })
    child.stderr.on('data', (chunk) => {
      errors += chunk
    })
    child.on('error', failed)
    child.on('close', (code) => {
      const line = output.split('\n').find((item) => item.startsWith('GATE_RESULT '))
      if (code === 0 && line) {
        done(JSON.parse(line.slice('GATE_RESULT '.length)))
        return
      }
      // Only the exception line: a traceback can quote runtime values.
      const reason = errors.trim().split('\n').at(-1) ?? ''
      failed(new Error(`Gateway harness ${operation} failed (${reason.slice(0, 200)})`))
    })
    child.stdin.end(JSON.stringify({ ...payload, operation }))
  })
}

const origin = process.env.ORY_GATE_ORIGIN

export default {
  contractVersion: 1,
  trustedFrontendOrigins: origin ? [origin] : [],
  async createRun({ frontendUrl, correlationId }) {
    if (new URL(frontendUrl).origin !== origin) {
      throw new Error('The frontend origin is not the running gate stack.')
    }
    return {
      correlationId,
      provision: () => ask('provision'),
      readRuntimeProvenance: () => ask('provenance'),
      readEvents: (afterSequence) => ask('events', { after: afterSequence ?? 0 }),
      commitServiceDenial: (input) => ask('deny', input),
      waitForDisconnect: (input) => ask('wait_disconnect', input),
      observeDeniedInterval: (input) => ask('observe_denied', input),
      restoreService: (input) => ask('restore', input),
      // The stack and its identities are disposable; the run owner removes them.
      cleanup: async () => {},
    }
  },
}
