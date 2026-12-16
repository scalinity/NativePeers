import { expect, test } from 'claude-code/testing'
import { NOT_READY_MS, awaitedGeneration, continuing, live, openGenerations, refusalReport, terminalFromResult, unstartedGeneration } from '../hooks/liveness'
import type { NpInput, NpShadow } from '../types'

function shadow(extra: Partial<NpShadow> = {}): NpShadow {
  return { agentId: 'a1', workerId: 'w1', groupId: 'g1', generation: 1, provider: 'codex', title: 't', phase: 'STREAMING', deliveryOwner: 'mirror',
    cursor: 40, pendingRefs: {}, inputs: [], briefConsumed: true, terminals: [], session: 's', startedAt: 0, waits: 0, ...extra }
}

function input(extra: Partial<NpInput>): NpInput {
  return { uuid: 'u' + Math.random(), text: 'more', origin: 'parent-model', forwarded: true, attempts: 1, ...extra }
}

test('a running generation keeps the shadow waiting', () => {
  expect(live(shadow())).toBe(true)
  expect(openGenerations(shadow())).toEqual([1])
})

test('issue 62: a refused follow-up after the run completed ends the run instead of waiting on the ended generation', () => {
  // completeShadow cleared the kept report; the parent then sent a follow-up the bridge refused.
  const s = shadow({ phase: 'COMPLETED', terminals: [1], report: undefined, inputs: [input({ disposition: 'refused', reason: 'WORKER_FAILED' })] })
  expect(live(s)).toBe(false)
  const report = refusalReport(s)
  expect(report).toContain('WORKER_FAILED')
  expect(report).toContain('npeer result g1')
})

test('issue 62: a follow-up still to be forwarded, or admitted without a known generation, keeps the run live', () => {
  expect(live(shadow({ terminals: [1], inputs: [input({ forwarded: false, attempts: 0 })] }))).toBe(true)
  expect(live(shadow({ terminals: [1], inputs: [input({ disposition: 'queued', generation: undefined })] }))).toBe(true)
})

test('issue 62: a step with nothing running and no follow-up names that, not a refusal', () => {
  const s = shadow({ phase: 'COMPLETED', terminals: [1] })
  expect(live(s)).toBe(false)
  expect(refusalReport(s)).toContain('No task is running')
})

test('issue 62: the still-working wait names the newest open generation, never one that already ended', () => {
  const s = shadow({ generation: 1, terminals: [1], inputs: [input({ disposition: 'resumed', generation: 2 })] })
  expect(live(s)).toBe(true)
  expect(awaitedGeneration(s)).toBe(2)
  expect(openGenerations(s)).toEqual([2])
})

test('issue 62: a resumed generation that failed before it started is ended from its recorded result', () => {
  const s = shadow({ generation: 1, terminals: [1], inputs: [input({ disposition: 'resumed', generation: 2 })] })
  expect(unstartedGeneration(s)).toBe(2)
  const r = { task_id: 't2', generation: 2, status: 'failed', error: { code: 'PERMISSION_CAPABILITY_UNKNOWN', message: 'resume profile unknown' } }
  const t = terminalFromResult(r, 2, 40)!
  expect(t.kind).toBe('task.terminal')
  expect(t.generation).toBe(2)
  expect(t.task_id).toBe('t2')
  expect(t.data.status).toBe('failed')
  expect(t.data.error.code).toBe('PERMISSION_CAPABILITY_UNKNOWN')
  // Only that exact generation, in a terminal status, may end the wait.
  expect(terminalFromResult({ ...r, generation: 1 }, 2, 40)).toBe(undefined)
  expect(terminalFromResult({ ...r, status: 'running' }, 2, 40)).toBe(undefined)
  expect(terminalFromResult(undefined, 2, 40)).toBe(undefined)
})

test('an admitted follow-up queued behind the running generation is not mistaken for a silent one once that generation started', () => {
  expect(unstartedGeneration(shadow({ generation: 2, terminals: [1], inputs: [input({ disposition: 'queued', generation: 2 })] }))).toBe(undefined)
})

test('issue 62: CALLER_NOT_READY is retried with the same request for a bounded time that fits inside one step', () => {
  expect(NOT_READY_MS).toBeGreaterThan(30 * 1000)
  expect(NOT_READY_MS).toBeLessThan(8 * 60 * 1000)
})

test('a provider fallback keeps an ended worker running until the replacement is followed', () => {
  expect(continuing({ continued_by: { state: 'pending', from_generation: 1, task_id: 't1' } }, 'w1')).toBe(true)
  expect(continuing({ continued_by: { state: 'moved', worker_id: 'w2', task_id: 't1', generation: 1 } }, 'w1')).toBe(true)
  // Already following the replacement, or no continuation: nothing carries the run on.
  expect(continuing({ continued_by: { state: 'moved', worker_id: 'w2' } }, 'w2')).toBe(false)
  expect(continuing({ events: [] }, 'w1')).toBe(false)
  expect(continuing(undefined, 'w1')).toBe(false)
})
