import { create } from 'zustand'
import { api, ApiError } from './api'
import * as chatTabList from './chatTabs'
import { addComment, pruneComments } from './diffComments'
import type { DiffComment } from './diffComments'
import { pruneDismissed } from './taskNotices'
import type {
  AdminState, AgentEvent, Approval, ApprovalRules, Conversation, ModelChoices, QueuedMessage, MobileView, Mode, Repo, Review, SideTab, Tab, Task, UsageWindow,
  WorkspaceRef,
} from './types'
import { wsKey } from './types'

const mobileQuery = window.matchMedia('(max-width: 820px)')
mobileQuery.addEventListener('change', (e) => {
  // The phone layout has no terminal dock, so its shells are closed (the server kills them when the
  // socket drops); forget their tabs rather than silently starting new shells under the old titles.
  // Back on desktop, an open dock gets one fresh shell.
  useApp.setState(e.matches ? { isMobile: true, terminals: [], activeTerminal: null } : { isMobile: false })
  const { terminalOpen, terminals, newTerminal } = useApp.getState()
  if (!e.matches && terminalOpen && !terminals.length) newTerminal()
})

const CHAT_TABS_KEY = 'chatTabs'
const DISMISSED_TASKS_KEY = 'dismissedTasks'
const TERMINAL_KEY = 'terminalDock'
const DIFF_COMMENTS_KEY = 'diffComments'
const WORKSPACE_KEY = 'workspace'
export const MAX_TERMINALS = 8 // the server's limit too (terminal.py)

function loadChatTabs(): { ids?: unknown; active?: unknown } {
  try {
    return JSON.parse(localStorage.getItem(CHAT_TABS_KEY) ?? '{}') ?? {}
  } catch {
    return {}
  }
}

// The project (and task worktree) selected last time, if it still exists; else the first project.
function loadWorkspace(repos: { name: string }[], tasks: { id: string; repo: string }[]): WorkspaceRef | null {
  try {
    const saved = JSON.parse(localStorage.getItem(WORKSPACE_KEY) ?? 'null')
    if (saved && repos.some((r) => r.name === saved.repo)) {
      const task = typeof saved.task === 'string' && tasks.some((t) => t.id === saved.task && t.repo === saved.repo) ? saved.task : null
      return { repo: saved.repo, task }
    }
  } catch {
    // fall through to the default
  }
  return repos[0] ? { repo: repos[0].name, task: null } : null
}

function loadDismissedTasks(): string[] {
  try {
    return pruneDismissed(JSON.parse(localStorage.getItem(DISMISSED_TASKS_KEY) ?? '[]'))
  } catch {
    return []
  }
}

function loadDiffComments(): Record<string, DiffComment[]> {
  try {
    return pruneComments(JSON.parse(localStorage.getItem(DIFF_COMMENTS_KEY) ?? '{}'))
  } catch {
    return {}
  }
}

function loadTerminalDock(): { open: boolean; height: number } {
  try {
    const saved = JSON.parse(localStorage.getItem(TERMINAL_KEY) ?? '{}') ?? {}
    return { open: saved.open === true, height: typeof saved.height === 'number' ? saved.height : 260 }
  } catch {
    return { open: false, height: 260 }
  }
}

// A shell's folder, decided when it opens: the project (and task worktree) selected in the top bar,
// or the workspace folder when none is. The server resolves the actual path.
function terminalTarget(s: State): Omit<TerminalRef, 'id'> {
  const { repo, task } = s.workspace ?? { repo: null, task: null }
  const taskTitle = task ? s.tasks.find((t) => t.id === task)?.title : undefined
  return { repo, task, title: repo ? (task ? `${repo}: ${taskTitle ?? 'task'}` : repo) : 'workspace' }
}

let terminalSeq = 0

// Conversations whose full event history has been fetched. After that the socket keeps them current,
// so switching back to an open tab must not refetch (a refetch can drop events arriving meanwhile).
const loadedConvs = new Set<string>()

