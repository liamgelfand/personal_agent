import { useApp } from './store'
import { taskNotices } from './taskNotices'
import type { TaskStatus } from './types'

// A task in one of these is still running (the server's ACTIVE set in tasks.py).
export const ACTIVE_STATUSES = new Set<TaskStatus>(['queued', 'implementing', 'reviewing', 'fixing'])

// Finished tasks (any repo) that still need a look, until dismissed. The Tasks tab shows their count.
export function useTaskNotices() {
  const tasks = useApp((s) => s.tasks)
  const dismissed = useApp((s) => s.dismissedTasks)
  return taskNotices(tasks, dismissed)
}
