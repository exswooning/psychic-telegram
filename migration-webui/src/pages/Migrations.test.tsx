import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor, fireEvent, within } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import Migrations from './Migrations'

const navigate = vi.hoisted(() => vi.fn())
vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom')
  return { ...actual, useNavigate: () => navigate }
})

const fetchMigrations = vi.fn()
const fetchAllDomains = vi.fn()
const linkDomains = vi.fn()
vi.mock('@/api/controlPlane', () => ({
  fetchMigrations: (...a: unknown[]) => fetchMigrations(...a),
  fetchAllDomains: (...a: unknown[]) => fetchAllDomains(...a),
  linkDomains: (...a: unknown[]) => linkDomains(...a),
}))

/**
 * The rule this page exists to respect: counts, never one percentage.
 * DONE / RUNNING / FAILED / PENDING coexist in every real batch, and
 * averaging them is what makes a half-failed run look half-done -- the one
 * reading that stops anybody investigating.
 */
const row = (over = {}) => ({
  accountId: 7,
  accountName: 'Rohit',
  sourceDomain: 'source.example.com',
  targetDomain: 'target.example.com',
  running: true,
  jobs: ['migrate'],
  progress: { users: 201, done: 19, running: 9, failed: 2, pending: 171,
              items: 149965, itemsFailed: 1 },
  ...over,
})

const show = (migrations: unknown[], extra = {}) => {
  fetchMigrations.mockResolvedValue({
    migrations, maxConcurrent: 2, activeTotal: 1, ...extra,
  })
  render(<MemoryRouter><Migrations /></MemoryRouter>)
}

