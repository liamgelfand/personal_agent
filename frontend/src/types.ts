// Shapes returned by the Python server (src/personal_agent/*).

export type Access = 'read' | 'write'

export type Repo = { name: string; path: string; github: string | null }

export type Mode = 'agent' | 'chat'

export type Conversation = {
  id: string
  title: string
  repo: string | null
  mode: Mode
  session_id: string | null
  model: string | null // null: the configured orchestrator model
  created_at: number
  updated_at: number
  busy?: boolean
}

export type TaskStatus =
  | 'queued' | 'implementing' | 'reviewing' | 'fixing' | 'ready' | 'failed' | 'stopped' | 'discarded' | 'merged'

export type Task = {
  id: string
  conversation_id: string | null
  repo: string
  title: string
  spec: string
  branch: string
  base_sha: string
  base_branch: string | null // the branch it started from and its PR targets
  hold_merge: number // 1: its PR is never merged automatically
  worktree: string
  status: TaskStatus
  review_rounds: number
  pr_url: string | null
  // 'open': a real PR; 'compare': pr_url is GitHub's compare page (gh could not open the PR);
  // 'merged' / 'closed': what happened to the PR on GitHub (see prsync.py)
  pr_state: 'open' | 'compare' | 'merged' | 'closed' | null
  pr_checks: { state: 'passing' | 'failing' | 'pending'; failed: string[] } | null // CI on the PR
  pr_review: 'APPROVED' | 'CHANGES_REQUESTED' | 'REVIEW_REQUIRED' | null
  pr_comments: number // review feedback on the PR
  // Best-of-N: attempts at one task share group_id; once judged, chosen is 1 for the kept one, 0 for the rest
  group_id: string | null
  attempt: number | null
  chosen: number | null
  finish_error: string | null // why the push/PR after review failed; the task stays ready
  error: string | null
  timing: string | null // per-phase durations once finished, e.g. "implement 9m, review 5m"
  created_at: number
  updated_at: number
}

export type Finding = {
  file: string
  line: number
  severity: 'blocking' | 'should_fix' | 'nit'
  title: string
  detail: string
}

export type Review = {
  verdict: 'approve' | 'changes_requested'
  summary: string
  findings: Finding[]
  created_at?: number
}

// Persisted conversation/task events plus live-only ones.
export type AgentEvent =
  | { type: 'user'; text: string; images?: string[]; files?: AttachedFile[]; auto?: boolean } // images: attachment ids; auto: a task update the app sent
  | { type: 'text'; agent: string; text: string }
  | { type: 'tool'; agent: string; name: string; summary: string; subagent: string | null }
  | {
      type: 'result'; is_error: boolean; num_turns: number; cost_usd: number | null; errors: string[] | null
      limit?: string | null // set when the usage limit refused the run (a 'limit' event says so already)
      tokens?: TokenCounts | null; model?: string | null; duration_ms?: number | null
      context_tokens?: number | null; context_window?: number | null // how full the context window got
    }
  | { type: 'compacted'; text: string; auto?: boolean } // the chat's session was replaced by this summary (auto: because its context grew large)
  | { type: 'task_link'; task_id: string; title: string }
  | { type: 'review'; agent: string; review: Review }
  | { type: 'error'; message: string }
  | { type: 'warning'; message: string }
  | { type: 'limit'; message: string } // the plan's usage limit stopped the run
  | { type: 'stopped' }
  | { type: 'resumed'; text: string }
  | { type: 'phase'; text: string; phase: string; seconds: number }
  | { type: 'timing'; text: string; summary: string }
  | { type: 'finished'; text: string; url: string; pr_state: 'open' | 'compare' }
  | { type: 'checkpoint'; id: string; files: string[]; restored?: boolean }

// A message sent while the chat was busy, waiting to run.
export type QueuedMessage = { prompt: string; images: number; files?: number }

export type ModelGroup = 'latest' | 'more' | 'alias'
export type ModelChoice = { id: string; label: string; description: string; group: ModelGroup }
export type ModelChoices = { default: string; choices: ModelChoice[] }

// A PDF or text file sent with a message.
export type AttachedFile = { id: string; name: string }
// A PDF or text file picked in the composer, not sent yet.
export type FileUpload = { name: string; media_type: string; data: string; size: number; key: string }

