import { ShieldCheck, X } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { api } from '../api'
import { useApp } from '../store'

// The kinds of agent actions that go ahead without asking ("Always allow" in an approval), and a way
// to take that back. Merging PRs, editing this app's access config and throwing away uncommitted
// work in a real checkout always ask, whatever is listed here.
export function PermissionsPanel() {
  const [open, setOpen] = useState(false)
  const rules = useApp((s) => s.approvalRules)
  const showError = useApp((s) => s.showError)
  const panel = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!open) return
    api.approvalRules().then((r) => useApp.setState({ approvalRules: r }), showError)
    const close = (e: MouseEvent) => !panel.current?.contains(e.target as Node) && setOpen(false)
    document.addEventListener('mousedown', close)
    return () => document.removeEventListener('mousedown', close)
  }, [open]) // eslint-disable-line react-hooks/exhaustive-deps

  const remove = (reason: string) =>
    api.deleteApprovalRule(reason).then((r) => useApp.setState({ approvalRules: r }), showError)

  return (
    <div className="popover-anchor" ref={panel}>
      <button
        className={`icon-btn ${open ? 'on' : ''}`}
        onClick={() => setOpen((v) => !v)}
        title="Agent permissions"
        aria-label="Agent permissions"
        aria-expanded={open}
      >
        <ShieldCheck size={15} />
      </button>
      {open && (
        <div className="popover" role="dialog" aria-label="Agent permissions">
          <h3>Agent permissions</h3>
          {!rules ? (
            <p className="faint">Loading</p>
          ) : rules.auto_approve ? (
            <p className="muted">
              <span className="mono">auto_approve</span> is on in config.yaml: agents commit, push, install and so on
              without asking.
            </p>
          ) : (
            <>
              <p className="muted">Agents do these without asking. Everything else that is risky asks first.</p>
              {rules.rules.length === 0 && <p className="faint small">Nothing yet. Use Always allow on an approval.</p>}
              {rules.rules.map((reason) => (
                <div key={reason} className="setting-row">
                  <span>{reason[0].toUpperCase() + reason.slice(1)}</span>
                  <button className="icon-btn" onClick={() => remove(reason)} aria-label={`Ask again before agents ${reason}`}>
                    <X size={13} />
                  </button>
                </div>
              ))}
            </>
          )}
          <p className="faint small">
            Merging PRs, editing this app's access config, and discarding uncommitted work outside a task always ask.
          </p>
        </div>
      )}
    </div>
  )
}
