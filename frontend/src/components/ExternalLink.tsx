// Links in agent output: web links open in the default browser (see links.ts); anything else is plain text.
import type { ComponentProps } from 'react'
import type { ExtraProps } from 'react-markdown'
import { isWebUrl, openExternal } from '../links'

export function ExternalLink({ href, title, children }: ComponentProps<'a'> & ExtraProps) {
  if (!href || !isWebUrl(href)) return <span>{children}</span>
  // Keep the real href, so hovering shows it and "Copy link" works.
  return (
    <a
      href={href}
      title={title}
      target="_blank"
      rel="noreferrer"
      onClick={(e) => openExternal(e, href)}
      onAuxClick={(e) => e.button === 1 && openExternal(e, href)}
    >
      {children}
    </a>
  )
}
