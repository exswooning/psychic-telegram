/**
 * Which migration this tab is working on.
 *
 * A login can own several migrations, each its own account on the server (its own keys, ledger and jobs). Every request
 * names the chosen one in X-Bitport-Migration; both servers honour it only for a migration this login may open, and
 * otherwise answer about the login's own. Empty means "the login's own".
 *
 * One choice, kept by each tab, and the address leads: /migrations/13 or ?account=13 puts the tab on 13. It used to be shared
 * by every tab, beside a second one for the account being "viewed", so two tabs on two clients reloaded each other without
 * end (23 times each in 14 seconds), and People, opened from one client's page, showed another's (27 Dec 2026).
 */
import { useEffect, useRef } from 'react'
import { useLocation } from 'react-router-dom'

const KEY = 'bitport.migration'
export const CHANGED = 'bitport:migration-changed'
// This tab's own, then the last one chosen in any tab, where a new tab starts.
const stores = [() => sessionStorage, () => localStorage]

export const chosenMigration = (): string => {
  for (const store of stores) {
    try { const v = store().getItem(KEY); if (v !== null) return v } catch { /* storage blocked */ }
  }
  return ''
}

export const chooseMigration = (id: number | null): void => {
  for (const store of stores) {
    try { store().setItem(KEY, id == null ? '' : String(id)) } catch { /* blocked: requests stay on the login's own */ }
  }
  // The header names the migration in hand; the wizard switching it must not leave
  // that showing the previous one (live: gorkhatweed above an s. -> t. setup).
  window.dispatchEvent(new Event(CHANGED))
}

/** The migration an address is about, if it names one. */
export const inAddress = (path: string, search: string): number | null =>
  Number(/\/migrations\/(\d+)/.exec(path)?.[1] ?? new URLSearchParams(search).get('account')) || null

/** Another migration, on the same page, from a fresh load: most pages load their data once, on mount, so they kept showing the
 *  previous account's setup under the new name (Mission Control, Overview: 13-14 Dec 2026). */
export const switchMigration = (id: number | null): void => {
  chooseMigration(id)
  const to = new URL(window.location.href)
  to.pathname = to.pathname.replace(/\/migrations\/\d+/, id ? `/migrations/${id}` : '/migrations')
  if (id) to.searchParams.set('account', String(id)); else to.searchParams.delete('account')
  window.location.replace(to.href)
}

/** Opening an address about another migration moves the tab to it. The one the page loaded with is already chosen. */
export function useAddressMigration(): void {
  const { pathname, search } = useLocation()
  const named = inAddress(pathname, search)
  const last = useRef(named)
  useEffect(() => {
    if (named === last.current) return
    last.current = named
    if (named && String(named) !== chosenMigration()) switchMigration(named)
  }, [named])
}

/** One place for every request: client.ts, controlPlane.ts and pages that call fetch directly all go through window.fetch.
 *  The address's migration is chosen before the first of them, and pinned: another tab's choice never reaches this one. */
export function installMigrationHeader(): void {
  chooseMigration(inAddress(window.location.pathname, window.location.search) ?? (Number(chosenMigration()) || null))
  const original = window.fetch.bind(window)
  window.fetch = (input: RequestInfo | URL, init?: RequestInit) => {
    const id = chosenMigration()
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
    if (!id || !url.includes('/api/')) return original(input, init)
    const headers = new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined))
    headers.set('X-Bitport-Migration', id)
    return original(input, { ...init, headers })
  }
}