// An image pasted into the composer, not sent yet.
export type ImageUpload = { media_type: string; data: string; url: string }

export type Branch = { name: string; upstream: string | null; ahead: number; behind: number }
export type BranchState = { current: string | null; branches: Branch[] }
export type Commit = { sha: string; short: string; author: string; time: number; subject: string }

// A scheduled task from config.yaml (times in epoch seconds; next_run null: not within a month).
export type ScheduleInfo = { name: string; cron: string; repo: string; last_run: number | null; next_run: number | null }

export type FileStatus = {
  path: string
  index: string
  worktree: string
  untracked: boolean
  staged: boolean
  unstaged: boolean
}

export type GitStatus = { branch: string; files: FileStatus[]; is_repo: boolean; access?: Access }

export type AuthStatus = {
  billing: 'subscription' | 'api'
  loggedIn?: boolean
  authMethod?: string
  subscriptionType?: string
  email?: string
  orgName?: string
  api_key_in_env?: boolean
  error?: string
}

// Kinds of calls (approval reasons) that go ahead without asking; auto_approve allows all of them.
export type ApprovalRules = { auto_approve: boolean; rules: string[] }

export type UsageWindow = { utilization: number; resetsAt: number; status: string }

// Tokens by kind: cache writes and reads apart, since a write costs about 20 times a read.
export type TokenCounts = { input_tokens: number; cache_write_tokens: number; cache_read_tokens: number; output_tokens: number }

// What a set of agent runs used. cost_usd is API-equivalent: on a plan, a measure of its limits.
export type UsageTotals = TokenCounts & {
  runs: number; cost_usd: number; turns: number; seconds: number; errors: number
  first_at: number | null; last_at: number | null
}
export type UsageGroup = UsageTotals & { key: string | null; kind: string }
export type UsageTop = UsageGroup & { label: string; task_id: string | null }
export type UsagePeriod = { total: UsageTotals; by_kind: UsageGroup[]; by_model: UsageGroup[]; top: UsageTop[] }
export type UsageReport = {
  windows: Record<string, UsageWindow>
  limit_per_dollar: number | null // share (0-1) of the 5-hour limit a dollar of usage has used up lately
  periods: Record<'5h' | '24h' | '7d', UsagePeriod>
  history: { ts: number; utilization: number; resets_at: number | null }[]
}
// A task's usage: its implementer runs and its reviews. limit_share: estimated share (0-1) of the 5-hour limit.
export type TaskUsage = UsageTotals & { reviews: number; models: string | null; limit_share: number | null }

// A run's usage while it goes ('run_progress'), estimated from its model calls so far; cost and
// limit_share are null for a model with no finished runs to price it from.
export type RunProgress = {
  run_id: number; kind: string; ref: string | null; model: string
  tokens: TokenCounts; calls: number; cost_usd: number | null; limit_share: number | null
}

export type Approval = {
  id: string
  tool: string
  summary: string
  reason: string
  rememberable: boolean // the user may always allow this kind of call (reason)
  conversation_id?: string
  task_id?: string
  workspace?: string
}

// The IDE side: a repo's main checkout, or a task's worktree.
export type WorkspaceRef = { repo: string; task: string | null }

export const wsKey = (w: WorkspaceRef) => (w.task ? `${w.repo}@${w.task}` : w.repo)

export type SearchMatch = { path: string; line: number; text: string }

export type RemoteInfo = { enabled: boolean; port: number; urls: string[]; ntfy: boolean; token?: string }

export type AdminState = {
  boot_id: string
  pending: { server: boolean; ui: boolean }
  building: boolean
  supervised: boolean
  // The self-updater's latest run (updater.py): updating, restarting into the new version, or failed (undone).
  update: { state: 'updating' | 'restarting' | 'failed'; version: string; error: string | null } | null
}

export type MobileView = 'chat' | 'files' | 'changes' | 'tasks' | 'editor'
export type SideTab = 'files' | 'search' | 'changes' | 'tasks'

export type Tab =
  | { id: string; kind: 'file'; ws: WorkspaceRef; path: string; line?: number }
  | { id: string; kind: 'diff'; ws: WorkspaceRef; path: string; staged: boolean; line?: number }
  | { id: string; kind: 'task'; taskId: string }
