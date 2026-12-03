import Editor, { DiffEditor } from '@monaco-editor/react'
import { ArrowUp, ChevronDown, ChevronRight, CircleAlert, Columns2, GitBranch, LoaderCircle, Rows2, X } from 'lucide-react'
import type { editor } from 'monaco-editor'
import * as monaco from 'monaco-editor'
import { useEffect, useRef, useState } from 'react'
import { api, ApiError } from '../api'
import type { FileContent } from '../api'
import { EDITOR_FONT, monacoTheme } from '../monaco'
import type { DiffComment } from '../diffComments'
import { useApp } from '../store'
import { ACTIVE_STATUSES, SETTLED_STATUSES } from '../tasks'
import { wsKey } from '../types'
import type { Finding, Tab } from '../types'
import { FindingRow } from './ChangesPanel'
import { EventView } from './EventList'
import { StatusDot } from './TasksPanel'

const EDITOR_OPTIONS: editor.IStandaloneEditorConstructionOptions = {
  ...EDITOR_FONT,
  minimap: { enabled: true, renderCharacters: false, scale: 1 },
  scrollBeyondLastLine: false,
  automaticLayout: true,
  glyphMargin: true,
  renderLineHighlight: 'line',
  padding: { top: 8 },
  scrollbar: { verticalScrollbarSize: 10, horizontalScrollbarSize: 10, useShadows: false },
  overviewRulerBorder: false,
  guides: { indentation: true },
}

function TabLabel({ tab, title }: { tab: Tab; title: (id: string) => string }) {
  if (tab.kind === 'task') {
    return (
      <>
        <span className="kind">Task</span>
        <span>{title(tab.taskId)}</span>
      </>
    )
  }
  return (
    <>
      <span>{tab.path.split('/').pop()}</span>
      {tab.kind === 'diff' && <span className="kind">{tab.staged ? 'Staged diff' : 'Diff'}</span>}
      {tab.ws.task && <span className="kind">Task</span>}
    </>
  )
}

export function EditorArea() {
  const tabs = useApp((s) => s.tabs)
  const activeTab = useApp((s) => s.activeTab)
  const dirty = useApp((s) => s.dirtyTabs)
  const tasks = useApp((s) => s.tasks)
  const closeTab = useApp((s) => s.closeTab)
  const title = (id: string) => tasks.find((t) => t.id === id)?.title ?? id

  const close = (tab: Tab) => {
    if (dirty[tab.id] && !confirm('Close without saving?')) return
    closeTab(tab.id)
  }

  return (
    <div className="editor-area">
      <div className="tabs no-scrollbar" role="tablist">
        {tabs.map((tab) => (
          <div
            key={tab.id}
            role="tab"
            aria-selected={tab.id === activeTab}
            className={`tab ${tab.id === activeTab ? 'active' : ''}`}
            onClick={() => useApp.setState({ activeTab: tab.id })}
            onMouseDown={(e) => e.button === 1 && (e.preventDefault(), close(tab))}
            title={tab.kind === 'task' ? title(tab.taskId) : tab.path}
          >
            <TabLabel tab={tab} title={title} />
            <button className="tab-close" aria-label="Close tab" onClick={(e) => (e.stopPropagation(), close(tab))}>
              {dirty[tab.id] ? <span className="dirty-dot" /> : <X size={13} />}
            </button>
          </div>
        ))}
      </div>
      <div className="tab-content">
        {tabs.length === 0 && (
          <div className="empty-editor">
            <div>
              <h2>No file open</h2>
              <p>Open a file from Files, or a diff from Changes.</p>
            </div>
          </div>
        )}
        {tabs.map((tab) => (
          <div key={tab.id} className="tab-pane" hidden={tab.id !== activeTab}>
            {tab.kind === 'file' && <FileEditor tab={tab} />}
            {tab.kind === 'diff' && <DiffView tab={tab} />}
            {tab.kind === 'task' && <TaskLog taskId={tab.taskId} />}
          </div>
        ))}
      </div>
    </div>
  )
}

function Loading() {
  return (
    <div className="pad working">
      <LoaderCircle size={13} className="spin" /> Loading
    </div>
  )
}

