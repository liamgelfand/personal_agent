import { ExternalLink, GitBranch, GitMerge, X } from 'lucide-react'
import { useEffect, useState } from 'react'
import { api } from '../api'
import { openExternal, openUrl, reserveTab } from '../links'
import { tabId, useApp } from '../store'
import { ACTIVE_STATUSES, SETTLED_STATUSES, useTaskNotices } from '../tasks'
import type { ScheduleInfo, Task, TaskStatus } from '../types'
import { formatCost, formatDuration, formatShare, formatTokens, tokenBreakdown, totalTokens, useUsage, withLive } from '../usage'
import { TaskActivity } from './TaskActivity'

export function StatusDot({ status }: { status: TaskStatus }) {
  const tone = ACTIVE_STATUSES.has(status) ? 'live'
    : status === 'ready' || status === 'merged' ? 'ok'
    : status === 'failed' ? 'danger' : ''
  return (
    <span className="status">
      <span className={`dot ${tone}`} />
      {status}
    </span>
  )
}

function TaskNotices() {
  const notices = useTaskNotices()
  const dismissTask = useApp((s) => s.dismissTask)

  // Show the task's worktree with its changes listed, where each file opens as a diff.
  function viewDiff(t: Task) {
    useApp.setState({ workspace: { repo: t.repo, task: t.id }, sideTab: 'changes', mobileView: 'changes' })
  }

  if (notices.length === 0) return null
  return (
    <div className="notices" aria-label="Task notifications">
      {notices.map((t) => (
        <div key={t.id} className={`notice ${t.status}`}>
          <div className="notice-head">
            <span className="status">
              <span className={`dot ${t.status === 'ready' ? 'ok' : 'danger'}`} />
              {t.status === 'ready' ? 'Ready for review' : isLimitError(t.error) ? 'Stopped at usage limit' : 'Failed'}
            </span>
            <span className="faint small ellipsis">{t.repo}</span>
            <button className="icon-btn notice-close" onClick={() => dismissTask(t.id)} aria-label="Dismiss" title="Dismiss">
              <X size={13} />
            </button>
          </div>
          <div className="task-title">{t.title}</div>
          {t.status === 'failed' && t.error && <TaskError error={t.error} />}
          {t.status === 'ready' && t.finish_error && <div className="warn-text small">{t.finish_error}</div>}
          <div className="task-actions">
            {t.pr_url && (
              <a className="btn sm primary" href={t.pr_url} target="_blank" rel="noreferrer" onClick={(e) => openExternal(e, t.pr_url!)}>
                {t.pr_state === 'compare' ? 'Open compare page' : 'Review PR'} <ExternalLink size={12} />
              </a>
            )}
            <button className="btn sm" onClick={() => viewDiff(t)}>View diff</button>
          </div>
        </div>
      ))}
    </div>
  )
}

const REVIEW_LABEL: Record<NonNullable<Task['pr_review']>, string> = {
  APPROVED: 'Approved',
  CHANGES_REQUESTED: 'Changes requested',
  REVIEW_REQUIRED: 'Review required',
}

// The PR's CI and review state on GitHub, kept current by the server's PR sync.
function PullRequestState({ task }: { task: Task }) {
  const checks = task.pr_checks
  if (task.pr_state !== 'open' || (!checks && !task.pr_review && !task.pr_comments)) return null
  const tone = checks?.state === 'passing' ? 'ok' : checks?.state === 'failing' ? 'danger' : 'live'
  return (
    <div className="task-meta small">
      {checks && (
        <span className="status" title={checks.failed.length ? `Failed: ${checks.failed.join(', ')}` : undefined}>
          <span className={`dot ${tone}`} />
          CI {checks.state}
        </span>
      )}
      {task.pr_review && <span>· {REVIEW_LABEL[task.pr_review]}</span>}
      {task.pr_comments > 0 && <span>· {task.pr_comments} comment{task.pr_comments > 1 ? 's' : ''}</span>}
    </div>
  )
}

