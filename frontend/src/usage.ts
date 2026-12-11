// Token and cost usage of the agent's runs: per task, and the report behind the usage panel.
// Refreshed when the server says a run finished ('usage_changed'), a burst of those at most once a second.
// While a task's run goes, its live estimate ('run_progress') counts on top of what it used before.
import { create } from 'zustand'
import { api } from './api'
import type { RunProgress, TaskUsage, TokenCounts, UsageReport } from './types'

type UsageState = {
  tasks: Record<string, TaskUsage>
  report: UsageReport | null
  live: Record<string, RunProgress> // by task ID: the run it has going
  refresh: () => Promise<void>
}

// Runs that finished: their live estimate goes once the refreshed totals include them, so the
// numbers don't dip in between.
const finished = new Set<string>()

export const useUsage = create<UsageState>()((set) => ({
  tasks: {},
  report: null,
  live: {},
  async refresh() {
    const done = [...finished]
    finished.clear()
    const [tasks, report] = await Promise.all([api.taskUsage(), api.usage()])
    set((s) => {
      const live = { ...s.live }
      for (const key of done) delete live[key]
      return { tasks, report, live }
    })
  },
}))

// The task a run belongs to: a task's own runs have its ID as ref, its reviews "repo@task".
export function taskOfRun(kind: string, ref: string | null | undefined): string | null {
  if (!ref) return null
  if (kind === 'task') return ref
  if (kind === 'review' && ref.includes('@')) return ref.slice(ref.indexOf('@') + 1)
  return null
}

export function runProgress(p: RunProgress) {
  const task = taskOfRun(p.kind, p.ref)
  if (task) useUsage.setState((s) => ({ live: { ...s.live, [task]: p } }))
}

export function runFinished(kind: string, ref: string | null | undefined) {
  const task = taskOfRun(kind, ref)
  if (task) finished.add(task)
  refreshUsageSoon()
}

// A task's usage so far: its finished runs plus the one going now.
export function withLive(usage: TaskUsage | undefined, live: RunProgress | undefined) {
  const base = {
    tokens: usage ? totalTokens(usage) : 0,
    cost: usage?.cost_usd ?? 0,
    share: usage?.limit_share ?? null,
  }
  if (!live) return base
  return {
    tokens: base.tokens + totalTokens(live.tokens),
    cost: base.cost + (live.cost_usd ?? 0),
    share: live.limit_share == null ? base.share : (base.share ?? 0) + live.limit_share,
  }
}

let pending: ReturnType<typeof setTimeout> | null = null
export function refreshUsageSoon() {
  if (pending) return
  pending = setTimeout(() => {
    pending = null
    useUsage.getState().refresh().catch(() => {})
  }, 1000)
}

export function totalTokens(t: TokenCounts): number {
  return t.input_tokens + t.cache_write_tokens + t.cache_read_tokens + t.output_tokens
}

export function formatTokens(n: number): string {
  if (n < 1000) return String(n)
  if (n < 1_000_000) return `${n < 10_000 ? (n / 1000).toFixed(1) : Math.round(n / 1000)}k`
  return `${(n / 1_000_000).toFixed(n < 10_000_000 ? 2 : 1)}M`
}

export function formatCost(usd: number): string {
  return usd < 0.01 && usd > 0 ? '<$0.01' : `$${usd.toFixed(2)}`
}

export function formatDuration(seconds: number): string {
  if (seconds < 60) return `${Math.round(seconds)}s`
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`
  return `${Math.floor(seconds / 3600)}h ${Math.round((seconds % 3600) / 60)}m`
}

export function formatShare(share: number): string {
  const pct = share * 100
  return pct < 1 ? '<1%' : `${pct < 10 ? pct.toFixed(1) : Math.round(pct)}%`
}

// Several lines for a tooltip: each kind of token, and what it means for cost.
export function tokenBreakdown(t: TokenCounts): string {
  return [
    `Input: ${t.input_tokens.toLocaleString()}`,
    `Cache writes: ${t.cache_write_tokens.toLocaleString()} (context stored for reuse; the costly part of input)`,
    `Cache reads: ${t.cache_read_tokens.toLocaleString()} (context reused; about a twentieth of a write)`,
    `Output: ${t.output_tokens.toLocaleString()}`,
  ].join('\n')
}

// Short, plain observations about what drove usage, from the totals of a period.
export function usageInsights(report: UsageReport, period: keyof UsageReport['periods']): string[] {
  const { total, by_kind, by_model } = report.periods[period]
  const notes: string[] = []
  if (!total.runs) return notes
  const context = total.cache_write_tokens + total.cache_read_tokens
  if (context && total.cache_write_tokens / context > 0.1) {
    notes.push(
      `${formatShare(total.cache_write_tokens / context)} of the context was written to the cache rather than read from it. ` +
        'A write costs about 20 times a read: a session resumed after a long pause (say, after hitting a limit) ' +
        'or started fresh writes its whole history again.',
    )
  }
  const top = by_model[0]
  if (top?.key && by_model.length && top.cost_usd / total.cost_usd > 0.7 && /opus|fable/i.test(top.key)) {
    notes.push(
      `${formatShare(top.cost_usd / total.cost_usd)} of the usage ran on ${top.key}. Reviews and quick chats ` +
        'usually do fine on Sonnet: set models in config.yaml, or pick one per chat.',
    )
  }
  const failed = by_kind.reduce((sum, k) => sum + k.errors, 0)
  if (failed) notes.push(`${failed} run${failed > 1 ? 's' : ''} ended in an error; what they used is counted too.`)
  const parallel = by_kind.find((k) => k.key === 'task')
  if (parallel && parallel.cost_usd / total.cost_usd > 0.5) {
    notes.push(
      `Tasks used ${formatShare(parallel.cost_usd / total.cost_usd)}. Each runs a full agent plus reviews, so several at once ` +
        'use the limit several times as fast.',
    )
  }
  return notes
}
