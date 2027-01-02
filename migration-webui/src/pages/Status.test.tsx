/**
 * Status says what has MOVED, in plain words, and only an operator is shown how: the Operator details panel exists only when
 * the server sent `internal`, which it does for a superadmin alone.
 */
import { fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import Status from './Status'
import type { StatusView } from '@/api/controlPlane'

const cp = vi.hoisted(() => ({ view: vi.fn() }))
vi.mock('@/api/controlPlane', () => ({
  fetchMe: () => Promise.resolve({ id: 5 }),
  migrationOf: (m: { id: number }) => m.id,
  fetchStatus: cp.view,
}))

const base = (over: Partial<StatusView> = {}): StatusView => ({
  generatedAt: '2026-12-06T16:00:00Z', source: 'a.example.com', target: 'b.example.com',
  headline: { state: 'attention', text: '1 account needs a second pass.' },
  accounts: { total: 4, moved: 2, running: 1, secondPass: 1, waiting: 0 },
  counts: { files: 151154, folders: 10450, emails: 230406 },
  stages: [
    { key: 'prepare', title: 'Preparation', done: 4, total: 4, state: 'done', detail: 'Accounts created and linked' },
    { key: 'files', title: 'Files and folders', done: 2, total: 4, state: 'active', detail: '' },
    { key: 'checks', title: 'Final checks', done: 0, total: 4, state: 'next', detail: '' },
  ],
  attention: [{ user: 'c09', note: 'Some files still need copying' }],
  activity: [{ at: '2026-12-06T15:27:00Z', text: 'Files and data transfer finished' }],
  progress: [{ at: '2026-12-05T10:00:00Z', done: 1 }, { at: '2026-12-06T10:00:00Z', done: 2 }],
  accountList: [{ user: 'p217', status: 'Moved', note: '' }, { user: 'p014', status: 'In progress', note: 'Being moved now' },
                { user: 'c09', status: 'Second pass', note: 'Some files still need copying' }],
  ...over,
})
const show = () => render(<MemoryRouter initialEntries={['/status?account=5']}><Status /></MemoryRouter>)

beforeEach(() => { cp.view.mockReset().mockResolvedValue(base()) })

describe('the progress a client sees', () => {
  it('shows the headline, the counts and the stages in plain words', async () => {
    show()
    expect(await screen.findByText('1 account needs a second pass.')).toBeInTheDocument()
    expect(screen.getByText('151,154')).toBeInTheDocument()
    expect(screen.getByText('230,406')).toBeInTheDocument()
    expect(within(screen.getByTestId('stage-files')).getByText('In progress')).toBeInTheDocument()
    expect(within(screen.getByTestId('stage-files')).getByText('2 of 4')).toBeInTheDocument()
    expect(screen.getByText('a.example.com to b.example.com')).toBeInTheDocument()
  })

  it('names each account that needs someone, with what for, and promises nothing by itself', async () => {
    show()
    const box = await screen.findByTestId('attention')
    expect(box).toHaveTextContent('c09: Some files still need copying')
    expect(box).not.toHaveTextContent(/automatically/)
  })

  it('filters the accounts by status and by search', async () => {
    show()
    await screen.findByText('p217')
    expect(screen.getAllByTestId('account-row')).toHaveLength(3)
    fireEvent.click(screen.getByRole('button', { name: 'Moved' }))
    expect(screen.getAllByTestId('account-row')).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: 'All' }))
    fireEvent.change(screen.getByLabelText('Search people'), { target: { value: 'p0' } })
    expect(screen.getAllByTestId('account-row')).toHaveLength(1)
    expect(screen.getByText('p014')).toBeInTheDocument()
  })

  it('never shows how the work is done to a viewer the server sent no operator details to', async () => {
    show()
    await screen.findByText('1 account needs a second pass.')
    expect(screen.queryByText('Operator details')).not.toBeInTheDocument()
    expect(screen.queryByText(/daily-limit|batch|incident/i)).not.toBeInTheDocument()
  })
})