// What a task has used: tokens, API-equivalent cost and its estimated share of the 5-hour limit,
// with the details (token kinds, turns, agent time, reviews, models) on hover. While one of its runs
// goes, that run's estimate counts in live.
function TaskUsageLine({ taskId }: { taskId: string }) {
  const usage = useUsage((s) => s.tasks[taskId])
  const live = useUsage((s) => s.live[taskId])
  if (!live && (!usage || !usage.runs)) return null
  const { tokens, cost, share } = withLive(usage, live)
  const details = [
    live ? `Running now (${live.model}): ${live.calls} model calls so far, ${formatTokens(totalTokens(live.tokens))} tokens. ` +
      'Its numbers are estimates until it ends.\n' + tokenBreakdown(live.tokens) : '',
    usage && usage.runs ? 'Finished runs:' : '',
    usage && usage.runs
      ? totalTokens(usage) ? tokenBreakdown(usage) : 'Token counts start with this version; earlier runs have their cost only.'
      : '',
    usage && usage.runs ? `Turns: ${usage.turns} · agent time: ${formatDuration(usage.seconds)}` : '',
    usage && usage.runs
      ? `Runs: ${usage.runs - usage.reviews} implementer, ${usage.reviews} review${usage.reviews === 1 ? '' : 's'}` +
        (usage.errors ? ` · ${usage.errors} ended in an error` : '')
      : '',
    usage?.models ? `Models: ${usage.models.split(',').join(', ')}` : '',
    share != null ? 'Limit share is an estimate, from how much of the limit a dollar of usage has used up lately.' : '',
  ].filter(Boolean).join('\n')
  return (
    <div className="task-usage small" title={details}>
      {live && <span className="live-tag"><span className="live-dot" />live</span>}
      {tokens > 0 && <span><span className="num">{formatTokens(tokens)}</span> tokens</span>}
      <span className="num">{formatCost(cost)}</span>
      {share != null && (
        <span className="share">
          <span className="share-meter"><span style={{ width: `${Math.min(100, share * 100)}%` }} /></span>
          ≈<span className="num">{formatShare(share)}</span> of a 5-hour limit
        </span>
      )}
      {usage && usage.runs > 0 && <span>{usage.turns} turns</span>}
    </div>
  )
}

// Best-of-N: which attempt this is, and whether the judge kept it.
function AttemptBadge({ task }: { task: Task }) {
  if (!task.group_id || !task.attempt) return null
  const verdict = task.chosen === 1 ? ' · chosen' : task.chosen === 0 ? ' · not chosen' : ''
  return <span className={`tag ${task.chosen === 1 ? 'ok' : ''}`}>Attempt {task.attempt}{verdict}</span>
}