describe('Migrations', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    fetchAllDomains.mockResolvedValue({ superadmin: true, domains: [
      { accountId: 66, accountEmail: 'a@x', side: 'source',
        domain: 'source.rohit.com', adminEmail: 'i@source.rohit.com',
        hasKey: true, clientId: '1' },
      { accountId: 66, accountEmail: 'a@x', side: 'target',
        domain: 'target.rohit.com', adminEmail: 'i@target.rohit.com',
        hasKey: true, clientId: '2' },
      { accountId: 68, accountEmail: 'b@x', side: 'target',
        domain: 'target.saraf.com', adminEmail: 'i@target.saraf.com',
        hasKey: false, clientId: '' },
    ] })
    linkDomains.mockResolvedValue({ ok: true, detail: 'source.rohit.com -> target.rohit.com' })
  })

  it('leaves out an account with no pair, puts the running one first, and says "1 person"', async () => {
    show([row({ accountId: 1, sourceDomain: '', targetDomain: '', running: false, jobs: [] }),
          row({ accountId: 2, running: false, jobs: [], progress: { users: 2, done: 1, running: 0, failed: 0, pending: 1, items: 9, itemsFailed: 0 } }),
          row({ accountId: 3 })])
    await screen.findByTestId('migration-3')
    expect(screen.queryByTestId('migration-1')).toBeNull()
    const ids = screen.getAllByTestId(/^migration-\d$/).map((e) => e.getAttribute('data-testid'))
    expect(ids).toEqual(['migration-3', 'migration-2'])
    expect(screen.getByText('1 migrated')).toBeInTheDocument()
  })

  it('keeps a migration that was opened but never set up findable, and opens the setup on it', async () => {
    const assign = vi.fn()
    vi.stubGlobal('location', { assign })
    try {
      show([row({ accountId: 1, accountName: 'Admin login', ownerId: null, sourceDomain: '', targetDomain: '' }),
            row({ accountId: 20, accountName: 'Client B', ownerId: 1, sourceDomain: '', targetDomain: '' }),
            row({ accountId: 3, ownerId: 1 })])
      const list = await screen.findByTestId('not-set-up')
      expect(within(list).getAllByRole('button').map((b) => b.textContent)).toEqual(['Client B'])
      fireEvent.click(within(list).getByRole('button', { name: 'Client B' }))
      expect(sessionStorage.getItem('bitport.migration')).toBe('20')
      expect(assign).toHaveBeenCalledWith('/app/start?account=20')
    } finally { vi.unstubAllGlobals(); sessionStorage.clear() }
  })

  it('shows the tenant pair as source -> target', async () => {
    show([row()])
    await waitFor(() => expect(screen.getByTestId('migration-7')).toBeTruthy())
    const card = screen.getByTestId('migration-7')
    expect(card).toHaveTextContent('source.example.com')
    expect(card).toHaveTextContent('target.example.com')
  })

  it('reports every state separately, never averaged', async () => {
    show([row()])
    await waitFor(() => expect(screen.getByTestId('migration-7')).toBeTruthy())
    const card = screen.getByTestId('migration-7')
    expect(card).toHaveTextContent('19 migrated')
    expect(card).toHaveTextContent('9 being migrated')
    expect(card).toHaveTextContent('171 waiting')
    expect(card).toHaveTextContent('2 not finished')
  })

  it('counts users against the real total, not the finished ones', async () => {
    show([row()])
    await waitFor(() => expect(screen.getByTestId('users-7')).toBeTruthy())
    expect(screen.getByTestId('users-7')).toHaveTextContent('19 of 201 people')
  })

  it('surfaces failed items rather than only the successful count', async () => {
    show([row()])
    await waitFor(() => expect(screen.getByTestId('items-7')).toBeTruthy())
    // Asserted on the values, not on one contiguous string: the count and
    // its label are separate elements so the count can carry the visual
    // weight, and an assertion spanning both breaks on styling rather than
    // on behaviour.
    const items = screen.getByTestId('items-7')
    expect(items).toHaveTextContent('149,965')
    expect(items).toHaveTextContent('items migrated')
    expect(items).toHaveTextContent('1 failed')
  })

  it('gives the item count more weight than the user chips', async () => {
    // Users are the wrong unit to watch: one takes hours, so those chips sit
    // still for a whole afternoon while hundreds of thousands of items move.
    // Live, this row read 17 users done across two days beside 457,385 items
    // migrated -- with the moving number in muted caption text at the far
    // right, a working migration was reported as making no progress.
    show([row()])
    await waitFor(() => expect(screen.getByTestId('items-7')).toBeTruthy())
    const count = screen.getByTestId('items-7').firstElementChild as HTMLElement
    expect(count.textContent).toBe('149,965')
    expect(Number.parseInt(getComputedStyle(count).fontWeight, 10)).toBeGreaterThanOrEqual(600)
  })

  // "idle" was the word for a finished migration and for one that stopped halfway, both with a "Migrate..." button.
  it('says whether a migration that is not running stopped or finished', async () => {
    show([row({ running: false, jobs: [], accountName: 'Everest Foods' }), row({ accountId: 8, running: false, jobs: [], approvedAt: '2026-12-25T00:00:00Z' })])
    expect(await screen.findByTestId('state-7')).toHaveTextContent('Stopped, 182 people left')
    expect(screen.getByTestId('migrate-7')).toHaveTextContent('Carry on…')
    expect(screen.getByText('Everest Foods')).toBeInTheDocument()
    expect(screen.getByTestId('state-8')).toHaveTextContent('Finished')
    expect(screen.queryByTestId('migrate-8')).toBeNull()
  })

  // Finished clients stood among the running ones with "18 not finished" and no date, so past work could not be found (28 Dec 2026).
  it('keeps past clients apart, with when they ran and until when Bitport can still get in', async () => {
    const done = { running: false, jobs: [], approvedAt: '2026-12-24T10:00:00Z', firstRunAt: '2026-10-27T10:00:00Z', lastRunAt: '2026-12-20T10:00:00Z' }
    show([row(), row({ accountId: 2, accountName: 'Gorkha', ...done, accessEndsAt: '2027-01-23T10:00:00Z' }),
          row({ accountId: 3, ...done, approvedAt: '2026-12-25T10:00:00Z', accessRemovedAt: '2026-12-26T10:00:00Z' }),
          row({ accountId: 4, ...done, running: true, jobs: ['migrate'] })])
    const past = await screen.findByTestId('past-clients')
    expect(within(past).getAllByTestId(/^migration-/).map((e) => e.getAttribute('data-testid'))).toEqual(['migration-3', 'migration-2'])
    const gorkha = within(past).getByTestId('migration-2')
    expect(gorkha).toHaveTextContent(/Ran .*2026 to .*2026 · 19 of 201 people · 149,965 items migrated/)
    expect(gorkha).toHaveTextContent(/Approved on .*2026.*keeps its access until .*2027/)
    expect(gorkha).not.toHaveTextContent('not finished')
    expect(within(past).getByTestId('migration-3')).toHaveTextContent(/access was removed on .*2026/)
    expect(screen.getByRole('heading', { name: 'Current clients' })).toBeInTheDocument()
    expect(within(past).queryByTestId('migration-4')).toBeNull()            // something runs on it: current
    fireEvent.click(within(gorkha).getByRole('button', { name: 'Report' }))
    expect(navigate.mock.calls).toEqual([['/report?account=2']])            // the card under the button stays out of it
    fireEvent.click(within(gorkha).getByRole('button', { name: 'History and access' }))
    expect(navigate).toHaveBeenLastCalledWith('/migrations/2?tab=history')
  })

  it('opens the history of every client from the top', async () => {
    show([row()])
    fireEvent.click(await screen.findByRole('button', { name: 'History' }))
    expect(navigate).toHaveBeenCalledWith('/history')
    expect(screen.queryByTestId('past-clients')).toBeNull()
  })

  it('says when the concurrency cap is full, and why', async () => {
    /* Oversubscribing stalls both runs rather than slowing them -- every
       worker costs real memory. */
    show([row()], { maxConcurrent: 2, activeTotal: 2 })
    await waitFor(() => expect(screen.getByTestId('at-capacity')).toBeTruthy())
    expect(screen.getByTestId('at-capacity')).toHaveTextContent('2 of 2 are running')
  })

  it('does not claim capacity trouble when there is room', async () => {
    show([row()], { maxConcurrent: 2, activeTotal: 1 })
    await waitFor(() => expect(screen.getByTestId('migration-7')).toBeTruthy())
    expect(screen.queryByTestId('at-capacity')).toBeNull()
  })

  it('explains an empty list instead of showing a blank page', async () => {
    show([])
    await waitFor(() => expect(screen.getByTestId('no-migrations')).toBeTruthy())
    expect(screen.getByTestId('no-migrations')).toHaveTextContent('Press New migration')
  })

  it('starts a new migration in its own dialog, not by pairing over the one being viewed', async () => {
    const Where = () => <div data-testid="where">{useLocation().search}</div>
    fetchMigrations.mockResolvedValue({ migrations: [row()], maxConcurrent: 2, activeTotal: 1 })
    render(<MemoryRouter><Migrations /><Where /></MemoryRouter>)
    fireEvent.click(await screen.findByTestId('new-migration'))
    expect(screen.getByTestId('where')).toHaveTextContent('?new=1')
    expect(screen.queryByTestId('link-connect')).toBeNull()
  })

  it('handles a pair set up on only one side', async () => {
    /* Half-configured is a real state -- source done, target not yet. */
    show([row({ targetDomain: '' })])
    await waitFor(() => expect(screen.getByTestId('migration-7')).toBeTruthy())
    expect(screen.getByTestId('migration-7')).toHaveTextContent('source.example.com')
  })
})


