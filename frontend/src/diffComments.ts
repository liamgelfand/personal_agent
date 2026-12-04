// Comments on lines of a diff, collected while reviewing and then sent to the agent in one message.
// Pure logic, free of imports so it is easy to test (diffComments.test.ts).

export type DiffComment = {
  path: string
  line: number // in the new version of the file
  code: string // that line's text when the comment was made, so the agent can find it if lines move
  text: string
}

const MAX_CODE = 160

// Adds a comment, keeping the list in file and line order.
export function addComment(comments: DiffComment[], comment: DiffComment): DiffComment[] {
  const code = comment.code.trim().slice(0, MAX_CODE)
  return [...comments, { ...comment, code, text: comment.text.trim() }].sort(
    (a, b) => a.path.localeCompare(b.path) || a.line - b.line,
  )
}

// The message that hands the comments to the agent.
export function formatComments(comments: DiffComment[]): string {
  const lines = comments.map((c) => `- ${c.path}:${c.line}${c.code ? ` \`${c.code.replace(/`/g, "'")}\`` : ''}: ${c.text}`)
  return `Review comments on the changes. Address each one:\n\n${lines.join('\n')}`
}

// Cleans comments loaded from storage: anything malformed is dropped.
export function pruneComments(saved: unknown): Record<string, DiffComment[]> {
  if (!saved || typeof saved !== 'object') return {}
  const valid = (c: unknown): c is DiffComment => {
    const x = c as DiffComment
    return !!x && typeof x.path === 'string' && Number.isInteger(x.line) && typeof x.text === 'string'
      && typeof x.code === 'string'
  }
  return Object.fromEntries(
    Object.entries(saved as Record<string, unknown>)
      .map(([key, list]) => [key, Array.isArray(list) ? list.filter(valid) : []] as const)
      .filter(([, list]) => list.length > 0),
  )
}
