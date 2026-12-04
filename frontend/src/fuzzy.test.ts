import { describe, expect, it } from 'vitest'
import { fuzzyFilter, fuzzyScore } from './fuzzy'

describe('fuzzy matching', () => {
  it('matches subsequences and rejects the rest', () => {
    expect(fuzzyScore('', 'src/app.ts')).toBe(0)
    expect(fuzzyScore('sapp', 'src/app.ts')).not.toBeNull()
    expect(fuzzyScore('xyz', 'src/app.ts')).toBeNull()
  })

  it('ranks a match in the file name above a scattered one', () => {
    const paths = ['src/components/ChatPanel.tsx', 'src/chat.py', 'docs/c-h-a-t.md']
    expect(fuzzyFilter('chat', paths, 10)[0]).toBe('src/chat.py')
  })

  it('prefers the start of the file name, then shorter paths', () => {
    expect(fuzzyFilter('store', ['src/frontend/restore.ts', 'src/store.ts'], 10)).toEqual([
      'src/store.ts',
      'src/frontend/restore.ts',
    ])
  })

  it('limits the results', () => {
    expect(fuzzyFilter('a', ['a1', 'a2', 'a3'], 2)).toHaveLength(2)
  })
})