describe('connecting two set-up domains', () => {
  const open = async () => {
    fetchMigrations.mockResolvedValue({ migrations: [], maxConcurrent: 2, activeTotal: 0 })
    render(<MemoryRouter initialEntries={['/migrations?link=1']}><Migrations /></MemoryRouter>)
    await screen.findByTestId('link-connect')
  }

  it('offers a picker of already-set-up domains, key-bearing only', async () => {
    await open()
    await waitFor(() => expect(fetchAllDomains).toHaveBeenCalled())
    // the keyless target.saraf.com must not be selectable
    // native select: the keyless target.saraf.com is not among the options
    const src = screen.getByTestId('link-source') as HTMLSelectElement
    const values = Array.from(src.options).map((o) => o.textContent || '')
    expect(values.some((v) => v.includes('source.rohit.com'))).toBe(true)
    expect(values.some((v) => v.includes('target.saraf.com'))).toBe(false)
  })

  it('links the two chosen domains, reusing their keys', async () => {
    await open()
    await waitFor(() => expect(fetchAllDomains).toHaveBeenCalled())
    // pick source
    fireEvent.change(screen.getByTestId('link-source'), { target: { value: '66:source:' } })
    fireEvent.change(screen.getByTestId('link-target'), { target: { value: '66:target:' } })
    fireEvent.change(screen.getByTestId('link-reason'),
                     { target: { value: 'rehearsal into the new tenant' } })
    fireEvent.click(screen.getByTestId('link-connect'))
    await waitFor(() => expect(linkDomains).toHaveBeenCalledWith(
      'rehearsal into the new tenant',
      { accountId: 66, side: 'source', supersededId: undefined },
      { accountId: 66, side: 'target', supersededId: undefined }))
  })

  it('will not connect without a reason', async () => {
    await open()
    await waitFor(() => expect(fetchAllDomains).toHaveBeenCalled())
    fireEvent.change(screen.getByTestId('link-source'), { target: { value: '66:source:' } })
    fireEvent.change(screen.getByTestId('link-target'), { target: { value: '66:target:' } })
    expect(screen.getByTestId('link-connect')).toBeDisabled()
  })

  it('surfaces a link failure instead of silently closing', async () => {
    linkDomains.mockResolvedValue({ ok: false, detail: 'source has no key on file' })
    await open()
    await waitFor(() => expect(fetchAllDomains).toHaveBeenCalled())
    fireEvent.change(screen.getByTestId('link-source'), { target: { value: '66:source:' } })
    fireEvent.change(screen.getByTestId('link-target'), { target: { value: '66:target:' } })
    fireEvent.change(screen.getByTestId('link-reason'),
                     { target: { value: 'trying this out' } })
    fireEvent.click(screen.getByTestId('link-connect'))
    expect(await screen.findByTestId('link-error')).toHaveTextContent('no key on file')
  })
})