function cacheConvs(cache: Record<string, Conversation>, convs: Conversation[]) {
  return convs.length ? { ...cache, ...Object.fromEntries(convs.map((c) => [c.id, c])) } : cache
}

// The conversation list is capped and History search filters it, so a tab's conversation may be missing
// from it. Ask the server about those ones; only a 404 means it is gone.
async function liveChatTabs(ids: string[], conversations: Conversation[]) {
  const listed = new Set(conversations.map((c) => c.id))
  const found: Conversation[] = []
  const gone: string[] = []
  await Promise.all(
    ids.filter((id) => !listed.has(id)).map((id) =>
      api.conversation(id).then(
        (c) => void found.push(c),
        (err) => void (err instanceof ApiError && err.status === 404 && gone.push(id)),
      ),
    ),
  )
  return { gone, found }
}

// A chat that was opened but never used is deleted when the user leaves it, rather than lingering blank.
const discarding = new Set<string>()
function discardIfBlank(id: string | null) {
  const s = useApp.getState()
  if (!id || discarding.has(id) || !loadedConvs.has(id) || s.busyConvs[id] || s.convEvents[id]?.length !== 0) return
  discarding.add(id)
  api.deleteConversation(id).catch(() => {}).finally(() => discarding.delete(id))
}

export type TerminalRef ={ id: string; repo: string | null; task: string | null; title: string }

type ReviewState = { review: Review | null; running: boolean; progress: string[] }

type State = {
  repos: Repo[]
  workspace: WorkspaceRef | null

  conversations: Conversation[]
  activeConv: string | null
  convEvents: Record<string, AgentEvent[]>
  streaming: Record<string, string>
  busyConvs: Record<string, boolean>
  // Messages waiting for each chat's current turn to end (see ChatManager.submit).
  queuedMessages: Record<string, QueuedMessage[]>
  models: ModelChoices | null
  chatTabs: string[]
  unseenConvs: Record<string, boolean>
  // Every conversation seen, by id. Tabs and the open chat read from here, because `conversations`
  // is capped and History search filters it.
  convCache: Record<string, Conversation>

  tasks: Task[]
  taskEvents: Record<string, AgentEvent[]>
  // Finished tasks whose notification card was dismissed (see taskNotices.ts).
  dismissedTasks: string[]

  approvals: Approval[]
  approvalRules: ApprovalRules | null
  windows: Record<string, UsageWindow>
  fsVersion: Record<string, number>
  reviews: Record<string, ReviewState>
  // Line comments made in diffs, per workspace, waiting to be sent to the agent (see diffComments.ts).
  diffComments: Record<string, DiffComment[]>

  tabs: Tab[]
  activeTab: string | null
  dirtyTabs: Record<string, boolean>
  toast: { text: string; kind: 'error' | 'info' } | null

  sideTab: SideTab
  isMobile: boolean
  mobileView: MobileView
  quickOpen: boolean
  admin: AdminState | null
  adminLog: string[]
  restarting: boolean
  // The server restarted with new code while files had unsaved edits, so the page did not reload itself.
  appUpdated: boolean
  undone: Record<string, boolean>

  terminals: TerminalRef[]
  activeTerminal: string | null
  terminalOpen: boolean
  terminalHeight: number

  init: () => Promise<void>
  resync: () => Promise<void>
  setWorkspace: (ws: WorkspaceRef) => void
  openConversation: (id: string, refetch?: boolean) => Promise<void>
  closeChatTab: (id: string) => Promise<void>
  cycleChatTab: (step: number) => Promise<void>
  newConversation: (mode?: Mode) => Promise<void>
  refreshConversations: (q?: string) => Promise<void>
  refreshTasks: () => Promise<void>
  dismissTask: (id: string) => void
  openTab: (tab: Tab) => void
  closeTab: (id: string) => void
  // After a rename (to) or delete (to = null) of `from` in the explorer: file tabs under it follow, diffs close.
  moveTabs: (ws: WorkspaceRef, from: string, to: string | null) => void
  setDirty: (id: string, dirty: boolean) => void
  loadReview: (ws: WorkspaceRef) => Promise<void>
  addDiffComment: (ws: WorkspaceRef, comment: DiffComment) => void
  removeDiffComment: (ws: WorkspaceRef, index: number) => void
  clearDiffComments: (ws: WorkspaceRef) => void
  showError: (err: unknown) => void
  showInfo: (text: string) => void
  toggleTerminal: () => void
  newTerminal: () => void
  closeTerminal: (id: string) => void
}