function FileEditor({ tab }: { tab: Extract<Tab, { kind: 'file' }> }) {
  const key = wsKey(tab.ws)
  const version = useApp((s) => s.fsVersion[key] ?? 0)
  const isDirty = useApp((s) => !!s.dirtyTabs[tab.id])
  const setDirty = useApp((s) => s.setDirty)
  const showError = useApp((s) => s.showError)
  const [file, setFile] = useState<FileContent | null>(null)
  const [error, setError] = useState<string | null>(null)
  // The file on disk differs from the version these unsaved edits started from (usually an agent edited it).
  const [changedOnDisk, setChangedOnDisk] = useState(false)
  const saved = useRef('')
  const current = useRef('')
  const diskVersion = useRef<string | null>(null)
  const editorRef = useRef<editor.IStandaloneCodeEditor | null>(null)

  const reveal = (ed: editor.IStandaloneCodeEditor | null, line?: number) => {
    if (!ed || !line) return
    ed.revealLineInCenter(line)
    ed.setPosition({ lineNumber: line, column: 1 })
    ed.focus()
  }

  // Search results reopen the same tab with a new line; jump to it.
  useEffect(() => reveal(editorRef.current, tab.line), [tab.line])

  function load() {
    api.file(tab.ws, tab.path).then(
      (f) => {
        saved.current = current.current = f.content
        diskVersion.current = f.version
        setFile(f)
        setError(null)
        setChangedOnDisk(false)
        setDirty(tab.id, false)
      },
      (e) => setError(e.message),
    )
  }

  // Something in the workspace changed. Reload this file, but never over unsaved edits: then only
  // check whether it was this file that changed, and say so.
  useEffect(() => {
    if (!isDirty) return load()
    api.file(tab.ws, tab.path).then((f) => setChangedOnDisk(f.version !== diskVersion.current), () => {})
  }, [key, tab.path, version]) // eslint-disable-line react-hooks/exhaustive-deps

  async function save(overwrite = false) {
    try {
      const text = current.current
      const result = await api.saveFile(tab.ws, tab.path, text, overwrite ? null : diskVersion.current)
      diskVersion.current = result.version
      saved.current = text
      setChangedOnDisk(false)
      setDirty(tab.id, current.current !== text) // typing during the save leaves it dirty
    } catch (e) {
      const conflict = e instanceof ApiError && e.status === 409
      if (!conflict) return showError(e)
      setChangedOnDisk(true)
      const message = `${tab.path} changed on disk since you opened it, probably by an agent.\n\n`
        + 'OK overwrites it with your version. Cancel keeps your edits unsaved, so you can compare first.'
      if (confirm(message)) await save(true)
    }
  }
  const saveRef = useRef(save)
  saveRef.current = save

  if (error) return <p className="pad error-text">{error}</p>
  if (!file) return <Loading />
  if (file.binary) return <p className="pad faint">Binary file, {file.size.toLocaleString()} bytes.</p>
  if (file.too_large) return <p className="pad faint">File is too large to open ({file.size.toLocaleString()} bytes).</p>

  return (
    <div className="editor-wrap">
      {changedOnDisk && isDirty && (
        <div className="editor-notice" role="status">
          <CircleAlert size={13} />
          <span className="ellipsis">This file changed on disk while you were editing it.</span>
          <div className="spacer" />
          <button className="btn sm" onClick={() => confirm('Discard your unsaved edits and load the file from disk?') && load()}>
            Load from disk
          </button>
          <button className="btn sm" onClick={() => void save(true)}>Overwrite with mine</button>
        </div>
      )}
      <Editor
        path={`${key}/${tab.path}`}
        value={file.content}
        theme={monacoTheme()}
        options={EDITOR_OPTIONS}
        loading={<Loading />}
        onChange={(value) => {
          current.current = value ?? ''
          setDirty(tab.id, current.current !== saved.current)
        }}
        onMount={(ed) => {
          editorRef.current = ed
          ed.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyS, () => void saveRef.current())
          reveal(ed, tab.line)
        }}
      />
    </div>
  )
}

function findingDecorations(findings: Finding[]): editor.IModelDeltaDecoration[] {
  return findings.map((f) => ({
    range: new monaco.Range(f.line, 1, f.line, 1),
    options: {
      isWholeLine: true,
      className: `finding-line sev-${f.severity}`,
      glyphMarginClassName: `finding-glyph sev-${f.severity}`,
      hoverMessage: { value: `**${f.title}**\n\n${f.detail}` },
      glyphMarginHoverMessage: { value: `**${f.title}**\n\n${f.detail}` },
    },
  }))
}

function commentDecorations(comments: DiffComment[]): editor.IModelDeltaDecoration[] {
  return comments.map((c) => ({
    range: new monaco.Range(c.line, 1, c.line, 1),
    options: {
      isWholeLine: true,
      glyphMarginClassName: 'comment-glyph',
      glyphMarginHoverMessage: { value: `**Your comment:** ${c.text}` },
    },
  }))
}