// config.yaml's scheduled tasks, for every repo: when each runs next, and a way to run one now.
function Schedules() {
  const showError = useApp((s) => s.showError)
  const showInfo = useApp((s) => s.showInfo)
  const [schedules, setSchedules] = useState<ScheduleInfo[]>([])

  useEffect(() => {
    api.schedules().then(setSchedules, showError)
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  if (!schedules.length) return null

  async function runNow(name: string) {
    try {
      await api.runSchedule(name)
      showInfo(`Started ${name}`)
      setSchedules(await api.schedules())
    } catch (e) {
      showError(e)
    }
  }

  return (
    <section>
      <h3 className="section-title">Scheduled</h3>
      {schedules.map((s) => (
        <div key={s.name} className="change-row" title={`cron: ${s.cron}`}>
          <span className="change-path">
            <span>{s.name}</span>
            <span className="dir">
              {s.repo} · {s.next_run ? `next ${new Date(s.next_run * 1000).toLocaleString()}` : 'not within a month'}
            </span>
          </span>
          <span className="row-actions" onClick={(e) => e.stopPropagation()}>
            <button className="text-btn" onClick={() => runNow(s.name)}>Run now</button>
          </span>
        </div>
      ))}
    </section>
  )
}

// Every repo's tasks in one list: the repo picked in the top bar only decides which files and code are shown.
export function TasksPanel() {
  const tasks = useApp((s) => s.tasks).filter((t) => t.status !== 'discarded')
  const workspace = useApp((s) => s.workspace)
  const setWorkspace = useApp((s) => s.setWorkspace)
  const openTab = useApp((s) => s.openTab)
  const showError = useApp((s) => s.showError)
  const showInfo = useApp((s) => s.showInfo)

  // Tasks whose Open PR request is in flight; the push and gh call take seconds, so block repeat clicks.
  const [opening, setOpening] = useState<Record<string, boolean>>({})

  async function openPr(t: Task) {
    const tab = reserveTab()
    setOpening((o) => ({ ...o, [t.id]: true }))
    try {
      openUrl((await api.openPr(t.id)).url, tab)
    } catch (e) {
      tab?.close()
      showError(e)
    } finally {
      setOpening((o) => ({ ...o, [t.id]: false }))
    }
  }

  async function merge(t: Task) {
    const message = prompt(
      `Merge "${t.title}" into ${t.repo}'s checked-out branch.\n\n` +
        'Commit message for any uncommitted task changes:',
      t.title,
    )
    if (message === null) return
    try {
      const { sha } = await api.mergeTask(t.id, message)
      if (workspace?.task === t.id) setWorkspace({ repo: t.repo, task: null })
      showInfo(`Merged into ${t.repo} as ${sha}`)
    } catch (e) {
      showError(e)
    }
  }

  // Hand the PR's review comments or failing checks back to the task as a follow-up.
  async function handBack(t: Task, what: 'review' | 'checks') {
    try {
      await (what === 'review' ? api.addressReview(t.id) : api.fixChecks(t.id))
      showInfo(what === 'review' ? 'The task is addressing the review' : 'The task is fixing the checks')
    } catch (e) {
      showError(e)
    }
  }

  // Asked inside the card rather than with confirm(), which the desktop window may not show reliably.
  const [confirming, setConfirming] = useState<string | null>(null)

  // A task whose work has landed (merged here or through its PR) goes in one click; anything still
  // running or not merged asks first.
  function requestDiscard(t: Task) {
    const done = t.status === 'merged' || t.pr_state === 'merged'
    if (done) discard(t)
    else setConfirming(confirming === t.id ? null : t.id)
  }

  async function discard(t: Task) {
    setConfirming(null)
    if (workspace?.task === t.id) setWorkspace({ repo: t.repo, task: null })
    setOpening((o) => ({ ...o, [t.id]: true }))
    try {
      const { saved } = await api.discardTask(t.id)
      if (saved) showInfo(`Discarded. Its unmerged changes are saved in ${saved}`)
    } catch (e) {
      showError(e)
    } finally {
      setOpening((o) => ({ ...o, [t.id]: false }))
    }
  }

  return (
    <div className="panel-body">
      <TaskNotices />
      <Schedules />
      {tasks.some((t) => t.pr_state === 'open') && (
        <div className="pad">
          <button
            className="btn sm"
            onClick={() => api.syncPullRequests().then(() => showInfo('Checked the pull requests'), showError)}
            title="Check the tasks' pull requests on GitHub now (otherwise every few minutes)"
          >
            Check PRs now
          </button>
        </div>
      )}
      {tasks.length === 0 && (
        <p className="pad faint small">
          No tasks. Describe a change in a chat linked to a repo and the agent starts a task in its own git worktree.
        </p>
      )}
      {tasks.map((t) => {
        const active = ACTIVE_STATUSES.has(t.status)
        const merged = t.status === 'merged'
        return (
          <div key={t.id} className={`task-row ${workspace?.task === t.id ? 'current' : ''}`}>
            <div className="task-head">
              <div className="task-title">{t.title}</div>
              <button
                className="icon-btn task-delete"
                onClick={() => requestDiscard(t)}
                disabled={opening[t.id]}
                aria-label="Delete task"
                title="Delete the task, its worktree and branch (unmerged work is saved as a patch)"
              >
                <X size={13} />
              </button>
            </div>
            {confirming === t.id && (
              <div className="task-confirm small">
                <span>
                  {active ? 'This task is still running. Stop and delete it?' : "This task isn't merged yet. Delete it?"}
                  {' '}Unmerged work is saved as a patch first.
                </span>
                <button className="btn sm danger" onClick={() => discard(t)}>Discard</button>
                <button className="btn sm" onClick={() => setConfirming(null)}>Cancel</button>
              </div>
            )}
            <div className="task-meta">
              <StatusDot status={t.status} />
              <span className="faint">{t.repo}</span>
              <GitBranch size={12} />
              <span className="ellipsis mono" title={t.branch}>{t.branch}</span>
              {t.base_branch && (
                <span className="faint" title="The branch this task started from and its PR targets">from {t.base_branch}</span>
              )}
              {!!t.hold_merge && !merged && (
                <span className="faint" title="Its PR is never merged automatically">merge on hold</span>
              )}
            </div>
            <AttemptBadge task={t} />
            {t.error && <TaskError error={t.error} />}
            {active && <TaskActivity task={t} />}
            {t.timing && <div className="faint small" title="Time per phase">{t.timing}</div>}
            <TaskUsageLine taskId={t.id} />
            {t.finish_error && !merged && <div className="warn-text small">{t.finish_error}</div>}
            <PullRequestState task={t} />
            <div className="task-actions">
              <button className="btn sm" onClick={() => openTab({ id: tabId.task(t.id), kind: 'task', taskId: t.id })}>
                Log
              </button>
              {merged ? null : (
                <button className="btn sm" onClick={() => setWorkspace({ repo: t.repo, task: t.id })} disabled={workspace?.task === t.id}>
                  Open workspace
                </button>
              )}
              {active && <button className="btn sm" onClick={() => api.stopTask(t.id).catch(showError)}>Stop</button>}
              {!active && !merged && (
                <button className="btn sm" onClick={() => merge(t)} disabled={opening[t.id]} title="Commit the task's changes if needed and merge its branch into your checkout">
                  <GitMerge size={12} /> Merge
                </button>
              )}
              {t.status === 'ready' && (!t.pr_url || t.pr_state === 'compare') && (
                <button
                  className="btn sm"
                  onClick={() => openPr(t)}
                  disabled={opening[t.id]}
                  title="Commit any changes, push the branch and open a pull request"
                >
                  {opening[t.id] ? 'Opening PR…' : 'Open PR'}
                </button>
              )}
              {t.pr_url && (
                <a
                  className="btn sm"
                  href={t.pr_url}
                  target="_blank"
                  rel="noreferrer"
                  onClick={(e) => openExternal(e, t.pr_url!)}
                >
                  {t.pr_state === 'compare' ? 'Compare page' : 'Pull request'} <ExternalLink size={12} />
                </a>
              )}
              {SETTLED_STATUSES.has(t.status) && t.pr_state === 'open' && t.pr_checks?.state === 'failing' && (
                <button className="btn sm" onClick={() => handBack(t, 'checks')} title="Have the task find out why CI failed and fix it">
                  Fix CI
                </button>
              )}
              {SETTLED_STATUSES.has(t.status) && t.pr_state === 'open' && t.pr_comments > 0 && (
                <button className="btn sm" onClick={() => handBack(t, 'review')} title="Have the task work through the PR's review comments">
                  Address review
                </button>
              )}
              {!active && !merged && (
                <button className="btn sm danger" onClick={() => requestDiscard(t)} disabled={opening[t.id]}>Discard</button>
              )}
            </div>
          </div>
        )
      })}
    </div>
  )
}

// The runner's wording for a run the plan's usage limit refused (runner.limit_notice).
function isLimitError(error: string | null): boolean {
  return !!error?.startsWith('Usage limit reached')
}

function TaskError({ error }: { error: string }) {
  return <div className={`${isLimitError(error) ? 'warn-text' : 'error-text'} small`}>{error}</div>
}
