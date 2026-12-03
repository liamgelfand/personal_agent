import { describe, expect, it } from 'vitest'
import { pruneDismissed, taskNotices } from './taskNotices'

describe('task notices', () => {
  const now = 1_000_000
  const day = 24 * 3600
  const tasks = [
    { id: 'old', status: 'ready', updated_at: now - 8 * day },
    { id: 'failed', status: 'failed', updated_at: now - 2 * day },
    { id: 'ready', status: 'ready', updated_at: now - 60 },
    { id: 'running', status: 'implementing', updated_at: now },
    { id: 'merged', status: 'merged', updated_at: now },
    { id: 'seen', status: 'ready', updated_at: now },
  ]

  it('lists recent finished tasks not yet dismissed, newest first', () => {
    expect(taskNotices(tasks, ['seen'], now).map((t) => t.id)).toEqual(['ready', 'failed'])
    expect(taskNotices(tasks, ['seen', 'ready', 'failed'], now)).toEqual([])
  })

  it('cleans saved dismissed ids', () => {
    expect(pruneDismissed(['a', 'b', 'a', 3, null])).toEqual(['a', 'b'])
    expect(pruneDismissed('junk')).toEqual([])
    expect(pruneDismissed(['a', 'b', 'c'], 2)).toEqual(['b', 'c'])
  })
})
