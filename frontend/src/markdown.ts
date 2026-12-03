// How agent output renders as markdown: links go through ExternalLink.
import type { Components } from 'react-markdown'
import { ExternalLink } from './components/ExternalLink'

export const markdownComponents: Components = { a: ExternalLink }
