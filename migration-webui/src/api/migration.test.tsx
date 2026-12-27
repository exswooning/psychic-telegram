import { act, render } from '@testing-library/react'
import { MemoryRouter, NavigateFunction, useNavigate } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { CHANGED, chooseMigration, chosenMigration, installMigrationHeader, switchMigration, useAddressMigration } from './migration'

/* Live, 27 Dec 2026: two tabs on two clients reloaded each other without end, and People, opened from one client's page,
   showed another's. Each tab keeps its own migration, and the address decides which. */
const KEY = 'bitport.migration'
let shared: Map<string, string>
const fetched = window.fetch

describe('which migration this tab is on', () => {
  beforeEach(() => {
    shared = new Map()
    // This Node shadows jsdom's localStorage with an undefined one.
    vi.stubGlobal('localStorage', { getItem: (k: string) => shared.get(k) ?? null, setItem: (k: string, v: string) => { shared.set(k, v) } })
    sessionStorage.clear()
  })
  afterEach(() => { vi.unstubAllGlobals(); window.fetch = fetched; window.history.replaceState({}, '', '/') })

  it('is its own: another tab choosing a client does not move it, and a new tab starts on the last one chosen', () => {
    expect(chosenMigration()).toBe('')
    chooseMigration(13)
    shared.set(KEY, '11')
    expect(chosenMigration()).toBe('13')
    sessionStorage.clear()
    expect(chosenMigration()).toBe('11')
    chooseMigration(null)
    shared.set(KEY, '11')
    expect(chosenMigration()).toBe('')
  })

  it.each([['/app/migrations/13?account=11', '13'], ['/app/users?account=13', '13'], ['/app/users', '11']])(
    'at %s every request names %s, from the first one, whatever another tab does', async (address, id) => {
      shared.set(KEY, '11')
      window.history.replaceState({}, '', address)
      const sent = vi.fn((_: RequestInfo | URL, init?: RequestInit) => Promise.resolve(new Response(new Headers(init?.headers).get('X-Bitport-Migration'))))
      window.fetch = sent as typeof fetch
      installMigrationHeader()
      expect(await (await window.fetch('/api/status')).text()).toBe(id)
      shared.set(KEY, '7')
      window.dispatchEvent(new StorageEvent('storage', { key: KEY, newValue: '7' }))
      expect(await (await window.fetch('/api/status')).text()).toBe(id)
    })

  it('moves to the client whose page is opened, from a fresh load, and stays put on every other navigation', () => {
    const replace = vi.fn()
    let go: NavigateFunction = () => {}
    const Page = () => { useAddressMigration(); go = useNavigate(); return null }
    chooseMigration(11)
    render(<MemoryRouter initialEntries={['/migrations?account=11']}><Page /></MemoryRouter>)
    vi.stubGlobal('location', { href: 'http://box/app/migrations/13', replace })
    act(() => go('/users'))
    act(() => go('/users?account=11'))
    expect(replace).not.toHaveBeenCalled()
    act(() => go('/migrations/13'))
    expect(chosenMigration()).toBe('13')
    expect(replace).toHaveBeenCalledWith('http://box/app/migrations/13?account=13')
    act(() => go('/migrations/13?tab=checks'))
    expect(replace).toHaveBeenCalledTimes(1)
  })

  it('does not reload for a move the page itself made (the wizard opening a new migration), only for an address', () => {
    const replace = vi.fn()
    let go: NavigateFunction = () => {}
    const Page = () => { useAddressMigration(); go = useNavigate(); return null }
    render(<MemoryRouter initialEntries={['/wizard?account=3']}><Page /></MemoryRouter>)
    vi.stubGlobal('location', { href: 'http://box/app/wizard?account=3', replace })
    const heard = vi.fn()
    window.addEventListener(CHANGED, heard)
    act(() => { chooseMigration(9); go('/wizard?account=9', { replace: true }) })
    window.removeEventListener(CHANGED, heard)
    expect(heard).toHaveBeenCalledTimes(1)
    expect(replace).not.toHaveBeenCalled()
  })

  it.each([
    ['http://box/app/migrations/13?tab=checks&account=13', 11, 'http://box/app/migrations/11?tab=checks&account=11'],
    ['http://box/app/users', 11, 'http://box/app/users?account=11'],
    ['http://box/app/migrations/13?account=13', null, 'http://box/app/migrations'],
  ])('picking another one keeps the page: %s, then %s', (href, id, to) => {
    const replace = vi.fn()
    vi.stubGlobal('location', { href, replace })
    switchMigration(id)
    expect(replace).toHaveBeenCalledWith(to)
    expect(chosenMigration()).toBe(id ? String(id) : '')
  })
})
