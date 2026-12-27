import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { Cutover, StatusView } from '@/api/controlPlane'

const { fetchStatus, fetchCutover, fetchMigrations } = vi.hoisted(() => ({ fetchStatus: vi.fn(), fetchCutover: vi.fn(), fetchMigrations: vi.fn() }))
vi.mock('@/api/controlPlane', () => ({ migrationOf: (m: { id: number }) => m.id,
  fetchStatus, fetchCutover, fetchMigrations, fetchMe: vi.fn().mockResolvedValue({ id: 7 }) }))
import WorkspaceHome from './WorkspaceHome'
import { needsYou, nextStep } from './WorkspaceHome.model'

const view = (over: Partial<StatusView> = {}): StatusView => ({
  generatedAt: '2026-12-27T10:00:00Z', source: 'old.example', target: 'new.example', headline: { state: 'on_track', text: 'The migration is under way.' },
  accounts: { total: 4, moved: 3, running: 0, secondPass: 0, waiting: 1 }, counts: { files: 10, folders: 1, emails: 5 }, stages: [], attention: [],
  activity: [], progress: [], accountList: [], check: { verdict: 'NOT_PARITY', asOf: '', users: 4, atParity: 2, accepted: 0, notChecked: [], left: [
    { kind: 'a', title: 'A person decides this', items: 2, accounts: ['asha'], who: 'Needs you' },
    { kind: 'b', title: 'Bitport is on it', items: 9, accounts: ['bikash'], who: 'Bitport repairs it' }] }, ...over })
const cut = { accountId: 7, switch: null, items: [{ key: 'x', title: 'Ask about signatures', status: 'action', detail: '' }, { key: 'y', title: 'Fine', status: 'ok', detail: '' }] } as Cutover

describe('workspace home', () => {
  beforeEach(() => { fetchStatus.mockReset().mockResolvedValue(view()); fetchCutover.mockReset().mockResolvedValue(cut) })
  it('lists only what needs a person', () => {
    expect(needsYou(view(), cut, 7).map((x) => x.title)).toEqual(['A person decides this', 'Ask about signatures'])
  })
  it('offers one next step for where the migration stands', () => {
    const at = (state: StatusView['headline']['state'], c: Cutover | null = null, left = view().check!.left) => {
      const v = view({ headline: { state, text: '' }, check: { ...view().check!, left } })
      return nextStep(v, needsYou(v, c, 7), 7).to
    }
    expect(at('empty')).toBe('/start')
    expect(at('approved', cut)).toBe('/report')
    expect(at('all_moved', null, [])).toBe('/migrations/7')
    // It opens where the first open item is: infinex's were all on the first tab while the button opened the checks.
    expect(at('on_track')).toBe('/migrations/7?tab=checks')
    expect(at('all_moved', cut, [])).toBe('/migrations/7')
    const approval = { accountId: 7, switch: null, items: [{ key: 'approval', title: 'Approval', status: 'action', detail: '' }] } as Cutover
    expect(at('all_moved', approval, [])).toBe('/report')
  })
  it('shows progress and the open items, not work Bitport does itself', async () => {
    render(<MemoryRouter><WorkspaceHome /></MemoryRouter>)
    expect(await screen.findByText('3 of 4 people migrated')).toBeInTheDocument()
    expect(await screen.findByText('Needs you (2)')).toBeInTheDocument()
    expect(screen.queryByText('Bitport is on it')).not.toBeInTheDocument()
  })
  // Approved clients read "0 of 45 people migrated", "2 being migrated now" and "Needs you (45)" under "the migration is complete".
  it('asks for nothing more once a migration is approved, and still says who had something left', async () => {
    fetchStatus.mockResolvedValue(view({ headline: { state: 'approved', text: 'Approved: the migration is complete.' }, attention: [{ user: 'asha', note: 'x' }],
      stages: [{ key: 'mail', title: 'Email', done: 1, total: 4, state: 'active', detail: '' }] }))
    render(<MemoryRouter><WorkspaceHome /></MemoryRouter>)
    expect(await screen.findByRole('heading', { name: '4 people' })).toBeInTheDocument()
    expect(screen.getByText(/^1 person had something left when it was approved/)).toBeInTheDocument()
    expect(screen.queryByRole('progressbar')).not.toBeInTheDocument()
    for (const gone of [/Needs you/, /Steps/, /migrated now/, /of 4 people migrated/]) expect(screen.queryByText(gone)).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open the final report' })).toHaveAttribute('href', '/report')
  })
  // The operator's own login has no migration, so its status answers 404: that was the first thing they saw, as a red error.
  describe('when nothing has run for this login', () => {
    const none = Object.assign(new Error('this migration has no ledger yet'), { status: 404 })
    const row = (accountId: number, over = {}) => ({ accountId, accountName: `m${accountId}`, sourceDomain: `old${accountId}.example`,
      targetDomain: `new${accountId}.example`, running: false, jobs: [], progress: { users: 3, done: 2 }, ...over })
    const open = (migrations: unknown[]) => {
      fetchStatus.mockRejectedValue(none); fetchMigrations.mockResolvedValue({ migrations })
      render(<MemoryRouter><WorkspaceHome /></MemoryRouter>)
    }
    it('lists the migrations to choose from, running first, then newest', async () => {
      open([row(3), row(11, { running: true }), row(13), row(14, { sourceDomain: '', targetDomain: '' })])
      expect(await screen.findByRole('heading', { name: 'Your migrations' })).toBeInTheDocument()
      expect(screen.getAllByText(/ to new\d+\.example/).map((e) => e.textContent)).toEqual(
        ['old11.example to new11.example', 'old13.example to new13.example', 'old3.example to new3.example'])
      expect(screen.getAllByText('2 of 3 people migrated')).toHaveLength(3)
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    })
    it('carries on setting up the one in hand rather than offering the others', async () => {
      open([row(7, { accountName: 'Client B', sourceDomain: '', targetDomain: '' }), row(3)])
      expect(await screen.findByRole('heading', { name: 'Client B' })).toBeInTheDocument()
      expect(screen.getByRole('link', { name: 'Carry on with the setup' })).toHaveAttribute('href', '/start')
      expect(screen.queryByText('old3.example to new3.example')).not.toBeInTheDocument()
    })
    it('welcomes a login that has none at all', async () => {
      open([])
      expect(await screen.findByRole('heading', { name: 'Welcome to Bitport' })).toBeInTheDocument()
      expect(screen.getByRole('link', { name: 'Start guided setup' })).toHaveAttribute('href', '/start')
    })
  })
  it('says so when the numbers cannot be read, rather than showing none', async () => {
    fetchStatus.mockRejectedValue(new Error('offline'))
    render(<MemoryRouter><WorkspaceHome /></MemoryRouter>)
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not open this migration: offline')
    expect(screen.queryByText(/people migrated/)).not.toBeInTheDocument()
  })
})
