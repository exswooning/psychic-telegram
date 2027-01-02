import { describe, it, expect } from 'vitest'
import { plainRunDetail, runWords } from './runDetail'

describe('a finished run reads as a sentence', () => {
  const repair = JSON.stringify({
    user: 'finance@s.example', services: ['drive', 'gmail', 'calendar'], state: 'NEEDS_ATTENTION',
    repairs: { directory: { candidates: 0, changed: 0, errors: [] }, drive: { candidates: 2, changed: 2, errors: ['x'] } },
  })

  it('turns a repair summary into who, state, scope and what changed', () => {
    expect(plainRunDetail(repair)).toBe('finance@s.example · needs attention · 3 services · 2 fixed, 1 error')
  })
  it('reads who and how it ended from one that was stored cut short', () => {
    expect(plainRunDetail(repair.slice(0, 110))).toBe('finance@s.example · needs attention')
  })
  it('names a run in words, and keeps the name of a kind that has none', () => {
    expect(['migrate', 'delta', 'user-tally', 'trim-filler'].map(runWords)).toEqual(['Migration', 'Catch-up', 'Count', 'trim-filler'])
  })
  it('leaves ordinary text, empty values and unfamiliar JSON alone', () => {
    expect(plainRunDetail('exit 0')).toBe('exit 0')
    expect(plainRunDetail(null)).toBe('')
    expect(plainRunDetail('{"foo": 1}')).toBe('{"foo": 1}')
    expect(plainRunDetail('{not json')).toBe('{not json')
  })
})