function DiffView({ tab }: { tab: Extract<Tab, { kind: 'diff' }> }) {
  const key = wsKey(tab.ws)
  const version = useApp((s) => s.fsVersion[key] ?? 0)
  const review = useApp((s) => s.reviews[key]?.review)
  const isDirty = useApp((s) => !!s.dirtyTabs[tab.id])
  const setDirty = useApp((s) => s.setDirty)
  const showError = useApp((s) => s.showError)
  const addDiffComment = useApp((s) => s.addDiffComment)
  const comments = useApp((s) => s.diffComments[key])
  const [sides, setSides] = useState<{ original: string; modified: string; version: string | null } | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [inline, setInline] = useState(false)
  const diffEditor = useRef<editor.IStandaloneDiffEditor | null>(null)
  const decorations = useRef<editor.IEditorDecorationsCollection | null>(null)
  const saved = useRef('')
  const findings = review?.findings.filter((f) => f.file === tab.path) ?? []
  const lineComments = comments?.filter((c) => c.path === tab.path) ?? []
  // An unstaged diff's right side is the file itself: editable, with an arrow per hunk to revert it.
  const editable = !tab.staged && sides?.version != null

  function load() {
    api.diff(tab.ws, tab.path, tab.staged).then(
      (next) => {
        saved.current = next.modified
        setSides(next)
        setDirty(tab.id, false)
      },
      (e) => setError(e.message),
    )
  }

  // Never reload over unsaved edits (reverted hunks); the save then reports a conflict if needed.
  useEffect(() => {
    if (!isDirty) load()
  }, [key, tab.path, tab.staged, version]) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    const modified = diffEditor.current?.getModifiedEditor()
    if (!modified) return
    decorations.current?.clear()
    decorations.current = modified.createDecorationsCollection(
      [...findingDecorations(findings), ...commentDecorations(lineComments)],
    )
  }, [sides, review, comments]) // eslint-disable-line react-hooks/exhaustive-deps

  async function save(overwrite = false) {
    const modified = diffEditor.current?.getModifiedEditor().getValue()
    if (modified == null || !sides?.version) return
    try {
      await api.saveFile(tab.ws, tab.path, modified, overwrite ? null : sides.version)
      load()
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 409)) return showError(e)
      if (confirm(`${tab.path} changed on disk since this diff was opened.\n\nOK overwrites it with this version.`)) {
        await save(true)
      }
    }
  }
  const saveRef = useRef(save)
  saveRef.current = save

  function comment(ed: editor.ICodeEditor) {
    const line = ed.getPosition()?.lineNumber
    if (!line) return
    const text = prompt(`Comment for the agent on ${tab.path}:${line}`)
    if (!text?.trim()) return
    addDiffComment(tab.ws, { path: tab.path, line, code: ed.getModel()?.getLineContent(line) ?? '', text })
  }
  const commentRef = useRef(comment)
  commentRef.current = comment

  if (error) return <p className="pad error-text">{error}</p>
  if (!sides) return <Loading />

  return (
    <div className="diff-wrap">
      <div className="pane-header">
        <span className="mono ellipsis">{tab.path}</span>
        <span className="faint">{tab.staged ? 'HEAD to staged' : 'Last commit to working tree'}</span>
        {isDirty && (
          <button className="btn sm primary" onClick={() => void save()} title="Save the file (Ctrl+S)">Save</button>
        )}
        <div className="spacer" />
        <div className="segmented" role="group" aria-label="Diff layout">
          <button className={!inline ? 'on' : ''} onClick={() => setInline(false)} title="Side by side" aria-label="Side by side">
            <Columns2 size={13} />
          </button>
          <button className={inline ? 'on' : ''} onClick={() => setInline(true)} title="Inline" aria-label="Inline">
            <Rows2 size={13} />
          </button>
        </div>
      </div>
      {findings.length > 0 && (
        <div className="diff-findings">
          {findings.map((f, i) => (
            <FindingRow
              key={i}
              finding={f}
              showDetail
              onClick={() => diffEditor.current?.getModifiedEditor().revealLineInCenter(f.line)}
            />
          ))}
        </div>
      )}
      <div className="diff-editor">
        <DiffEditor
          original={sides.original}
          modified={sides.modified}
          originalModelPath={`diff-orig/${key}/${tab.staged}/${tab.path}`}
          modifiedModelPath={`diff-mod/${key}/${tab.staged}/${tab.path}`}
          theme={monacoTheme()}
          loading={<Loading />}
          options={{
            ...EDITOR_OPTIONS,
            readOnly: !editable,
            renderMarginRevertIcon: editable,
            renderSideBySide: !inline,
            useInlineViewWhenSpaceIsLimited: false,
            originalEditable: false,
            renderOverviewRuler: false,
          }}
          onMount={(ed) => {
            diffEditor.current = ed
            const modified = ed.getModifiedEditor()
            decorations.current = modified.createDecorationsCollection(
              [...findingDecorations(findings), ...commentDecorations(lineComments)],
            )
            modified.onDidChangeModelContent(() => setDirty(tab.id, modified.getValue() !== saved.current))
            modified.addCommand(monaco.KeyMod.CtrlCmd | monaco.KeyCode.KeyS, () => void saveRef.current())
            modified.addAction({
              id: 'comment-for-agent',
              label: 'Comment for the agent',
              contextMenuGroupId: 'navigation',
              keybindings: [monaco.KeyMod.CtrlCmd | monaco.KeyMod.Alt | monaco.KeyCode.KeyM],
              run: (target) => commentRef.current(target),
            })
            if (tab.line) setTimeout(() => modified.revealLineInCenter(tab.line!), 300)
          }}
        />
      </div>
    </div>
  )
}

