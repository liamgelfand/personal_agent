// Agent steps as the UI lists them: a tool call becomes an icon, a verb and what it acted on.
import {
  Check, CircleDot, FilePen, FileText, Globe, ListTodo, Play, Search, Terminal, Workflow,
} from 'lucide-react'
import type { LucideIcon } from 'lucide-react'
import type { AgentEvent } from './types'

export type ToolEvent = Extract<AgentEvent, { type: 'tool' }>

const TOOLS: Record<string, { verb: string; icon: LucideIcon }> = {
  Read: { verb: 'Read', icon: FileText },
  Edit: { verb: 'Edited', icon: FilePen },
  MultiEdit: { verb: 'Edited', icon: FilePen },
  Write: { verb: 'Wrote', icon: FilePen },
  NotebookEdit: { verb: 'Edited', icon: FilePen },
  Bash: { verb: 'Ran', icon: Terminal },
  Grep: { verb: 'Searched', icon: Search },
  Glob: { verb: 'Listed', icon: Search },
  WebSearch: { verb: 'Searched the web', icon: Globe },
  WebFetch: { verb: 'Fetched', icon: Globe },
  TodoWrite: { verb: 'Updated plan', icon: ListTodo },
  Agent: { verb: 'Delegated', icon: Workflow },
  Task: { verb: 'Delegated', icon: Workflow },
  StructuredOutput: { verb: 'Reported findings', icon: Check },
  mcp__workspace__start_task: { verb: 'Started task', icon: Play },
  mcp__workspace__list_tasks: { verb: 'Listed tasks', icon: ListTodo },
}

const PATH_TOOLS = new Set(['Read', 'Edit', 'MultiEdit', 'Write', 'NotebookEdit'])

// Absolute paths are long and repetitive; the last few segments identify the file.
export function shortPath(p: string) {
  const parts = p.split(/[\\/]/).filter(Boolean)
  return parts.length > 3 ? parts.slice(-3).join('/') : parts.join('/')
}

// How a tool call reads as a step: an icon, a verb ("Edited") and what it acted on.
export function toolStep(event: Pick<ToolEvent, 'name' | 'summary' | 'subagent'>) {
  const known = TOOLS[event.name]
  const Icon = known?.icon ?? CircleDot
  const verb = event.subagent ? `Delegated to ${event.subagent}` : (known?.verb ?? event.name.replace(/^mcp__\w+?__/, ''))
  const target = event.subagent ? event.summary : PATH_TOOLS.has(event.name) ? shortPath(event.summary) : event.summary
  return { Icon, verb, target }
}

// count: the same step done that many times in a row (e.g. several edits to one file), shown once.
export type Step = ({ kind: 'tool'; name: string; summary: string; subagent: string | null } | { kind: 'note'; text: string }) & {
  count: number
}

function sameStep(a: Step, b: Step) {
  return a.kind === 'tool' && b.kind === 'tool' ? a.name === b.name && a.summary === b.summary && a.subagent === b.subagent
    : a.kind === 'note' && b.kind === 'note' && a.text === b.text
}

export function stepsOf(events: AgentEvent[] | undefined, reviewProgress: string[] | undefined): Step[] {
  const steps: Step[] = []
  const add = (step: Step) => {
    const last = steps[steps.length - 1]
    if (last && sameStep(last, step)) last.count++
    else steps.push(step)
  }
  for (const e of events ?? []) {
    if (e.type === 'tool') add({ kind: 'tool', name: e.name, summary: e.summary, subagent: e.subagent, count: 1 })
    else if (e.type === 'text' && e.text.trim()) add({ kind: 'note', text: e.text.trim(), count: 1 })
  }
  // The reviewer's steps come as "Tool summary" while a review runs.
  for (const line of reviewProgress ?? []) {
    const space = line.indexOf(' ')
    const [name, summary] = space < 0 ? [line, ''] : [line.slice(0, space), line.slice(space + 1)]
    add({ kind: 'tool', name, summary, subagent: null, count: 1 })
  }
  return steps
}

