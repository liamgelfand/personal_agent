// What a running task is doing, step by step, on its card: the phase, the step it is on now,
// and the steps before it (all of them when expanded), live as they happen.
import { LoaderCircle, MessageSquare } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { api } from '../api'
import { useApp } from '../store'
import { stepsOf, toolStep, type Step } from '../steps'
import type { Task } from '../types'

const PHASES: Partial<Record<Task['status'], string>> = {
  queued: 'Queued',
  implementing: 'Implementing',
  reviewing: 'Reviewing',
  fixing: 'Fixing review findings',
}
const RECENT = 4 // steps shown while collapsed

// Tasks whose earlier events were fetched: the socket only brings events from page load on.
const loaded = new Set<string>()

function StepRow({ step, now }: { step: Step; now?: boolean }) {
  if (step.kind === 'note') {
    const line = step.text.split('\n')[0]
    return (
      <li className={`activity-step note ${now ? 'now' : ''}`} title={step.text}>
        <MessageSquare size={12} />
        <span className="ellipsis">{line}</span>
        {step.count > 1 && <span className="repeat">×{step.count}</span>}
      </li>
    )
  }
  const { Icon, verb, target } = toolStep(step)
  return (
    <li className={`activity-step ${now ? 'now' : ''}`} title={step.summary}>
      <Icon size={12} />
      <span className="verb">{verb}</span>
      {target && <span className="target ellipsis">{target}</span>}
      {step.count > 1 && <span className="repeat">×{step.count}</span>}
    </li>
  )
}

export function TaskActivity({ task }: { task: Task }) {
  const events = useApp((s) => s.taskEvents[task.id])
  const review = useApp((s) => s.reviews[`${task.repo}@${task.id}`])
  const [open, setOpen] = useState(false)
  const list = useRef<HTMLOListElement>(null)

  useEffect(() => {
    if (loaded.has(task.id)) return
    loaded.add(task.id)
    api.task(task.id)
      .then((t) => useApp.setState((s) => ({ taskEvents: { ...s.taskEvents, [task.id]: t.events } })))
      .catch(() => loaded.delete(task.id))
  }, [task.id])

  const steps = stepsOf(events, task.status === 'reviewing' && review?.running ? review.progress : undefined)
  const shown = open ? steps : steps.slice(-RECENT)
  const taken = steps.reduce((n, step) => n + step.count, 0)

  useEffect(() => {
    if (open && list.current) list.current.scrollTop = list.current.scrollHeight // follow the newest step
  }, [open, steps.length])

  return (
    <div className="task-activity">
      <div className="activity-phase">
        <LoaderCircle size={12} className="spin" />
        <span>{PHASES[task.status] ?? task.status}</span>
        {taken > 0 && <span className="faint">· step {taken}</span>}
      </div>
      {shown.length > 0 && (
        <ol ref={list} className={`activity-steps ${open ? 'open' : ''}`}>
          {shown.map((step, i) => <StepRow key={steps.length - shown.length + i} step={step} now={i === shown.length - 1} />)}
        </ol>
      )}
      {steps.length > RECENT && (
        <button className="text-btn small" onClick={() => setOpen(!open)}>
          {open ? 'Show recent steps' : `Show all ${taken} steps`}
        </button>
      )}
    </div>
  )
}
