import { describe, expect, it } from 'vitest'
import { addComment, formatComments, pruneComments } from './diffComments'

describe('diff comments', () => {
  it('keeps comments in file and line order, trimmed', () => {
    let list = addComment([], { path: 'b.py', line: 3, code: '  x = 1  ', text: ' rename x ' })
    list = addComment(list, { path: 'a.py', line: 9, code: 'y()', text: 'why?' })
    list = addComment(list, { path: 'b.py', line: 1, code: '', text: 'add a docstring' })
    expect(list.map((c) => `${c.path}:${c.line}`)).toEqual(['a.py:9', 'b.py:1', 'b.py:3'])
    expect(list[2]).toEqual({ path: 'b.py', line: 3, code: 'x = 1', text: 'rename x' })
  })

  it('formats one message for the agent, quoting the code safely', () => {
    const message = formatComments([
      { path: 'a.py', line: 9, code: 'print(`x`)', text: 'use logging' },
      { path: 'b.py', line: 1, code: '', text: 'add a docstring' },
    ])
    expect(message).toBe(
      "Review comments on the changes. Address each one:\n\n- a.py:9 `print('x')`: use logging\n- b.py:1: add a docstring",
    )
  })

  it('drops malformed saved comments', () => {
    const saved = {
      'r': [{ path: 'a.py', line: 1, code: '', text: 'ok' }, { path: 'a.py', line: 'x', text: 'bad' }, null],
      'r@t': 'junk',
    }
    expect(pruneComments(saved)).toEqual({ r: [{ path: 'a.py', line: 1, code: '', text: 'ok' }] })
    expect(pruneComments(null)).toEqual({})
  })
})
