import {
  ArrowUp, Archive, Check, ChevronDown, ChevronRight, FileText, History as HistoryIcon, LoaderCircle, Plus, Search, Square,
  SquarePen, X,
} from 'lucide-react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { useEffect, useMemo, useRef, useState } from 'react'
import { api } from '../api'
import { fuzzyFilter } from '../fuzzy'
import { send } from '../socket'
import { useApp } from '../store'
import type { AgentEvent, Conversation, FileUpload, ImageUpload, Mode, ModelChoices, QueuedMessage } from '../types'
import { ChatTabs } from './ChatTabs'
import { EventView } from './EventList'
import { markdownComponents } from '../markdown'
import { totalTokens } from '../usage'

function ago(ts: number) {
  const s = Date.now() / 1000 - ts
  if (s < 60) return 'Just now'
  if (s < 3600) return `${Math.floor(s / 60)}m ago`
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`
  return new Date(ts * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
}

export function ChatPanel() {
  const [showHistory, setShowHistory] = useState(false)
  const activeConv = useApp((s) => s.activeConv)
  const conv = useApp((s) => (s.activeConv ? s.convCache[s.activeConv] : undefined))
  const newConversation = useApp((s) => s.newConversation)
  const showError = useApp((s) => s.showError)
  const [editingTitle, setEditingTitle] = useState(false)

  async function startNew() {
    try {
      await newConversation()
      setShowHistory(false)
    } catch (e) {
      showError(e)
    }
  }

  async function rename(title: string) {
    setEditingTitle(false)
    if (conv && title.trim() && title !== conv.title) await api.updateConversation(conv.id, { title }).catch(showError)
  }

  return (
    <div className="chat-panel">
      <div className="chat-header">
        {showHistory ? (
          <span className="chat-title">History</span>
        ) : editingTitle && conv ? (
          <input
            className="title-input"
            defaultValue={conv.title}
            autoFocus
            onBlur={(e) => rename(e.target.value)}
            onKeyDown={(e) => e.key === 'Enter' && rename(e.currentTarget.value)}
          />
        ) : (
          <span className="chat-title" title="Double-click to rename" onDoubleClick={() => setEditingTitle(true)}>
            {conv?.title ?? 'Chat'}
          </span>
        )}
        <button
          className={`icon-btn ${showHistory ? 'on' : ''}`}
          onClick={() => setShowHistory((v) => !v)}
          title="Chat history"
          aria-label="Chat history"
        >
          <HistoryIcon size={15} />
        </button>
        <button className="icon-btn" onClick={startNew} title="New chat" aria-label="New chat">
          <SquarePen size={15} />
        </button>
      </div>
      <ChatTabs onSelect={() => setShowHistory(false)} onNew={startNew} />
      {showHistory ? (
        <History onPick={() => setShowHistory(false)} />
      ) : activeConv ? (
        <ConversationView key={activeConv} id={activeConv} />
      ) : (
        <div className="empty-chat">
          <span>No conversation selected</span>
          <button className="btn" onClick={startNew}>New chat</button>
        </div>
      )}
    </div>
  )
}

function History({ onPick }: { onPick: () => void }) {
  const conversations = useApp((s) => s.conversations)
  const activeConv = useApp((s) => s.activeConv)
  const busy = useApp((s) => s.busyConvs)
  const openConversation = useApp((s) => s.openConversation)
  const refresh = useApp((s) => s.refreshConversations)
  const showError = useApp((s) => s.showError)
  const [query, setQuery] = useState('')

  useEffect(() => {
    const t = setTimeout(() => refresh(query || undefined).catch(showError), 250)
    return () => clearTimeout(t)
  }, [query]) // eslint-disable-line react-hooks/exhaustive-deps

  const shown = conversations

  async function remove(c: Conversation) {
    if (!confirm(`Delete "${c.title}"?`)) return
    await api.deleteConversation(c.id).catch(showError)
  }

  return (
    <div className="history">
      <div className="history-filters">
        <div className="search">
          <Search size={14} />
          <input placeholder="Search chats" value={query} onChange={(e) => setQuery(e.target.value)} autoFocus />
        </div>
      </div>
      <div className="history-list">
        {shown.map((c) => (
          <div
            key={c.id}
            className={`history-item ${c.id === activeConv ? 'active' : ''}`}
            onClick={() => openConversation(c.id).then(onPick, showError)}
          >
            <div className="history-title">
              {busy[c.id] && <LoaderCircle size={13} className="spin faint" />}
              <span className="ellipsis">{c.title}</span>
            </div>
            <div className="history-meta">
              <span>{c.mode === 'chat' ? 'Chat' : 'Agent'}</span>
              <span>·</span>
              <span>{ago(c.updated_at)}</span>
              <button className="text-btn danger" onClick={(e) => (e.stopPropagation(), remove(c))}>Delete</button>
            </div>
          </div>
        ))}
        {shown.length === 0 && <p className="pad faint">No chats found.</p>}
      </div>
    </div>
  )
}

// Per message, as the server allows.
const MAX_IMAGES = 5
const MAX_FILES = 10
const MAX_PDF_BYTES = 20_000_000
const MAX_TEXT_BYTES = 2_000_000
const MAX_TOTAL_BYTES = 24_000_000
const IMAGE_TYPES = ['image/png', 'image/jpeg', 'image/gif', 'image/webp']
// One shared empty list: a selector must return the same value while nothing changed, or the
// component re-renders forever (a fresh [] on every read counts as a change).
const NO_QUEUE: QueuedMessage[] = []

function base64(bytes: Uint8Array): string {
  let binary = ''
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000))
  return btoa(binary)
}

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

// Files from the + button, a paste or a drop, sorted into images (sent as images, previewed with an
// object URL) and documents (PDFs, and anything that reads as UTF-8 text: code, markdown, CSV...).
// Anything else is refused here with a reason, so nothing unreadable reaches Claude.
async function readUploads(list: Iterable<File>) {
  const images: ImageUpload[] = []
  const files: FileUpload[] = []
  const refused: string[] = []
  for (const file of list) {
    const bytes = new Uint8Array(await file.arrayBuffer())
    const key = `${file.name}:${file.size}:${file.lastModified}:${Math.random()}`
    if (IMAGE_TYPES.includes(file.type)) {
      if (bytes.length > 5_000_000) refused.push(`${file.name} (images can be at most 5 MB)`)
      else images.push({ media_type: file.type, data: base64(bytes), url: URL.createObjectURL(file) })
    } else if (file.type === 'application/pdf' || /\.pdf$/i.test(file.name)) {
      if (bytes.length > MAX_PDF_BYTES) refused.push(`${file.name} (PDFs can be at most 20 MB)`)
      else files.push({ name: file.name, media_type: 'application/pdf', data: base64(bytes), size: file.size, key })
    } else {
      let text = true
      try {
        new TextDecoder('utf-8', { fatal: true }).decode(bytes)
        text = !bytes.includes(0)
      } catch {
        text = false
      }
      if (!text) refused.push(`${file.name} (only images, PDFs and text files can be attached)`)
      else if (bytes.length > MAX_TEXT_BYTES) refused.push(`${file.name} (text files can be at most 2 MB)`)
      else files.push({ name: file.name, media_type: 'text/plain', data: base64(bytes), size: file.size, key })
    }
  }
  return { images, files, refused }
}

// The model menu, like the Claude apps': the current models with a line about each, and the
// earlier ones behind "More models".
function ModelPicker({ models, value, onChange }: { models: ModelChoices; value: string | null; onChange: (id: string) => void }) {
  const [open, setOpen] = useState(false)
  const [showMore, setShowMore] = useState(false)
  const root = useRef<HTMLDivElement>(null)
  const label = (id: string) => models.choices.find((m) => m.id === id)?.label ?? id
  const current = value ?? models.default
  const more = models.choices.filter((m) => m.group === 'more')

  useEffect(() => {
    if (!open) return
    const close = (e: MouseEvent) => root.current && !root.current.contains(e.target as Node) && setOpen(false)
    const escape = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false)
    document.addEventListener('mousedown', close)
    document.addEventListener('keydown', escape)
    return () => {
      document.removeEventListener('mousedown', close)
      document.removeEventListener('keydown', escape)
    }
  }, [open])

  function pick(id: string) {
    setOpen(false)
    onChange(id)
  }

  const item = (id: string, name: string, description: string) => (
    <button
      key={id || 'default'}
      type="button"
      role="menuitemradio"
      aria-checked={(value ?? '') === id}
      className={`model-item ${(value ?? '') === id ? 'on' : ''}`}
      onClick={() => pick(id)}
    >
      <span className="model-item-text">
        <span className="model-name">{name}</span>
        <span className="model-desc">{description}</span>
      </span>
      {(value ?? '') === id && <Check size={14} />}
    </button>
  )

  return (
    <div className="model-picker" ref={root}>
      <button
        type="button"
        className="model-trigger"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label="Model"
        title="The model this chat runs on (from its next message)"
        onClick={() => {
          setOpen((o) => !o)
          setShowMore(more.some((m) => m.id === value))
        }}
      >
        <span className="ellipsis">{label(current)}</span>
        <ChevronDown size={13} />
      </button>
      {open && (
        <div className="model-menu" role="menu">
          {item('', `Default · ${label(models.default)}`, 'The model set in config.yaml')}
          {models.choices.filter((m) => m.group === 'latest').map((m) => item(m.id, m.label, m.description))}
          {value && models.choices.some((m) => m.group === 'alias' && m.id === value) &&
            item(value, label(value), 'Follows the newest model of the family')}
          {more.length > 0 && (
            <button type="button" className="model-more" onClick={() => setShowMore((s) => !s)} aria-expanded={showMore}>
              More models
              <ChevronRight size={13} className={showMore ? 'rot90' : ''} />
            </button>
          )}
          {showMore && more.map((m) => item(m.id, m.label, m.description))}
        </div>
      )}
    </div>
  )
}

// How full the chat's context window was after the last reply, and what the chat has cost so far.
function ContextMeter({ events }: { events: AgentEvent[] }) {
  const results = events.filter((e): e is Extract<AgentEvent, { type: 'result' }> => e.type === 'result')
  const cost = results.reduce((sum, r) => sum + (r.cost_usd ?? 0), 0)
  const tokens = results.reduce((sum, r) => sum + (r.tokens ? totalTokens(r.tokens) : 0), 0)
  const last = [...results].reverse().find((r) => r.context_tokens && r.context_window)
  // A compaction after that reply started a new session, so its size no longer applies.
  const compactedSince = last && events.lastIndexOf(last) < events.map((e) => e.type).lastIndexOf('compacted')
  if (!results.length) return null
  const share = last && !compactedSince ? last.context_tokens! / last.context_window! : null
  return (
    <span
      className="context-meter"
      title={`${share != null ? `Context: ${last!.context_tokens!.toLocaleString()} of ${last!.context_window!.toLocaleString()} tokens. ` : ''}`
        + `This chat: $${cost.toFixed(2)} API-equivalent (billed to your plan)`
        + `${tokens ? `, ${tokens.toLocaleString()} tokens` : ''}.`}
    >
      {share != null && (
        <span className="usage-bar">
          <span className={`usage-fill ${share > 0.8 ? 'hot' : ''}`} style={{ width: `${Math.min(100, share * 100)}%` }} />
        </span>
      )}
      {share != null && <span className="num">{Math.round(share * 100)}%</span>}
      <span className="num faint">${cost.toFixed(2)}</span>
    </span>
  )
}

// Unsent composer text per conversation, so it survives switching chats.
const drafts = new Map<string, string>()

function ConversationView({ id }: { id: string }) {
  const conv = useApp((s) => s.convCache[id])
  const events = useApp((s) => s.convEvents[id])
  const streaming = useApp((s) => s.streaming[id])
  const busy = useApp((s) => !!s.busyConvs[id])
  const queued = useApp((s) => s.queuedMessages[id] ?? NO_QUEUE)
  const models = useApp((s) => s.models)
  const repos = useApp((s) => s.repos)
  const showError = useApp((s) => s.showError)
  const [draft, setDraftState] = useState(() => drafts.get(id) ?? '')
  const setDraft = (text: string) => {
    if (text) drafts.set(id, text)
    else drafts.delete(id)
    setDraftState(text)
  }
  const [images, setImages] = useState<ImageUpload[]>([])
  const [files, setFiles] = useState<FileUpload[]>([])
  const [dragging, setDragging] = useState(false)
  const picker = useRef<HTMLInputElement>(null)
  const bottom = useRef<HTMLDivElement>(null)
  const input = useRef<HTMLTextAreaElement>(null)
  // @mentions are workspace paths ("project/path"), independent of what the explorer shows:
  // "@" first offers projects, then that project's files once "project/" is typed.
  const [mention, setMention] = useState<{ start: number; query: string } | null>(null)
  const [pick, setPick] = useState(0)
  const [projectFiles, setProjectFiles] = useState<Record<string, string[]>>({})
  const slash = mention?.query.indexOf('/') ?? -1
  const mentionProject = mention && slash > 0 ? mention.query.slice(0, slash) : null

  useEffect(() => {
    if (!mentionProject || projectFiles[mentionProject] || !repos.some((r) => r.name === mentionProject)) return
    const done = (files: string[]) => setProjectFiles((f) => ({ ...f, [mentionProject]: files.map((x) => `${mentionProject}/${x}`) }))
    api.tree({ repo: mentionProject, task: null }).then((t) => done(t.files), () => done([]))
  }, [mentionProject, projectFiles, repos])

  const suggestions = useMemo(() => {
    if (!mention) return []
    if (!mentionProject) return fuzzyFilter(mention.query, repos.map((r) => `${r.name}/`), 8)
    return fuzzyFilter(mention.query, projectFiles[mentionProject] ?? [], 8)
  }, [mention, mentionProject, projectFiles, repos])
  // For each event, which user message it is (the server edits by this number), or -1.
  const userIndex = useMemo(() => {
    let n = 0
    return (events ?? []).map((e) => (e.type === 'user' ? n++ : -1))
  }, [events])

  // Memoized so typing in the composer doesn't re-render (and re-parse the markdown of)
  // every past message; that made long chats lag on each keystroke.
  const transcript = useMemo(
    () =>
      (events ?? []).map((e, i) => (
        <EventView key={i} event={e} edit={userIndex[i] >= 0 ? { convId: id, index: userIndex[i] } : undefined} />
      )),
    [events, userIndex, id],
  )

  // Block body on purpose: newer Chrome returns a Promise from scrollIntoView, and React
  // would treat any returned value as a cleanup function and crash calling it.
  useEffect(() => {
    bottom.current?.scrollIntoView({ block: 'end' })
  }, [events, streaming])

  if (!conv) return null

  // While the agent works, a message is queued and runs when the current turn ends.
  function submit() {
    const prompt = draft.trim()
    if (!prompt) return
    // Claude takes at most 32 MB per request, and base64 adds a third.
    const total = [...images, ...files].reduce((sum, a) => sum + (a.data.length * 3) / 4, 0)
    if (total > MAX_TOTAL_BYTES) {
      return showError(`Attachments can total at most ${MAX_TOTAL_BYTES / 1_000_000} MB per message (these are ${formatSize(total)})`)
    }
    const sent = send({
      type: 'chat', conversation_id: id, prompt,
      images: images.map(({ media_type, data }) => ({ media_type, data })),
      files: files.map(({ name, media_type, data }) => ({ name, media_type, data })),
    })
    if (!sent) return showError('Not connected to the server')
    images.forEach((image) => URL.revokeObjectURL(image.url))
    setImages([])
    setFiles([])
    setDraft('')
    setMention(null)
  }

  async function attach(list: Iterable<File>) {
    try {
      const added = await readUploads(list)
      const problems = [...added.refused.map((r) => `Can't attach ${r}`)]
      if (images.length + added.images.length > MAX_IMAGES) problems.push(`At most ${MAX_IMAGES} images per message`)
      if (files.length + added.files.length > MAX_FILES) problems.push(`At most ${MAX_FILES} files per message`)
      if (problems.length) showError(problems.join('\n'))
      added.images.slice(Math.max(0, MAX_IMAGES - images.length)).forEach((image) => URL.revokeObjectURL(image.url))
      setImages((current) => [...current, ...added.images].slice(0, MAX_IMAGES))
      setFiles((current) => [...current, ...added.files].slice(0, MAX_FILES))
      input.current?.focus()
    } catch (e) {
      showError(e)
    }
  }

  function unattach(index: number) {
    URL.revokeObjectURL(images[index].url)
    setImages((current) => current.filter((_, i) => i !== index))
  }

  function unattachFile(key: string) {
    setFiles((current) => current.filter((f) => f.key !== key))
  }

  async function setModel(model: string) {
    try {
      await api.updateConversation(id, { model })
    } catch (e) {
      showError(e)
    }
  }

  async function compact() {
    const ok = confirm(
      'Compact this chat?\n\nThe agent continues from a summary of it instead of the whole history, which frees '
        + 'up its context window. The transcript here stays as it is.',
    )
    if (ok) await api.compactConversation(id).catch(showError)
  }

  function trackMention(el: HTMLTextAreaElement) {
    const before = el.value.slice(0, el.selectionStart)
    const match = /(^|\s)@([\w.\-/]*)$/.exec(before)
    setMention(match && repos.length ? { start: before.length - match[2].length - 1, query: match[2] } : null)
    setPick(0)
  }

  function insertMention(path: string) {
    if (!mention) return
    // A project ("name/") keeps the menu open for its files; a file ends the mention with a space.
    const isProject = path.endsWith('/')
    const end = mention.start + 1 + mention.query.length
    setDraft(`${draft.slice(0, mention.start)}@${path}${isProject ? '' : ' '}${draft.slice(end)}`)
    setMention(isProject ? { start: mention.start, query: path } : null)
    setPick(0)
    requestAnimationFrame(() => {
      const caret = mention.start + path.length + (isProject ? 1 : 2)
      input.current?.focus()
      input.current?.setSelectionRange(caret, caret)
    })
  }

  async function setMode(mode: Mode) {
    if (mode === conv!.mode) return
    try {
      await api.updateConversation(id, { mode })
    } catch (e) {
      showError(e)
    }
  }

  return (
    <>
      <div className="context-bar">
        <div className="segmented text" role="radiogroup" aria-label="Conversation mode">
          {(['chat', 'agent'] as const).map((m) => (
            <button
              key={m}
              role="radio"
              aria-checked={conv.mode === m}
              className={conv.mode === m ? 'on' : ''}
              disabled={busy}
              onClick={() => setMode(m)}
              title={m === 'chat' ? 'Discuss and read code. No changes to files or your machine.' : 'Can edit files, run commands, and start tasks.'}
            >
              {m === 'chat' ? 'Chat' : 'Agent'}
            </button>
          ))}
        </div>
        {models && <ModelPicker models={models} value={conv.model} onChange={setModel} />}
        <div className="spacer" />
        <ContextMeter events={events ?? []} />
        <button
          className="icon-btn"
          onClick={compact}
          disabled={busy || !(events ?? []).some((e) => e.type === 'user')}
          title="Compact: continue from a summary, freeing up the context window"
          aria-label="Compact conversation"
        >
          <Archive size={14} />
        </button>
      </div>
      <div className="transcript no-scrollbar">
        {(events ?? []).length === 0 && !busy && (
          <p className="empty">
            {conv.mode === 'chat'
              ? 'Chat mode: discuss ideas and any of your projects. Nothing on your machine is changed. Switch to Agent to make changes.'
              : 'Agent mode: ask about any of your projects or describe a change. Larger changes run as tasks you review before committing.'}
          </p>
        )}
        {transcript}
        {streaming && (
          <div className="msg-text streaming-caret">
            <Markdown remarkPlugins={[remarkGfm]} components={markdownComponents}>{streaming}</Markdown>
          </div>
        )}
        {busy && !streaming && (
          <div className="working">
            <LoaderCircle size={13} className="spin" /> Working
          </div>
        )}
        <div ref={bottom} />
      </div>
      {queued.length > 0 && (
        <div className="queued" aria-label="Queued messages">
          {queued.map((q, i) => (
            <div key={i} className="queued-item">
              <span className="faint small">Next</span>
              <span className="ellipsis">
                {q.prompt}
                {q.images ? ` (+${q.images} image${q.images > 1 ? 's' : ''})` : ''}
                {q.files ? ` (+${q.files} file${q.files > 1 ? 's' : ''})` : ''}
              </span>
              <button
                className="icon-btn"
                onClick={() => send({ type: 'unqueue', conversation_id: id, index: i })}
                aria-label="Remove queued message"
              >
                <X size={12} />
              </button>
            </div>
          ))}
        </div>
      )}
      <div className="composer-wrap">
        <form
          className={`composer ${dragging ? 'dropping' : ''}`}
          onSubmit={(e) => {
            e.preventDefault()
            submit()
          }}
          onDragOver={(e) => {
            if (![...e.dataTransfer.types].includes('Files')) return
            e.preventDefault()
            setDragging(true)
          }}
          onDragLeave={(e) => {
            if (!e.currentTarget.contains(e.relatedTarget as Node)) setDragging(false)
          }}
          onDrop={(e) => {
            setDragging(false)
            if (!e.dataTransfer.files.length) return
            e.preventDefault()
            void attach(e.dataTransfer.files)
          }}
        >
          {suggestions.length > 0 && (
            <div className="mention-menu" role="listbox" aria-label="Mention a file">
              {suggestions.map((path, i) => {
                const slash = path.endsWith('/') ? -1 : path.lastIndexOf('/')
                return (
                  <div
                    key={path}
                    role="option"
                    aria-selected={i === pick}
                    className={`palette-item ${i === pick ? 'active' : ''}`}
                    onMouseEnter={() => setPick(i)}
                    onMouseDown={(e) => (e.preventDefault(), insertMention(path))}
                  >
                    <span>{path.slice(slash + 1)}</span>
                    <span className="faint ellipsis">{slash > 0 ? path.slice(0, slash) : ''}</span>
                  </div>
                )
              })}
            </div>
          )}
          <textarea
            ref={input}
            value={draft}
            onChange={(e) => {
              setDraft(e.target.value)
              trackMention(e.target)
            }}
            onClick={(e) => trackMention(e.currentTarget)}
            onBlur={() => setMention(null)}
            onPaste={(e) => {
              const pasted = [...e.clipboardData.files]
              if (pasted.length) {
                e.preventDefault()
                void attach(pasted)
              }
            }}
            onKeyDown={(e) => {
              if (suggestions.length) {
                if (e.key === 'ArrowDown') return (e.preventDefault(), setPick((i) => (i + 1) % suggestions.length))
                if (e.key === 'ArrowUp') return (e.preventDefault(), setPick((i) => (i - 1 + suggestions.length) % suggestions.length))
                if (e.key === 'Enter' || e.key === 'Tab') return (e.preventDefault(), insertMention(suggestions[pick]))
                if (e.key === 'Escape') return (e.preventDefault(), setMention(null))
              }
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault()
                submit()
              }
            }}
            placeholder={busy ? 'The agent is working. A message sent now runs next' : conv.mode === 'chat' ? 'Discuss an idea' : 'Describe what to do'}
            rows={3}
          />
          {(images.length > 0 || files.length > 0) && (
            <div className="attachments pending">
              {files.map((file) => (
                <span key={file.key} className="thumb-wrap">
                  <span className="file-chip" title={file.name}>
                    <FileText size={16} />
                    <span className="file-chip-text">
                      <span className="ellipsis">{file.name}</span>
                      <span className="faint">{file.media_type === 'application/pdf' ? 'PDF' : 'Text'} · {formatSize(file.size)}</span>
                    </span>
                  </span>
                  <button type="button" className="thumb-remove" onClick={() => unattachFile(file.key)} aria-label={`Remove ${file.name}`}>
                    <X size={11} />
                  </button>
                </span>
              ))}
              {images.map((image, i) => (
                <span key={image.url} className="thumb-wrap">
                  <img className="thumb" src={image.url} alt={`Image ${i + 1} to send`} />
                  <button type="button" className="thumb-remove" onClick={() => unattach(i)} aria-label="Remove image">
                    <X size={11} />
                  </button>
                </span>
              ))}
            </div>
          )}
          <div className="composer-foot">
            <input
              ref={picker}
              type="file"
              multiple
              hidden
              onChange={(e) => {
                if (e.target.files?.length) void attach(e.target.files)
                e.target.value = '' // picking the same file again still fires
              }}
            />
            <button
              type="button"
              className="icon-btn attach-btn"
              onClick={() => picker.current?.click()}
              title="Add files: images, PDFs, code or text"
              aria-label="Add files"
            >
              <Plus size={16} />
            </button>
            <span className="faint small">
              {conv.mode === 'chat' ? 'Chat mode' : 'Agent mode'}
              {repos.length ? ' · @ to mention a file' : ''}
            </span>
            <div className="spacer" />
            {busy && (
              <button
                type="button"
                className="send-btn stop"
                onClick={() => send({ type: 'stop', conversation_id: id })}
                title="Stop (also drops queued messages)"
                aria-label="Stop"
              >
                <Square size={11} fill="currentColor" />
              </button>
            )}
            <button
              type="submit"
              className="send-btn"
              disabled={!draft.trim()}
              title={busy ? 'Queue: runs when the current turn ends' : 'Send'}
              aria-label={busy ? 'Queue message' : 'Send'}
            >
              <ArrowUp size={15} />
            </button>
          </div>
        </form>
      </div>
    </>
  )
}