export const useApp = create<State>((set, get) => ({
  repos: [],
  workspace: null,
  conversations: [],
  activeConv: null,
  convEvents: {},
  streaming: {},
  busyConvs: {},
  queuedMessages: {},
  models: null,
  chatTabs: [],
  unseenConvs: {},
  convCache: {},
  tasks: [],
  taskEvents: {},
  dismissedTasks: loadDismissedTasks(),
  approvals: [],
  approvalRules: null,
  windows: {},
  fsVersion: {},
  reviews: {},
  diffComments: loadDiffComments(),
  tabs: [],
  activeTab: null,
  dirtyTabs: {},
  toast: null,

  sideTab: 'files',
  isMobile: mobileQuery.matches,
  mobileView: 'chat',
  quickOpen: false,
  admin: null,
  adminLog: [],
  restarting: false,
  appUpdated: false,
  undone: {},

  terminals: [],
  activeTerminal: null,
  terminalOpen: loadTerminalDock().open,
  terminalHeight: loadTerminalDock().height,

  async init() {
    const [repos, conversations, tasks, models] = await Promise.all([
      api.repos(), api.conversations(), api.tasks(), api.models(),
    ])
    const busyConvs = Object.fromEntries(conversations.filter((c) => c.busy).map((c) => [c.id, true]))
    const saved = loadChatTabs()
    const ids = chatTabList.pruneChatTabs(saved.ids)
    const { gone, found } = await liveChatTabs(ids, conversations)
    const chatTabs = ids.filter((id) => !gone.includes(id))
    set((s) => ({
      repos, conversations, tasks, models, busyConvs, chatTabs,
      convCache: cacheConvs(s.convCache, found),
      workspace: loadWorkspace(repos, tasks),
    }))
    const first = chatTabs.includes(saved.active as string) ? (saved.active as string) : (chatTabs[0] ?? conversations[0]?.id)
    if (first) await get().openConversation(first)
    if (get().terminalOpen && !get().terminals.length) get().newTerminal()
  },

  async resync() {
    const [conversations, tasks] = await Promise.all([api.conversations(), api.tasks()])
    const busyConvs = Object.fromEntries(conversations.map((c) => [c.id, !!c.busy]))
    // Conversations deleted while disconnected lose their tabs, as a missed conversation_deleted would have done.
    const { gone, found } = await liveChatTabs(get().chatTabs, conversations)
    const before = get().activeConv
    const next = chatTabList.removeChatTabs({ ids: get().chatTabs, active: before }, gone)
    set((s) => ({ conversations, tasks, busyConvs, chatTabs: next.ids, activeConv: next.active, convCache: cacheConvs(s.convCache, found) }))
    // Events may have been missed while disconnected, so every loaded conversation is stale.
    loadedConvs.clear()
    if (next.active) await get().openConversation(next.active, true)
  },

  setWorkspace(ws) {
    set({ workspace: ws })
  },

  async openConversation(id, refetch = false) {
    const previous = get().activeConv
    if (previous !== id) discardIfBlank(previous)
    set((s) => {
      const unseenConvs = { ...s.unseenConvs }
      delete unseenConvs[id]
      return { activeConv: id, chatTabs: chatTabList.addChatTab(s.chatTabs, id), unseenConvs }
    })
    if (loadedConvs.has(id) && !refetch) return
    const { events, ...conv } = await api.conversation(id)
    loadedConvs.add(id)
    set((s) => ({
      convCache: cacheConvs(s.convCache, [conv]),
      convEvents: { ...s.convEvents, [id]: events },
      busyConvs: { ...s.busyConvs, [id]: !!conv.busy },
    }))
  },

  async newConversation(mode = 'agent') {
    const previous = get().activeConv
    const conv = await api.createConversation(mode)
    loadedConvs.add(conv.id)
    discardIfBlank(previous)
    set((s) => ({
      conversations: s.conversations.some((c) => c.id === conv.id) ? s.conversations : [conv, ...s.conversations],
      activeConv: conv.id,
      chatTabs: chatTabList.addChatTab(s.chatTabs, conv.id),
      convEvents: { ...s.convEvents, [conv.id]: [] },
    }))
  },

  async closeChatTab(id) {
    const s = get()
    discardIfBlank(id)
    const next = chatTabList.closeChatTab({ ids: s.chatTabs, active: s.activeConv }, id)
    set({ chatTabs: next.ids })
    if (next.active === s.activeConv) return
    if (next.active) await get().openConversation(next.active)
    else set({ activeConv: null })
  },

  async cycleChatTab(step) {
    const s = get()
    const next = chatTabList.cycleChatTab({ ids: s.chatTabs, active: s.activeConv }, step)
    if (next && next !== s.activeConv) await get().openConversation(next)
  },

  async refreshConversations(q) {
    set({ conversations: await api.conversations(q) })
  },

  async refreshTasks() {
    set({ tasks: await api.tasks() })
  },

  dismissTask(id) {
    set((s) => ({ dismissedTasks: pruneDismissed([...s.dismissedTasks, id]) }))
  },

  openTab(tab) {
    set((s) => {
      const existing = s.tabs.findIndex((t) => t.id === tab.id)
      const tabs = existing >= 0 ? s.tabs.map((t, i) => (i === existing ? tab : t)) : [...s.tabs, tab]
      // On a phone only one pane shows at a time, so opening something jumps to the editor.
      return { tabs, activeTab: tab.id, ...(s.isMobile ? { mobileView: 'editor' as const } : {}) }
    })
  },

  closeTab(id) {
    set((s) => {
      const index = s.tabs.findIndex((t) => t.id === id)
      const tabs = s.tabs.filter((t) => t.id !== id)
      const activeTab = s.activeTab === id ? (tabs[Math.max(0, index - 1)]?.id ?? null) : s.activeTab
      const dirtyTabs = { ...s.dirtyTabs }
      delete dirtyTabs[id]
      return { tabs, activeTab, dirtyTabs }
    })
  },

  moveTabs(ws, from, to) {
    const key = wsKey(ws)
    const under = (t: Tab): t is Extract<Tab, { kind: 'file' | 'diff' }> =>
      t.kind !== 'task' && wsKey(t.ws) === key && (t.path === from || t.path.startsWith(`${from}/`))
    const ids = new Map<string, string | null>()
    const tabs: Tab[] = []
    for (const t of get().tabs) {
      if (!under(t)) {
        tabs.push(t)
      } else if (to !== null && t.kind === 'file') {
        const path = to + t.path.slice(from.length)
        const moved = { ...t, path, id: tabId.file(ws, path), line: undefined }
        ids.set(t.id, moved.id)
        if (!tabs.some((o) => o.id === moved.id)) tabs.push(moved)
      } else {
        ids.set(t.id, null)
      }
    }
    if (!ids.size) return
    set((s) => {
      const dirtyTabs = { ...s.dirtyTabs }
      for (const id of ids.keys()) delete dirtyTabs[id]
      let activeTab = s.activeTab
      if (activeTab && ids.has(activeTab)) {
        const index = s.tabs.findIndex((t) => t.id === activeTab)
        activeTab = ids.get(activeTab) ?? tabs[Math.max(0, Math.min(index, tabs.length) - 1)]?.id ?? null
      }
      return { tabs, activeTab, dirtyTabs }
    })
  },

  setDirty(id, dirty) {
    set((s) => ({ dirtyTabs: { ...s.dirtyTabs, [id]: dirty } }))
  },

  async loadReview(ws) {
    const { review, running } = await api.review(ws)
    const key = wsKey(ws)
    set((s) => ({ reviews: { ...s.reviews, [key]: { review, running, progress: s.reviews[key]?.progress ?? [] } } }))
  },

  addDiffComment(ws, comment) {
    const key = wsKey(ws)
    set((s) => ({ diffComments: { ...s.diffComments, [key]: addComment(s.diffComments[key] ?? [], comment) } }))
  },

  removeDiffComment(ws, index) {
    const key = wsKey(ws)
    set((s) => ({ diffComments: { ...s.diffComments, [key]: (s.diffComments[key] ?? []).filter((_, i) => i !== index) } }))
  },

  clearDiffComments(ws) {
    const key = wsKey(ws)
    set((s) => {
      const diffComments = { ...s.diffComments }
      delete diffComments[key]
      return { diffComments }
    })
  },

  showError(err) {
    set({ toast: { text: err instanceof Error ? err.message : String(err), kind: 'error' } })
    setTimeout(() => set({ toast: null }), 6000)
  },

  showInfo(text) {
    set({ toast: { text, kind: 'info' } })
    setTimeout(() => set({ toast: null }), 4000)
  },

  toggleTerminal() {
    const open = !get().terminalOpen
    set({ terminalOpen: open })
    if (open && !get().terminals.length) get().newTerminal()
  },

  newTerminal() {
    const s = get()
    if (s.terminals.length >= MAX_TERMINALS) return
    const term = { id: `t${Date.now().toString(36)}-${++terminalSeq}`, ...terminalTarget(s) }
    set({ terminals: [...s.terminals, term], activeTerminal: term.id, terminalOpen: true })
  },

  closeTerminal(id) {
    set((s) => {
      const index = s.terminals.findIndex((t) => t.id === id)
      const terminals = s.terminals.filter((t) => t.id !== id)
      const activeTerminal = s.activeTerminal === id ? (terminals[Math.max(0, index - 1)]?.id ?? null) : s.activeTerminal
      // Closing the last one hides the dock rather than leaving it empty.
      return { terminals, activeTerminal, ...(terminals.length ? {} : { terminalOpen: false }) }
    })
  },
}))

