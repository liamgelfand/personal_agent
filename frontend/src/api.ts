import type {
  AdminState, AgentEvent, TaskUsage, UsageReport, ApprovalRules, BranchState, Commit, ModelChoices, ScheduleInfo, AuthStatus, Conversation, GitStatus, Mode, RemoteInfo, Repo, Review, SearchMatch, Task,
  WorkspaceRef,
} from './types'

export class ApiError extends Error {
  readonly status: number
  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }
}

async function request<T>(method: string, url: string, body?: unknown): Promise<T> {
  const res = await fetch(url, {
    method,
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  if (!res.ok) {
    const detail = await res.json().then((d) => d.detail).catch(() => res.statusText)
    throw new ApiError(typeof detail === 'string' ? detail : JSON.stringify(detail), res.status)
  }
  return res.json()
}

function wsQuery(ws: WorkspaceRef, extra: Record<string, string> = {}) {
  const params = new URLSearchParams({ repo: ws.repo, ...extra })
  if (ws.task) params.set('task', ws.task)
  return params.toString()
}

// version identifies the contents read; saving with it fails with 409 if the file changed on disk since.
export type FileContent = {
  path: string
  binary: boolean
  too_large: boolean
  size: number
  content: string
  version: string | null
}

export const api = {
  repos: () => request<Repo[]>('GET', '/api/repos'),
  auth: () => request<AuthStatus>('GET', '/api/auth'),

  conversations: (q?: string) =>
    request<Conversation[]>('GET', `/api/conversations${q ? `?q=${encodeURIComponent(q)}` : ''}`),
  conversation: (id: string) =>
    request<Conversation & { events: AgentEvent[] }>('GET', `/api/conversations/${id}`),
  createConversation: (mode: Mode) => request<Conversation>('POST', '/api/conversations', { mode }),
  updateConversation: (id: string, patch: { title?: string; mode?: Mode; model?: string }) =>
    request<Conversation>('PATCH', `/api/conversations/${id}`, patch),
  deleteConversation: (id: string) => request('DELETE', `/api/conversations/${id}`),
  editMessage: (id: string, index: number, text: string) =>
    request('POST', `/api/conversations/${id}/edit`, { index, text }),
  compactConversation: (id: string) => request('POST', `/api/conversations/${id}/compact`),
  models: () => request<ModelChoices>('GET', '/api/models'),
  usage: () => request<UsageReport>('GET', '/api/usage'),
  taskUsage: () => request<Record<string, TaskUsage>>('GET', '/api/usage/tasks'),
  openUrl: (url: string) => request('POST', '/api/open-url', { url }),

  tasks: () => request<Task[]>('GET', '/api/tasks'),
  task: (id: string) => request<Task & { events: AgentEvent[] }>('GET', `/api/tasks/${id}`),
  stopTask: (id: string) => request('POST', `/api/tasks/${id}/stop`),
  followUpTask: (id: string, message: string) => request<Task>('POST', `/api/tasks/${id}/follow-up`, { message }),
  addressReview: (id: string) => request<Task>('POST', `/api/tasks/${id}/address-review`),
  fixChecks: (id: string) => request<Task>('POST', `/api/tasks/${id}/fix-checks`),
  syncPullRequests: () => request('POST', '/api/tasks/sync'),
  schedules: () => request<ScheduleInfo[]>('GET', '/api/schedules'),
  runSchedule: (name: string) => request<Task[]>('POST', `/api/schedules/${encodeURIComponent(name)}/run`),
  openPr: (id: string) => request<{ url: string }>('POST', `/api/tasks/${id}/pr`),
  // saved: where unmerged work was kept as a patch before the worktree went, if there was any
  discardTask: (id: string) => request<{ ok: boolean; saved: string | null }>('DELETE', `/api/tasks/${id}`),

  tree: (ws: WorkspaceRef) =>
    request<{ root: string; access: string; files: string[]; dirs: string[] }>('GET', `/api/fs/tree?${wsQuery(ws)}`),
  file: (ws: WorkspaceRef, path: string) => request<FileContent>('GET', `/api/fs/file?${wsQuery(ws, { path })}`),
  // version: what the editor read, so a conflicting change on disk is refused (null overwrites it).
  saveFile: (ws: WorkspaceRef, path: string, content: string, version: string | null) =>
    request<{ version: string }>('PUT', `/api/fs/file?${wsQuery(ws, { path })}`, { content, version }),
  createEntry: (ws: WorkspaceRef, path: string, dir: boolean) =>
    request('POST', `/api/fs/entry?${wsQuery(ws)}`, { path, dir }),
  renameEntry: (ws: WorkspaceRef, path: string, newPath: string) =>
    request('POST', `/api/fs/rename?${wsQuery(ws)}`, { path, new_path: newPath }),
  deleteEntry: (ws: WorkspaceRef, path: string) => request('DELETE', `/api/fs/entry?${wsQuery(ws, { path })}`),

  status: (ws: WorkspaceRef) => request<GitStatus>('GET', `/api/git/status?${wsQuery(ws)}`),
  diff: (ws: WorkspaceRef, path: string, staged: boolean) =>
    // version: the working file's, for saving edits made in an unstaged diff (null for staged diffs)
    request<{ original: string; modified: string; version: string | null }>(
      'GET', `/api/git/diff?${wsQuery(ws, { path, staged: String(staged) })}`,
    ),
  gitAction: (ws: WorkspaceRef, action: 'stage' | 'unstage' | 'discard', paths: string[]) =>
    request('POST', `/api/git/${action}?${wsQuery(ws)}`, { paths }),
  branches: (ws: WorkspaceRef) => request<BranchState>('GET', `/api/git/branches?${wsQuery(ws)}`),
  log: (ws: WorkspaceRef) => request<Commit[]>('GET', `/api/git/log?${wsQuery(ws)}`),
  showCommit: (ws: WorkspaceRef, sha: string) => request<{ text: string }>('GET', `/api/git/show?${wsQuery(ws, { sha })}`),
  switchBranch: (ws: WorkspaceRef, branch: string, create: boolean) =>
    request('POST', `/api/git-switch?${wsQuery(ws)}`, { branch, create }),
  gitRemote: (ws: WorkspaceRef, op: 'fetch' | 'pull' | 'push') => request('POST', `/api/git-remote/${op}?${wsQuery(ws)}`),
  commit: (ws: WorkspaceRef, message: string) =>
    request<{ sha: string }>('POST', `/api/git-commit?${wsQuery(ws)}`, { message }),

  search: (ws: WorkspaceRef, q: string, regex: boolean, caseSensitive: boolean) =>
    request<{ matches: SearchMatch[]; truncated: boolean }>(
      'GET', `/api/fs/search?${wsQuery(ws, { q, regex: String(regex), case: String(caseSensitive) })}`,
    ),
  mergeTask: (id: string, message?: string) => request<{ sha: string }>('POST', `/api/tasks/${id}/merge`, { message }),
  restoreCheckpoint: (id: string) => request<{ restored: string[] }>('POST', `/api/checkpoints/${id}/restore`),

  admin: () => request<AdminState & { busy: Record<string, number> }>('GET', '/api/admin'),
  rebuild: () => request('POST', '/api/admin/rebuild'),
  restart: (force = false) => request('POST', `/api/admin/restart?force=${force}`),
  remote: () => request<RemoteInfo>('GET', '/api/remote'),
  testNotification: () => request('POST', '/api/notify/test'),

  approvalRules: () => request<ApprovalRules>('GET', '/api/approval-rules'),
  deleteApprovalRule: (reason: string) =>
    request<ApprovalRules>('DELETE', `/api/approval-rules?reason=${encodeURIComponent(reason)}`),

  review: (ws: WorkspaceRef) =>
    request<{ review: Review | null; running: boolean }>('GET', `/api/review?${wsQuery(ws)}`),
  startReview: (ws: WorkspaceRef) => request('POST', `/api/review?${wsQuery(ws)}`),
}