function TaskLog({ taskId }: { taskId: string }) {
  const task = useApp((s) => s.tasks.find((t) => t.id === taskId))
  const events = useApp((s) => s.taskEvents[taskId])
  const setWorkspace = useApp((s) => s.setWorkspace)
  const [showSpec, setShowSpec] = useState(false)

  useEffect(() => {
    api.task(taskId).then((t) => useApp.setState((s) => ({ taskEvents: { ...s.taskEvents, [taskId]: t.events } })))
  }, [taskId])

  if (!task) return <p className="pad faint">Task not found.</p>
  const Chevron = showSpec ? ChevronDown : ChevronRight
  return (
    <div className="task-log">
      <div className="task-log-head">
        <h2>{task.title}</h2>
        <div className="task-meta">
          <StatusDot status={task.status} />
          <GitBranch size={12} />
          <span className="mono">{task.branch}</span>
          {task.review_rounds > 0 && <span>· {task.review_rounds} review round{task.review_rounds > 1 ? 's' : ''}</span>}
        </div>
        <div>
          <button className="spec-toggle" onClick={() => setShowSpec((v) => !v)} aria-expanded={showSpec}>
            <Chevron size={12} style={{ verticalAlign: -2 }} /> Specification
          </button>
          {showSpec && <pre className="spec">{task.spec}</pre>}
        </div>
        {task.status !== 'discarded' && (
          <button className="btn sm" onClick={() => setWorkspace({ repo: task.repo, task: task.id })}>
            Open workspace to review the diff
          </button>
        )}
      </div>
      <div className="transcript">
        {(events ?? []).map((e, i) => (
          <EventView key={i} event={e} />
        ))}
        {ACTIVE_STATUSES.has(task.status) && (
          <div className="working">
            <LoaderCircle size={13} className="spin" /> {task.status}
          </div>
        )}
      </div>
      {SETTLED_STATUSES.has(task.status) && <TaskFollowUp taskId={task.id} />}
    </div>
  )
}

// Ask a finished task for more: it continues in the same worktree, is reviewed again, and updates its PR.
function TaskFollowUp({ taskId }: { taskId: string }) {
  const [text, setText] = useState('')
  const [sending, setSending] = useState(false)
  const showError = useApp((s) => s.showError)

  async function submit() {
    const message = text.trim()
    if (!message || sending) return
    setSending(true)
    try {
      await api.followUpTask(taskId, message)
      setText('')
    } catch (e) {
      showError(e)
    } finally {
      setSending(false)
    }
  }

  return (
    <form className="composer-wrap" onSubmit={(e) => (e.preventDefault(), void submit())}>
      <div className="composer">
        <textarea
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault()
              void submit()
            }
          }}
          placeholder="Ask for more changes"
          aria-label="Follow-up for this task"
          rows={2}
        />
        <div className="composer-foot">
          <span className="faint small">Continues in this worktree, then reviews again and updates the PR</span>
          <div className="spacer" />
          <button type="submit" className="send-btn" disabled={!text.trim() || sending} title="Send" aria-label="Send">
            <ArrowUp size={15} />
          </button>
        </div>
      </div>
    </form>
  )
}
