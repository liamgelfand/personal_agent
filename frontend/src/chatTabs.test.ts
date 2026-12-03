import { describe, expect, it } from 'vitest'
import { addChatTab, closeChatTab, cycleChatTab, pruneChatTabs, removeChatTabs } from './chatTabs'

describe('chat tabs', () => {
  it('adds a tab once', () => {
    expect(addChatTab(['a'], 'b')).toEqual(['a', 'b'])
    expect(addChatTab(['a', 'b'], 'a')).toEqual(['a', 'b'])
  })

  it('closing the active tab picks the right neighbour, else the left, else nothing', () => {
    expect(closeChatTab({ ids: ['a', 'b', 'c'], active: 'b' }, 'b')).toEqual({ ids: ['a', 'c'], active: 'c' })
    expect(closeChatTab({ ids: ['a', 'b', 'c'], active: 'c' }, 'c')).toEqual({ ids: ['a', 'b'], active: 'b' })
    expect(closeChatTab({ ids: ['a'], active: 'a' }, 'a')).toEqual({ ids: [], active: null })
    expect(closeChatTab({ ids: ['a', 'b'], active: 'a' }, 'b')).toEqual({ ids: ['a'], active: 'a' })
    expect(closeChatTab({ ids: ['a'], active: 'a' }, 'x')).toEqual({ ids: ['a'], active: 'a' })
  })

  it('cycles round in both directions', () => {
    expect(cycleChatTab({ ids: ['a', 'b', 'c'], active: 'c' }, 1)).toBe('a')
    expect(cycleChatTab({ ids: ['a', 'b', 'c'], active: 'a' }, -1)).toBe('c')
    expect(cycleChatTab({ ids: ['a', 'b'], active: null }, 1)).toBe('a')
    expect(cycleChatTab({ ids: [], active: null }, 1)).toBeNull()
  })

  it('cleans saved tab lists', () => {
    expect(pruneChatTabs(['a', 'gone', 'b', 'a', 3], new Set(['a', 'b']))).toEqual(['a', 'b'])
    expect(pruneChatTabs(['a', 'b', 'a', null])).toEqual(['a', 'b'])
    expect(pruneChatTabs('junk', new Set(['a']))).toEqual([])
  })

  it('hands the active tab to a surviving neighbour when tabs are deleted elsewhere', () => {
    expect(removeChatTabs({ ids: ['a', 'b', 'c', 'd'], active: 'b' }, ['b', 'c'])).toEqual({ ids: ['a', 'd'], active: 'd' })
    expect(removeChatTabs({ ids: ['a', 'b'], active: 'a' }, ['a', 'b'])).toEqual({ ids: [], active: null })
    expect(removeChatTabs({ ids: ['a', 'b'], active: 'a' }, [])).toEqual({ ids: ['a', 'b'], active: 'a' })
  })
})