useApp.subscribe((s, prev) => {
  // Covers init, refreshes and conversation_updated (which adds unlisted conversations to the list).
  if (s.conversations !== prev.conversations && s.conversations.some((c) => s.convCache[c.id] !== c)) {
    useApp.setState({ convCache: cacheConvs(s.convCache, s.conversations) })
  }
  if (s.chatTabs !== prev.chatTabs || s.activeConv !== prev.activeConv) {
    localStorage.setItem(CHAT_TABS_KEY, JSON.stringify({ ids: s.chatTabs, active: s.activeConv }))
  }
  if (s.workspace && s.workspace !== prev.workspace) {
    localStorage.setItem(WORKSPACE_KEY, JSON.stringify(s.workspace))
  }
  if (s.terminalOpen !== prev.terminalOpen || s.terminalHeight !== prev.terminalHeight) {
    localStorage.setItem(TERMINAL_KEY, JSON.stringify({ open: s.terminalOpen, height: s.terminalHeight }))
  }
  if (s.diffComments !== prev.diffComments) {
    localStorage.setItem(DIFF_COMMENTS_KEY, JSON.stringify(s.diffComments))
  }
  if (s.dismissedTasks !== prev.dismissedTasks) {
    localStorage.setItem(DISMISSED_TASKS_KEY, JSON.stringify(s.dismissedTasks))
  }
})

export function hasUnsavedEdits(s: Pick<State, 'dirtyTabs'>) {
  return Object.values(s.dirtyTabs).some(Boolean)
}

export const tabId = {
  file: (ws: WorkspaceRef, path: string) => `file:${wsKey(ws)}:${path}`,
  diff: (ws: WorkspaceRef, path: string, staged: boolean) => `diff:${wsKey(ws)}:${staged ? 'staged' : 'work'}:${path}`,
  task: (id: string) => `task:${id}`,
}
