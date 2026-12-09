import { Lightbulb, X } from 'lucide-react'
import { useEffect, useState } from 'react'
import { tabId, useApp } from '../store'
import type { TokenCounts, UsageReport, UsageTotals } from '../types'
import {
  formatCost, formatDuration, formatShare, formatTokens, tokenBreakdown, totalTokens, usageInsights, useUsage,
} from '../usage'

type Period = keyof UsageReport['periods']
const PERIODS: { key: Period; label: string }[] = [
  { key: '5h', label: 'Last 5 hours' },
  { key: '24h', label: 'Last 24 hours' },
  { key: '7d', label: 'Last 7 days' },
]
const WINDOW_LABELS: Record<string, string> = { five_hour: '5-hour limit', seven_day: 'Weekly limit' }
const KIND_LABELS: Record<string, string> = {
  chat: 'Chats', task: 'Tasks', review: 'Reviews', compact: 'Compactions', title: 'Chat titles', judge: 'Best-of-N judging',
}
const TOKEN_KINDS: { key: keyof TokenCounts; label: string; tone: string }[] = [
  { key: 'cache_read_tokens', label: 'Cache reads', tone: 'read' },
  { key: 'cache_write_tokens', label: 'Cache writes', tone: 'write' },
  { key: 'input_tokens', label: 'Input', tone: 'input' },
  { key: 'output_tokens', label: 'Output', tone: 'output' },
]

function resetIn(at: number): string {
  const s = at - Date.now() / 1000
  return s <= 0 ? 'resetting now' : `resets in ${formatDuration(s)}`
}

// The 5-hour limit's readings over the last day, as a small line chart.
function LimitHistory({ history }: { history: UsageReport['history'] }) {
  if (history.length < 2) return null
  const w = 640 // about the drawn width, so dots stay round
  const h = 48
  const t0 = Date.now() / 1000 - 86400
  const x = (ts: number) => ((ts - t0) / 86400) * w
  const y = (u: number) => h - Math.min(1, u) * h
  const points = history.map((r) => `${x(r.ts).toFixed(1)},${y(r.utilization).toFixed(1)}`).join(' ')
  return (
    <figure className="limit-history" aria-label="5-hour limit over the last 24 hours">
      <svg viewBox={`0 0 ${w} ${h}`} preserveAspectRatio="none" role="img">
        <line x1="0" x2={w} y1={y(0.8)} y2={y(0.8)} className="limit-hot" />
        <polyline points={points} className="limit-line" />
        {history.map((r) => <circle key={r.ts} cx={x(r.ts)} cy={y(r.utilization)} r="2" className="limit-dot" />)}
      </svg>
      <figcaption className="faint small">5-hour limit, last 24 hours (dashed: 80%)</figcaption>
    </figure>
  )
}

function TokenMix({ totals }: { totals: TokenCounts }) {
  const all = totalTokens(totals)
  if (!all) return null
  return (
    <div className="token-mix">
      <div className="token-bar" title={tokenBreakdown(totals)}>
        {TOKEN_KINDS.map((k) => (
          <span key={k.key} className={`token-seg ${k.tone}`} style={{ width: `${(totals[k.key] / all) * 100}%` }} />
        ))}
      </div>
      <div className="token-legend">
        {TOKEN_KINDS.map((k) => (
          <span key={k.key}>
            <span className={`token-dot ${k.tone}`} />
            {k.label} <span className="num">{formatTokens(totals[k.key])}</span>
          </span>
        ))}
      </div>
    </div>
  )
}

function Stat({ label, value, title }: { label: string; value: string; title?: string }) {
  return (
    <div className="usage-stat" title={title}>
      <span className="usage-stat-value num">{value}</span>
      <span className="faint small">{label}</span>
    </div>
  )
}

const NOT_TRACKED = 'Token counts are recorded from this version on; these runs have their cost only.'

// Runs from before token tracking have no counts: a dash, not a misleading 0.
function tokensOrDash(t: TokenCounts): string {
  const n = totalTokens(t)
  return n ? formatTokens(n) : '–'
}

function limitOf(cost: number, perDollar: number | null) {
  return perDollar ? `≈${formatShare(cost * perDollar)}` : '–'
}

