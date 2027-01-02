import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { Cutover, StatusView } from '@/api/controlPlane'

const { fetchStatus, fetchCutover, fetchMigrations, fetchConsent } = vi.hoisted(() => ({ fetchStatus: vi.fn(), fetchCutover: vi.fn(), fetchMigrations: vi.fn(), fetchConsent: vi.fn() }))
vi.mock('@/api/controlPlane', () => ({ migrationOf: (m: { id: number }) => m.id,
  fetchStatus, fetchCutover, fetchMigrations, fetchConsent, stopJob: vi.fn(), startFinalChecks: vi.fn(), fetchMe: vi.fn().mockResolvedValue({ id: 7 }) }))
import WorkspaceHome from './WorkspaceHome'
import { needsYou, nextStep, rowState } from './WorkspaceHome.model'
import type { MigrationRow } from '@/api/controlPlane'

const view = (over: Partial<StatusView> = {}): StatusView => ({
  generatedAt: '2026-12-27T10:00:00Z', source: 'old.example', target: 'new.example', headline: { state: 'on_track', text: 'The migration is under way.' },
  accounts: { total: 4, moved: 3, running: 0, secondPass: 0, waiting: 1 }, counts: { files: 10, folders: 1, emails: 5 }, stages: [], attention: [],
  activity: [], progress: [], accountList: [], check: { verdict: 'NOT_PARITY', asOf: '', users: 4, atParity: 2, accepted: 0, notChecked: [], left: [
    { kind: 'a', title: 'A person decides this', items: 2, accounts: ['asha'], who: 'Needs you' },
    { kind: 'b', title: 'Bitport is on it', items: 9, accounts: ['bikash'], who: 'Bitport repairs it' }] }, ...over })
const cut = { accountId: 7, switch: null, items: [{ key: 'x', title: 'Ask about signatures', status: 'action', detail: '' }, { key: 'y', title: 'Fine', status: 'ok', detail: '' }] } as Cutover

