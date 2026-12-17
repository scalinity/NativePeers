// Whether a shadow still has a task generation to wait for. Pure: no $, so the step, the mirror tool's
// wait and the tests share one answer. A shadow waits only on work that can still end; once every
// generation it knows of has ended and no follow-up started another, it must end its run instead of
// polling a worker with nothing left to run (issue 62).
import type { NpShadow } from '../types'
import type { Activity } from './mirror'
import { unforwarded } from './inputs'

// The bridge answers CALLER_NOT_READY while the worker is starting or releasing, before anything is
// sent: the same request ID may be sent again, and the bridge admits it once.
export const NOT_READY = 'CALLER_NOT_READY'
export const NOT_READY_MS = 120 * 1000
export const NOT_READY_PAUSE_MS = 2000

function accepted(i: NpShadow['inputs'][number]): boolean {
  return i.forwarded && i.disposition !== undefined && i.disposition !== 'refused'
}

// Generations that started or were admitted and have no task.terminal yet, oldest first.
export function openGenerations(s: NpShadow): number[] {
  const open = new Set<number>()
  if (!s.terminals.includes(s.generation)) open.add(s.generation)
  for (const i of s.inputs)
    if (accepted(i) && i.generation !== undefined && !s.terminals.includes(i.generation)) open.add(i.generation)
  return [...open].sort((a, b) => a - b)
}

// True while some generation can still end, or a follow-up is still to be forwarded.
export function live(s: NpShadow): boolean {
  return openGenerations(s).length > 0 || unforwarded(s.inputs).length > 0 || s.inputs.some(i => accepted(i) && i.generation === undefined)
}

// The newest generation a wait is for: what the mirror's 'still working' call names.
export function awaitedGeneration(s: NpShadow): number {
  const open = openGenerations(s)
  return open.length ? open[open.length - 1]! : s.generation
}

// An admitted follow-up's generation that never reported task.started: the only kind a silent failure
// (a controller that failed before its first turn) can leave without activity.
export function unstartedGeneration(s: NpShadow): number | undefined {
  const waiting = s.inputs.filter(i => accepted(i) && i.generation !== undefined && i.generation > s.generation && !s.terminals.includes(i.generation))
  return waiting.length ? Math.min(...waiting.map(i => i.generation!)) : undefined
}

// The run's report when no follow-up started a new generation and nothing was kept to hand back.
export function refusalReport(s: NpShadow): string {
  const reasons = [...new Set(s.inputs.filter(i => i.forwarded && i.disposition === 'refused').map(i => i.reason ?? 'refused'))]
  const handle = s.groupId ?? s.workerId ?? ''
  if (!reasons.length) return `No task is running on this worker. Its last result stays in NativePeers: npeer result ${handle}`.trimEnd()
  return `No new task started: the follow-up was not delivered (${reasons.join(', ')}). The worker's last result stays in NativePeers: npeer result ${handle}`.trimEnd()
}

const TERMINAL = ['completed', 'failed', 'canceled', 'interrupted', 'timed_out', 'not_delivered_budget', 'partial']

// A task.terminal built from the bridge's /result answer, for a generation whose task ended without any
// activity. Only an answer for exactly that generation, in a terminal status, qualifies.
export function terminalFromResult(r: any, generation: number, seq: number): Activity | undefined {
  if (!r || r.generation !== generation) return undefined
  const status = String(r.status ?? '').toLowerCase()
  if (!TERMINAL.includes(status)) return undefined
  const data: Record<string, unknown> = { status, final_text: '', synthesized: true }
  if (r.result_artifact_id) data.result_artifact_id = r.result_artifact_id
  if (r.error && (r.error.code || r.error.message)) data.error = { code: String(r.error.code ?? 'UNKNOWN'), message: String(r.error.message ?? r.error.code ?? '').slice(0, 1000) }
  return { seq, kind: 'task.terminal', generation, task_id: r.task_id ?? undefined, item: null, data } as Activity
}

// A provider fallback carries the task on to another worker: the bridge says so with continued_by on an activity
// page, `pending` while the replacement is prepared and `moved` once it runs. Every generation on this worker may
// have ended then, but the run has not: the shadow follows the replacement instead of ending.
export function continuing(batch: any, workerId: string | undefined): boolean {
  const c = batch?.continued_by
  if (!c) return false
  if (c.state === 'pending') return true
  return c.state === 'moved' && !!c.worker_id && c.worker_id !== workerId
}
