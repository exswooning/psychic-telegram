import { describe, expect, it } from 'vitest'
import { labelFor } from './accountLabel'

const acct = (o: object) => ({ id: 1, email: 'migration-2-4c22631c@migrations.bitport.local', ...o })

describe('labelFor', () => {
  it('names a set-up pair by its domains', () => {
    const a = acct({ source_domain: 'a.x.com', target_domain: 'b.x.com' })
    expect(labelFor(a, [a])).toBe('a.x.com → b.x.com')
  })
  it('names an account whose setup has not run by its own name, not its machine-made login', () => {
    const a = acct({ name: 'a.x.com → b.x.com' })
    expect(labelFor(a, [a])).toBe('a.x.com → b.x.com (not set up yet)')
  })
  it('never calls a client by the name of the operator whose login holds it', () => {
    const a = acct({ name: 'Administrator', is_superadmin: 1, source_domain: 'a.x.com', target_domain: 'b.x.com' })
    expect(labelFor(a, [a])).toBe('a.x.com → b.x.com')
  })
  it('falls back to the login only when there is no name', () => {
    const a = acct({ name: '' })
    expect(labelFor(a, [a])).toBe(a.email)
    const b = acct({ name: a.email })
    expect(labelFor(b, [b])).toBe(b.email)
  })
  it('tells two migrations of one pair apart by a name, or a number, never by a machine-made login', () => {
    const pair = { source_domain: 'a.x.com', target_domain: 'b.x.com' }
    const main = acct({ id: 5, ...pair }), test = acct({ id: 12, name: 'Without an admin', ...pair })
    expect([main, test].map((a) => labelFor(a, [main, test]))).toEqual(['a.x.com → b.x.com', 'Without an admin (a.x.com → b.x.com)'])
    const twin = acct({ id: 6, ...pair })
    expect(labelFor(main, [main, twin])).toBe('a.x.com → b.x.com (number 5)')
  })
})
