import { describe, expect, it } from 'vitest'
import type { UsageGroup, UsageReport, UsageTotals } from './types'
import { formatCost, formatDuration, formatShare, formatTokens, taskOfRun, totalTokens, usageInsights, withLive } from './usage'

const totals = (over: Partial<UsageTotals> = {}): UsageTotals => ({
  runs: 1, cost_usd: 10, turns: 1, seconds: 1, errors: 0, first_at: 0, last_at: 0,
  input_tokens: 0, cache_write_tokens: 0, cache_read_tokens: 0, output_tokens: 0, ...over,
})
const group = (key: string, kind: string, over: Partial<UsageTotals> = {}): UsageGroup => ({ ...totals(over), key, kind })

function report(total: UsageTotals, by_kind: UsageGroup[], by_model: UsageGroup[]): UsageReport {
  const period = { total, by_kind, by_model, top: [] }
  return { windows: {}, limit_per_dollar: null, history: [], periods: { '5h': period, '24h': period, '7d': period } }
}

describe('usage formatting', () => {
  it('shortens token counts', () => {
    expect([formatTokens(950), formatTokens(1500), formatTokens(123_456), formatTokens(2_345_678)]).toEqual(['950', '1.5k', '123k', '2.35M'])
  })
  it('formats cost, time and shares', () => {
    expect([formatCost(0.004), formatCost(2.5), formatCost(0)]).toEqual(['<$0.01', '$2.50', '$0.00'])
    expect([formatDuration(42), formatDuration(600), formatDuration(5400)]).toEqual(['42s', '10m', '1h 30m'])
    expect([formatShare(0.004), formatShare(0.054), formatShare(0.37)]).toEqual(['<1%', '5.4%', '37%'])
  })
  it('adds up every kind of token', () => {
    expect(totalTokens(totals({ input_tokens: 1, cache_write_tokens: 2, cache_read_tokens: 3, output_tokens: 4 }))).toBe(10)
  })
})

describe('usage insights', () => {
  it('points at cache writes, a dominant expensive model, errors and tasks', () => {
    const total = totals({ cache_write_tokens: 400, cache_read_tokens: 600, errors: 0 })
    const notes = usageInsights(
      report(total, [group('task', 'task', { cost_usd: 8, errors: 2 })], [group('claude-opus-5-5', 'task', { cost_usd: 9 })]),
      '5h',
    )
    expect(notes).toHaveLength(4)
    expect(notes[0]).toMatch(/^40% of the context was written to the cache/)
    expect(notes[1]).toMatch(/claude-opus-5-5/)
    expect(notes[2]).toMatch(/2 runs ended in an error/)
    expect(notes[3]).toMatch(/^Tasks used 80%/)
  })
  it('says nothing when there were no runs or nothing stands out', () => {
    expect(usageInsights(report(totals({ runs: 0 }), [], []), '5h')).toEqual([])
    const calm = totals({ cache_write_tokens: 10, cache_read_tokens: 990 })
    expect(usageInsights(report(calm, [group('chat', 'chat')], [group('claude-sonnet-5-5', 'chat')]), '5h')).toEqual([])
  })
})

describe('live task usage', () => {
  const tokens = { input_tokens: 10, cache_write_tokens: 0, cache_read_tokens: 1000, output_tokens: 90 }
  const live = { run_id: 1, kind: 'task', ref: 't1', model: 'm', tokens, calls: 3, cost_usd: 0.5, limit_share: 0.04 }

  it('maps a run to its task: the task itself, or a review of its worktree', () => {
    expect(taskOfRun('task', 't1')).toBe('t1')
    expect(taskOfRun('review', 'repo@t1')).toBe('t1')
    expect(taskOfRun('review', 'repo')).toBeNull()
    expect(taskOfRun('chat', 'c1')).toBeNull()
  })

  it('adds the running estimate to what the task used before', () => {
    const before = { ...tokens, runs: 1, cost_usd: 2, turns: 5, seconds: 60, errors: 0, first_at: 0, last_at: 0,
      reviews: 0, models: 'm', limit_share: 0.16 }
    expect(withLive(before, live)).toEqual({ tokens: 2200, cost: 2.5, share: 0.2 })
    expect(withLive(undefined, live)).toEqual({ tokens: 1100, cost: 0.5, share: 0.04 })
    expect(withLive(before, { ...live, cost_usd: null, limit_share: null })).toEqual({ tokens: 2200, cost: 2, share: 0.16 })
  })
})