describe('the operator panel', () => {
  it('appears, with the schedule and open incidents, when the server sends it', async () => {
    cp.view.mockResolvedValue(base({ internal: {
      jobs: [{ name: 'migrate', pid: 9, startedAt: '2026-12-06T15:00:00Z' }],
      capSchedule: { paused: false, wakeAt: '2026-12-06T19:54:46Z', completeAt: null, dailyGb: 700, copiedGb24h: 1189.8,
                     batches: [{ id: 1, name: 'batch-1', status: 'PENDING', users: 6, estGb: 634.3, tries: 0, note: '', startedAt: null }] },
      incidents: [{ id: 435, kind: 'watch_unclassified', title: 'A failure Bitport cannot name', severity: 'warn', status: 'open' }],
    } }))
    show()
    fireEvent.click(await screen.findByText('Operator details'))
    expect(screen.getByText(/1189.8 GB of a 700 GB budget/)).toBeInTheDocument()
    expect(screen.getByText('batch-1')).toBeInTheDocument()
    expect(screen.getByText(/#435/)).toBeInTheDocument()
  })
})

describe('when the server cannot answer', () => {
  it('says so instead of an empty page', async () => {
    cp.view.mockRejectedValue(new Error('this migration has no ledger yet'))
    show()
    expect(await screen.findByText('this migration has no ledger yet')).toBeInTheDocument()
  })
})

describe('the one-to-one check', () => {
  const check = {
    verdict: 'NOT_PARITY' as const, asOf: '2026-12-13T09:42:30Z', users: 3, atParity: 2, accepted: 100, notChecked: [],
    left: [{ kind: 'drive.native_structure', title: 'Doc/Slide structure differs from the source', items: 4,
             accounts: ['p014'], who: 'Needs you' }],
  }
  const rows = [{ user: 'p217', status: 'Moved', note: '', check: 'Matches', checkNote: '' },
                { user: 'p014', status: 'Moved', note: '', check: 'Needs a look', checkNote: 'Doc/Slide structure differs from the source' },
                { user: 'c09', status: 'Moved', note: '', check: 'Matches', checkNote: '' }]

  it('says how many accounts match, what you accepted and what is left, and lists those accounts first', async () => {
    cp.view.mockResolvedValue(base({ check, accountList: rows }))
    show()
    const panel = await screen.findByTestId('check-panel')
    expect(panel).toHaveTextContent('2 of 3 people match exactly')
    expect(panel).toHaveTextContent('100 differences you accepted')
    expect(within(panel).getByText('Needs you')).toBeInTheDocument()
    const first = screen.getAllByTestId('account-row')[0]
    expect(first).toHaveTextContent('p014')
    expect(first).toHaveTextContent('Needs a look')
    fireEvent.click(within(panel).getByText('Show these people'))
    expect(screen.getAllByTestId('account-row')).toHaveLength(1)
  })

  it.each([[1, '1 item was changed by people in their new accounts since, and stays as they left it.'],
           [12, '12 items were changed by people in their new accounts since, and stay as they left them.']])(
    'says what people changed themselves, which is no difference (%i)', async (theirs, says) => {
      cp.view.mockResolvedValue(base({ check: { ...check, verdict: 'PARITY', atParity: 3, theirs, left: [] }, accountList: rows }))
      show()
      const panel = await screen.findByTestId('check-panel')
      expect(panel).toHaveTextContent(says)
      expect(panel).toHaveTextContent('Nothing is left.')
    })

  it('shows 50 accounts until asked for all', async () => {
    const many = Array.from({ length: 120 }, (_, i) => ({ user: `p${i}`, status: 'Moved', note: '', check: 'Matches', checkNote: '' }))
    cp.view.mockResolvedValue(base({ check: { ...check, left: [] }, accountList: many }))
    show()
    await screen.findByTestId('check-panel')
    expect(screen.getAllByTestId('account-row')).toHaveLength(50)
    fireEvent.click(screen.getByText('Show all 120'))
    expect(screen.getAllByTestId('account-row')).toHaveLength(120)
  })
})

it('an account with no migration says so and points to the migrations, never "the move is under way"', async () => {
  cp.view.mockResolvedValue(base({ headline: { state: 'empty', text: 'No accounts in this migration yet.' }, accountList: [] }))
  show()
  expect(await screen.findByTestId('status-empty')).toHaveTextContent('Nothing has been migrated for this client yet')
  expect(screen.queryByText(/under way/)).toBeNull()
})

describe('times read as a person says them', () => {
  it('today, yesterday, then the date, in the reader\'s own zone', async () => {
    const { spokenTime: when } = await import('@/utils/formatters')
    const now = new Date(2026, 11, 14, 21, 0)
    expect(when(new Date(2026, 11, 14, 20, 12).toISOString(), now)).toMatch(/^Today, /)
    expect(when(new Date(2026, 11, 13, 14, 30).toISOString(), now)).toMatch(/^Yesterday, /)
    expect(when(new Date(2026, 11, 15, 1, 29).toISOString(), now)).toMatch(/^Tomorrow, /)
    expect(when(new Date(2026, 11, 2, 9, 0).toISOString(), now)).not.toMatch(/2026|Today|Yesterday/)
    expect(when(null, now)).toBe('—')
  })
})