export function UsagePanel({ onClose }: { onClose: () => void }) {
  const report = useUsage((s) => s.report)
  const refresh = useUsage((s) => s.refresh)
  const openTab = useApp((s) => s.openTab)
  const showError = useApp((s) => s.showError)
  const [period, setPeriod] = useState<Period>('5h')

  useEffect(() => {
    refresh().catch(showError)
    const escape = (e: KeyboardEvent) => e.key === 'Escape' && onClose()
    document.addEventListener('keydown', escape)
    return () => document.removeEventListener('keydown', escape)
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  const data = report?.periods[period]
  const total: UsageTotals | undefined = data?.total
  const perDollar = report?.limit_per_dollar ?? null

  return (
    <div className="overlay" onMouseDown={onClose}>
      <div className="usage-panel" role="dialog" aria-label="Usage" onMouseDown={(e) => e.stopPropagation()}>
        <div className="usage-head">
          <h2>Usage</h2>
          <div className="segmented text" role="tablist" aria-label="Period">
            {PERIODS.map((p) => (
              <button key={p.key} role="tab" aria-selected={period === p.key} className={period === p.key ? 'on' : ''} onClick={() => setPeriod(p.key)}>
                {p.label}
              </button>
            ))}
          </div>
          <div className="spacer" />
          <button className="icon-btn" onClick={onClose} aria-label="Close"><X size={15} /></button>
        </div>
        {!report || !data || !total ? (
          <p className="pad faint">Loading…</p>
        ) : (
          <div className="usage-body">
            {(Object.keys(report.windows).length > 0 || report.history.length > 1) && (
              <section>
                <h3 className="section-title">Plan limits</h3>
                {Object.entries(report.windows).map(([key, w]) => (
                  <div key={key} className="limit-row">
                    <span>{WINDOW_LABELS[key] ?? key}</span>
                    <div className="usage-bar wide">
                      <div className={`usage-fill ${w.utilization > 0.8 ? 'hot' : ''}`} style={{ width: `${Math.min(100, w.utilization * 100)}%` }} />
                    </div>
                    <span className="num">{Math.round(w.utilization * 100)}%</span>
                    <span className="faint small">{resetIn(w.resetsAt)}</span>
                  </div>
                ))}
                <LimitHistory history={report.history} />
                {perDollar && (
                  <p className="faint small">
                    Lately each $1 of usage has used about {formatShare(perDollar)} of the 5-hour limit. The estimates below
                    come from that; use of Claude elsewhere (a terminal, claude.ai) makes them run high.
                  </p>
                )}
              </section>
            )}
            <section>
              <h3 className="section-title">Agent usage</h3>
              {total.runs === 0 ? (
                <p className="faint small">No agent runs in this period.</p>
              ) : (
                <>
                  <div className="usage-stats">
                    <Stat label="tokens" value={tokensOrDash(total)} title={totalTokens(total) ? tokenBreakdown(total) : NOT_TRACKED} />
                    <Stat label="API-equivalent" value={formatCost(total.cost_usd)} title="What the same tokens would cost on the API; on a plan, a measure of its limits" />
                    <Stat label="of a 5-hour limit" value={limitOf(total.cost_usd, perDollar)} title="Estimated: more than 100% means more than one window's worth" />
                    <Stat label="runs" value={String(total.runs)} title={`${total.errors} ended in an error`} />
                    <Stat label="turns" value={String(total.turns)} title="Model calls with tool use, summed over runs" />
                    <Stat label="agent time" value={formatDuration(total.seconds)} title="Summed over runs; runs at the same time count each" />
                  </div>
                  <TokenMix totals={total} />
                </>
              )}
            </section>
            {usageInsights(report, period).length > 0 && (
              <section className="insights">
                {usageInsights(report, period).map((note) => (
                  <p key={note} className="small"><Lightbulb size={13} /> {note}</p>
                ))}
              </section>
            )}
            {data.top.length > 0 && (
              <section>
                <h3 className="section-title">Where it went</h3>
                <table className="usage-table">
                  <thead>
                    <tr><th>What</th><th>Tokens</th><th>Cost</th><th title="Estimated share of a 5-hour limit">Limit</th><th>Runs</th></tr>
                  </thead>
                  <tbody>
                    {data.top.map((row) => (
                      <tr
                        key={`${row.kind}:${row.key}`}
                        className={row.task_id ? 'clickable' : ''}
                        onClick={() => row.task_id && (openTab({ id: tabId.task(row.task_id), kind: 'task', taskId: row.task_id }), onClose())}
                        title={tokenBreakdown(row)}
                      >
                        <td>
                          <div className="usage-what">
                            <span className="ellipsis">{row.label}</span>
                            <span className="faint small">{KIND_LABELS[row.kind] ?? row.kind}</span>
                          </div>
                        </td>
                        <td className="num">{tokensOrDash(row)}</td>
                        <td className="num">{formatCost(row.cost_usd)}</td>
                        <td className="num">{limitOf(row.cost_usd, perDollar)}</td>
                        <td className="num">{row.runs}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </section>
            )}
            <div className="usage-split">
              {[{ title: 'By kind', rows: data.by_kind, name: (k: string | null) => KIND_LABELS[k ?? ''] ?? k ?? 'Other' },
                { title: 'By model', rows: data.by_model, name: (k: string | null) => k ?? 'Unknown (before tracking)' }].map((g) => (
                g.rows.length > 0 && (
                  <section key={g.title}>
                    <h3 className="section-title">{g.title}</h3>
                    {g.rows.map((row) => (
                      <div key={row.key ?? 'none'} className="share-row" title={tokenBreakdown(row)}>
                        <span className="ellipsis">{g.name(row.key)}</span>
                        <div className="usage-bar">
                          <div className="usage-fill" style={{ width: `${total.cost_usd ? (row.cost_usd / total.cost_usd) * 100 : 0}%` }} />
                        </div>
                        <span className="num">{formatCost(row.cost_usd)}</span>
                      </div>
                    ))}
                  </section>
                )
              ))}
            </div>
            <p className="faint small">
              Counts every run of this app's agents: chats, tasks and their reviews. Tokens are tracked from this version
              on; earlier runs show their cost only.
            </p>
          </div>
        )}
      </div>
    </div>
  )
}