describe('the picker offers overwritten domains too', () => {
  /* 009_superseded_configs.sql keeps an evicted domain so it "can be seen
     (and later re-linked)" -- the picker filtered exactly that out, so a
     pair whose source had since been replaced could not be expressed at
     all and the domain read as gone. It is selectable, marked, and carries
     its row id: (accountId, side) names the slot's CURRENT holder, so
     without the id this option would link whatever replaced it. */
  it('offers a superseded domain, marked, and links it by its own id', async () => {
    fetchAllDomains.mockResolvedValue({ superadmin: true, domains: [
      { accountId: 66, accountEmail: 'a@x', side: 'source',
        domain: 'source.rohit.com', adminEmail: 'i@source.rohit.com',
        hasKey: true, clientId: '1', superseded: false },
      { accountId: 68, accountEmail: 'b@x', side: 'source',
        domain: 'gone.saraf.com', adminEmail: 'i@gone.saraf.com',
        hasKey: true, clientId: '9', superseded: true, supersededId: 5,
        replacedBy: 'now.saraf.com' },
    ] })
    fetchMigrations.mockResolvedValue({ migrations: [], maxConcurrent: 2, activeTotal: 0 })
    render(<MemoryRouter initialEntries={['/migrations?link=1']}><Migrations /></MemoryRouter>)
    await screen.findByTestId('link-connect')
    await waitFor(() => expect(fetchAllDomains).toHaveBeenCalled())
    const src = screen.getByTestId('link-source') as HTMLSelectElement
    const texts = Array.from(src.options).map((o) => o.textContent || '')
    expect(texts.some((t) => t.includes('source.rohit.com'))).toBe(true)
    expect(texts.some((t) => t.includes('gone.saraf.com')
                             && t.includes('(replaced)'))).toBe(true)

    // And picking it sends the row id, not just the slot it was evicted from.
    fireEvent.change(src, { target: { value: '68:source:5' } })
    fireEvent.change(screen.getByTestId('link-target'),
                     { target: { value: '66:source:' } })
    fireEvent.change(screen.getByTestId('link-reason'),
                     { target: { value: 'put the replaced domain back' } })
    fireEvent.click(screen.getByTestId('link-connect'))
    await waitFor(() => expect(linkDomains).toHaveBeenCalledWith(
      'put the replaced domain back',
      { accountId: 68, side: 'source', supersededId: 5 },
      { accountId: 66, side: 'source', supersededId: undefined }))
  })
})


describe('Migrate, from the list', () => {
  beforeEach(() => { vi.clearAllMocks(); fetchAllDomains.mockResolvedValue({ superadmin: false, domains: [] }) })

  it('opens the pair straight at "who to migrate", without opening the row first', async () => {
    show([row({ running: false, jobs: [] })])
    fireEvent.click(await screen.findByTestId('migrate-7'))
    expect(navigate).toHaveBeenCalledTimes(1)
    expect(navigate).toHaveBeenCalledWith('/migrations/7?run=full')
  })

  it('is not offered while that pair is already running', async () => {
    show([row()])
    expect(await screen.findByTestId('migrate-7')).toBeDisabled()
  })
})