describe('workspace home', () => {
  beforeEach(() => { fetchStatus.mockReset().mockResolvedValue(view()); fetchCutover.mockReset().mockResolvedValue(cut)
    fetchConsent.mockReset().mockResolvedValue({ request: null }) })
  // Preparing the domain switch was listed as urgent while people were still being migrated, and "asha: no licence" had no way out.
  it('lists only what needs a person, and the domain switch only once everyone is migrated', () => {
    const titles = (over = {}, c: Cutover | null = cut) => needsYou(view(over), c, 7).map((x) => x.title)
    expect(titles()).toEqual(['A person decides this'])
    expect(titles({ headline: { state: 'all_moved', text: '' } })).toEqual(['A person decides this', 'Ask about signatures'])
    expect(titles({}, { ...cut, switch: { recordedAt: '', appliedAt: null, sides: {} } })).toEqual(['A person decides this', 'Ask about signatures'])
    expect(titles({ attention: [{ user: 'asha', note: 'No licence', who: 'Needs you' }, { user: 'bikash', note: 'Again next run', who: 'Bitport' }] })).toEqual(['asha', 'A person decides this'])
    // Each opens where it is put right: a schedule nobody chose is not on the page of people.
    expect(needsYou(view({ attention: [{ user: 'Not by itself', note: 'n', tab: 'migrate' }, { user: 'asha', note: 'No licence' }] }), null, 7).slice(0, 2)
      .map((x) => x.to)).toEqual(['/migrations/7?tab=migrate', '/migrations/7?tab=people'])
    const said = needsYou(view({ check: { ...view().check!, left: [{ kind: 'a', title: 'T', items: 1, accounts: ['a', 'b', 'c', 'd'], who: 'Needs you', todo: 'Rebuild it.' }] } }), null, 7)
    expect(said[0].detail).toBe('1 item · a, b, c and 1 more. Rebuild it.')
  })
  it('puts carrying on first when a migration stopped before the end, and opens that choice', () => {
    const v = view({ headline: { state: 'attention', text: '' }, running: false })
    expect(needsYou(v, cut, 7)[0]).toMatchObject({ title: 'Carry on migrating', to: '/migrations/7?run=full' })
    expect(nextStep(v, needsYou(v, cut, 7), 7)).toEqual({ label: 'Carry on migrating', to: '/migrations/7?run=full' })
  })
  it('says where each migration of a list stands', () => {
    const at = (over: object, progress: object) => rowState({ accountId: 1, accountName: '', sourceDomain: 'a', targetDomain: 'b', running: false, jobs: [],
      progress: { users: 5, done: 2, running: 0, failed: 0, pending: 3, items: 9, itemsFailed: 0, ...progress }, ...over } as MigrationRow).word
    expect(at({}, {})).toBe('Stopped, 3 people left')
    expect(at({}, { done: 5 })).toBe('Everyone is migrated')
    expect(at({ approvedAt: '2026-12-25' }, {})).toBe('Finished')
    expect(at({ running: true, jobs: ['migrate'] }, {})).toBe('Migrating now')
    expect(at({ running: true, jobs: ['verify'] }, {})).toBe('Checking now')
    expect(at({}, { done: 0, items: 0 })).toBe('Not started')
    expect(at({}, { wakeAt: '2026-12-28T02:00:00Z' })).toMatch(/^Paused, carries on /)
  })
  it('offers one next step for where the migration stands', () => {
    const at = (state: StatusView['headline']['state'], c: Cutover | null = null, left = view().check!.left, over = {}) => {
      const v = view({ headline: { state, text: '' }, check: { ...view().check!, left }, ...over })
      return nextStep(v, needsYou(v, c, 7), 7).to
    }
    expect(at('empty')).toBe('/start')
    expect(at('approved', cut)).toBe('/report')
    // Never "approve" while the domain switch is still to come; never "switch" before both sides were compared.
    const due = [{ key: 'switch', title: 'Domain switch', done: 0, total: 1, state: 'next', detail: '' }]
    expect(at('all_moved', null, [], { stages: due })).toBe('/migrations/7')
    expect(at('all_moved', null, [])).toBe('/report')
    expect(at('all_moved', null, [], { check: null, stages: due })).toBe('/migrations/7?tab=checks')
    // It opens where the first open item is: infinex's were all on the first tab while the button opened the checks.
    expect(at('on_track')).toBe('/migrations/7?tab=checks')
    expect(at('all_moved', cut, [])).toBe('/migrations/7')
    const approval = { accountId: 7, switch: null, items: [{ key: 'approval', title: 'Approval', status: 'action', detail: '' }] } as Cutover
    expect(at('all_moved', approval, [])).toBe('/report')
  })
  it('shows progress and the open items, not work Bitport does itself', async () => {
    render(<MemoryRouter><WorkspaceHome /></MemoryRouter>)
    expect(await screen.findByText('3 of 4 people migrated')).toBeInTheDocument()
    expect(await screen.findByText('Needs you (1)')).toBeInTheDocument()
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
    const row = (accountId: number, over = {}) => ({ accountId, accountName: `old${accountId}.example → new${accountId}.example`, sourceDomain: `old${accountId}.example`,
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
      // Nothing about a person, a check or a report exists yet: those buttons led to empty pages.
      expect(screen.queryByText('Find a person')).not.toBeInTheDocument()
      expect(screen.queryByText('old3.example to new3.example')).not.toBeInTheDocument()
    })
    it('shows the client by its own name when it was given one, with the domains under it', async () => {
      open([row(3, { accountName: 'Everest Foods', approvedAt: '2026-12-25' }), row(11)])
      expect(await screen.findByText('Everest Foods')).toBeInTheDocument()
      expect(screen.getByText('old3.example to new3.example · 2 of 3 people migrated')).toBeInTheDocument()
      expect(screen.getByText('Finished')).toBeInTheDocument()
      expect(screen.getByText('Stopped, 1 person left')).toBeInTheDocument()
    })
    it('says an unfinished setup waits for a supervisor, instead of asking to carry on with it', async () => {
      fetchConsent.mockResolvedValue({ request: { id: 1, status: 'pending', requested_by: 'me@x.example', requested_at: '2026-12-27T10:00:00Z', items: [] } })
      open([row(7, { accountName: 'Client B', sourceDomain: '', targetDomain: '' })])
      expect(await screen.findByText(/A supervisor other than me@x.example approves it/)).toBeInTheDocument()
      expect(screen.queryByRole('link', { name: 'Carry on with the setup' })).not.toBeInTheDocument()
    })
    it('welcomes a login that has none at all, and says what Bitport does', async () => {
      open([])
      expect(await screen.findByRole('heading', { name: 'Welcome to Bitport' })).toBeInTheDocument()
      expect(screen.getByText(/from their old Google Workspace to their new one/)).toBeInTheDocument()
      expect(screen.getByRole('link', { name: 'Start the first migration' })).toHaveAttribute('href', '/?new=1')
    })
  })
  it('says so when the numbers cannot be read, rather than showing none', async () => {
    fetchStatus.mockRejectedValue(new Error('offline'))
    render(<MemoryRouter><WorkspaceHome /></MemoryRouter>)
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not open this migration: offline')
    expect(screen.queryByText(/people migrated/)).not.toBeInTheDocument()
  })
})
