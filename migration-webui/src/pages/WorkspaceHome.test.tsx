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
    const at = (state: StatusView['headline']['state'], needs = 0) => nextStep(view({ headline: { state, text: '' } }), needs, 7).to
    expect(at('empty')).toBe('/start')
    expect(at('approved', 2)).toBe('/report')
    expect(at('all_moved')).toBe('/migrations/7')
    expect(at('on_track', 1)).toBe('/migrations/7?tab=checks')
  })
  it('shows progress and the open items, not work Bitport does itself', async () => {
    render(<MemoryRouter><WorkspaceHome /></MemoryRouter>)
    expect(await screen.findByText('3 of 4 people migrated')).toBeInTheDocument()
    expect(await screen.findByText('Needs you (2)')).toBeInTheDocument()
    expect(screen.queryByText('Bitport is on it')).not.toBeInTheDocument()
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
