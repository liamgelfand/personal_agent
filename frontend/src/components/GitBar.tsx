import { ArrowDown, ArrowUp, ChevronDown, ChevronRight, GitBranch, LoaderCircle, RefreshCw } from 'lucide-react'
import { useEffect, useState } from 'react'
import { api } from '../api'
import { useApp } from '../store'
import { wsKey } from '../types'
import type { BranchState, Commit, WorkspaceRef } from '../types'

const NEW_BRANCH = '\u0000new' // the "New branch..." entry in the branch picker

function ago(seconds: number) {
  const s = Date.now() / 1000 - seconds
  if (s < 3600) return `${Math.max(1, Math.floor(s / 60))}m`
  if (s < 86400) return `${Math.floor(s / 3600)}h`
  return `${Math.floor(s / 86400)}d`
}

// The checkout's branch, how it stands against its upstream, and fetch / pull / push. A task's worktree
// stays on its own branch, so there it only shows the branch.
export function GitBar({ ws }: { ws: WorkspaceRef }) {
  const version = useApp((s) => s.fsVersion[wsKey(ws)] ?? 0)
  const showError = useApp((s) => s.showError)
  const showInfo = useApp((s) => s.showInfo)
  const [state, setState] = useState<BranchState | null>(null)
  const [running, setRunning] = useState<string | null>(null)

  const refresh = () => api.branches(ws).then(setState, showError)
  useEffect(() => {
    refresh()
  }, [wsKey(ws), version]) // eslint-disable-line react-hooks/exhaustive-deps

  const current = state?.branches.find((b) => b.name === state.current)

  async function remote(op: 'fetch' | 'pull' | 'push') {
    setRunning(op)
    try {
      await api.gitRemote(ws, op)
      showInfo(op === 'fetch' ? 'Fetched' : op === 'pull' ? 'Pulled' : 'Pushed')
    } catch (e) {
      showError(e)
    } finally {
      setRunning(null)
      refresh()
    }
  }

  async function switchTo(value: string) {
    const create = value === NEW_BRANCH
    const branch = create ? prompt('New branch name (from the current commit):')?.trim() : value
    if (!branch || branch === state?.current) return
    try {
      await api.switchBranch(ws, branch, create)
    } catch (e) {
      showError(e)
    }
    refresh()
  }

  if (ws.task || !state) {
    return (
      <div className="branch">
        <GitBranch size={13} />
        <span className="ellipsis mono">{state?.current ?? ''}</span>
      </div>
    )
  }
  return (
    <div className="git-bar">
      <GitBranch size={13} />
      <select
        className="branch-select mono"
        aria-label="Branch"
        value={state.current ?? ''}
        onChange={(e) => switchTo(e.target.value)}
        title="Switch branch (git refuses if it would lose uncommitted changes)"
      >
        {!state.current && <option value="">(detached HEAD)</option>}
        {state.branches.map((b) => (
          <option key={b.name} value={b.name}>{b.name}</option>
        ))}
        <option value={NEW_BRANCH}>New branch…</option>
      </select>
      {current?.upstream && (current.ahead > 0 || current.behind > 0) && (
        <span className="faint small" title={`Compared with ${current.upstream} as of the last fetch`}>
          {current.ahead > 0 && <><ArrowUp size={11} />{current.ahead}</>}
          {current.behind > 0 && <><ArrowDown size={11} />{current.behind}</>}
        </span>
      )}
      <div className="spacer" />
      {(['fetch', 'pull', 'push'] as const).map((op) => (
        <button
          key={op}
          className="icon-btn"
          onClick={() => remote(op)}
          disabled={!!running}
          title={op === 'fetch' ? 'Fetch from origin' : op === 'pull' ? 'Pull (fast-forward only)' : 'Push this branch to origin'}
          aria-label={op}
        >
          {running === op ? <LoaderCircle size={13} className="spin" />
            : op === 'fetch' ? <RefreshCw size={13} /> : op === 'pull' ? <ArrowDown size={13} /> : <ArrowUp size={13} />}
        </button>
      ))}
    </div>
  )
}

// The newest commits on the current branch; a commit expands to its message and changed files.
export function History({ ws }: { ws: WorkspaceRef }) {
  const version = useApp((s) => s.fsVersion[wsKey(ws)] ?? 0)
  const showError = useApp((s) => s.showError)
  const [open, setOpen] = useState(false)
  const [commits, setCommits] = useState<Commit[] | null>(null)
  const [shown, setShown] = useState<{ sha: string; text: string } | null>(null)

  useEffect(() => {
    if (open) api.log(ws).then(setCommits, showError)
  }, [open, wsKey(ws), version]) // eslint-disable-line react-hooks/exhaustive-deps

  async function toggle(c: Commit) {
    if (shown?.sha === c.sha) return setShown(null)
    try {
      setShown({ sha: c.sha, text: (await api.showCommit(ws, c.sha)).text })
    } catch (e) {
      showError(e)
    }
  }

  const Chevron = open ? ChevronDown : ChevronRight
  return (
    <section>
      <h3 className="section-title clickable" onClick={() => setOpen((v) => !v)} aria-expanded={open}>
        <Chevron size={12} /> History
      </h3>
      {open && !commits && <p className="pad faint small">Loading</p>}
      {open && commits?.length === 0 && <p className="pad faint small">No commits yet.</p>}
      {open && commits?.map((c) => (
        <div key={c.sha}>
          <div className="change-row" onClick={() => toggle(c)} title={`${c.short} by ${c.author}`}>
            <span className="change-path">
              <span>{c.subject}</span>
              <span className="dir">{c.short} · {c.author} · {ago(c.time)}</span>
            </span>
          </div>
          {shown?.sha === c.sha && <pre className="commit-detail">{shown.text}</pre>}
        </div>
      ))}
    </section>
  )
}
