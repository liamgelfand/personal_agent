// Web links in the app. It runs as a browser app window, so following a link there would replace the
// app; web links open in the default browser instead (see /api/open-url).
import type { MouseEvent } from 'react'
import { api } from './api'

export function isWebUrl(href: string) {
  try {
    return ['http:', 'https:'].includes(new URL(href).protocol)
  } catch {
    return false // relative links and the like: nothing sensible to open
  }
}

// Only the app window on the server's own computer needs the server's help. Anywhere else (a phone
// over remote access) the plain target=_blank link works, and a window.open after an async round
// trip would be blocked as a pop-up.
const ON_THIS_COMPUTER = ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname)

// Click handler for a web link: open it in the default browser instead of the app window.
export function openExternal(e: MouseEvent, url: string) {
  if (!ON_THIS_COMPUTER) return
  e.preventDefault()
  openUrl(url)
}

// For a link only known after a request: away from this computer, a tab must be opened during the
// click itself or the browser blocks it as a pop-up, so open a blank one now and point it at the link later.
export function reserveTab(): Window | null {
  return ON_THIS_COMPUTER ? null : window.open('', '_blank')
}

// Open a web link from code, in the default browser where possible (or in a tab from reserveTab).
export function openUrl(url: string, tab: Window | null = null) {
  if (tab) {
    tab.opener = null
    tab.location.href = url
  } else if (!ON_THIS_COMPUTER) {
    window.open(url, '_blank', 'noopener,noreferrer')
  } else {
    api.openUrl(url).catch(() => window.open(url, '_blank', 'noopener,noreferrer'))
  }
}
