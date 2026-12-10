import { describe, expect, it } from 'vitest'
import { stepsOf, toolStep } from './steps'
import type { AgentEvent } from './types'

describe('task steps', () => {
  it('lists tool calls and notes in order, then the reviewer’s progress', () => {
    const events: AgentEvent[] = [
      { type: 'text', agent: 'pipeline', text: 'Waiting for the 5-hour limit: 90% used' },
      { type: 'tool', agent: 'implementer', name: 'Read', summary: 'C:/repo/src/app/main.py', subagent: null },
      { type: 'phase', agent: 'pipeline' } as unknown as AgentEvent,
      { type: 'text', agent: 'implementer', text: '   ' },
    ]
    const steps = stepsOf(events, ['Grep uid_validity', 'TodoWrite'])
    expect(steps.map((s) => (s.kind === 'note' ? s.text : `${s.name}|${s.summary}`))).toEqual([
      'Waiting for the 5-hour limit: 90% used', 'Read|C:/repo/src/app/main.py', 'Grep|uid_validity', 'TodoWrite|',
    ])
  })

  it('shows the same step done several times in a row once, with a count', () => {
    const edit = { type: 'tool', agent: 'implementer', name: 'Edit', summary: 'a.py', subagent: null } as const
    const steps = stepsOf([edit, edit, edit, { ...edit, summary: 'b.py' }, edit], undefined)
    expect(steps.map((s) => s.count)).toEqual([3, 1, 1])
  })

  it('reads a tool call as a verb and a short target', () => {
    expect(toolStep({ name: 'Edit', summary: 'C:/Users/x/repo/src/app/db.py', subagent: null })).toMatchObject({
      verb: 'Edited', target: 'src/app/db.py',
    })
    expect(toolStep({ name: 'mcp__github__get_issue', summary: '#4', subagent: null }).verb).toBe('get_issue')
  })
})
