/**
 * History must show every client's runs, past ones too, must never let an unobserved exit read as a clean one, and must
 * show every job kind it is handed rather than a hardcoded allowlist -- the ledger's own record of "what happened".
 */
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import History from './History'
import RunsTable from '@/components/RunsTable'
import { setFullView } from '@/components/WorkspaceContext'
import type { HistoryRun, HistoryView } from '@/api/controlPlane'

const cp = vi.hoisted(() => ({ view: vi.fn() }))
vi.mock('@/api/controlPlane', () => ({ fetchHistory: cp.view }))

const run = (over: Partial<HistoryRun> = {}): HistoryRun => ({
  jobName: 'migrate', pid: 100, startedAt: '2026-09-26T01:00:00Z',
  finishedAt: '2026-09-26T02:00:00Z', rc: 0, detail: '', running: false, accountId: 3, ...over,
})
const view = (runs: HistoryRun[], over: Partial<HistoryView> = {}): HistoryView => ({ accountId: null, runs,
  clients: { 3: { name: 'Everest Foods', source: 'old.example', target: 'new.example' }, 5: { name: '', source: 'a.example', target: 'b.example' } }, ...over })
const show = (page = <History />) => render(<MemoryRouter>{page}</MemoryRouter>)

beforeEach(() => { setFullView(false); cp.view.mockReset().mockResolvedValue(view([run()])) })

describe('outcomes', () => {
  it.each([
    [{ rc: 0 }, 'finished', 'finished'],
    [{ rc: -6 }, 'stopped', 'crashed (signal 6)'],
    [{ rc: 137 }, 'stopped', 'failed (exit 137)'],
    [{ rc: 2 }, 'did not finish', 'failed (exit 2)'],
    [{ rc: null }, 'not recorded', 'unknown'],                         // never observed: never a pass
    [{ running: true, finishedAt: null, rc: null }, 'running', 'running'],
  ])('%o reads "%s", and "%s" in the full view', async (over, simple, full) => {
    cp.view.mockResolvedValue(view([run(over)]))
    const { unmount } = show()
    expect(await screen.findByText(simple)).toBeInTheDocument()
    unmount(); setFullView(true); show()
    expect(await screen.findByText(full)).toBeInTheDocument()
  })
})

describe('what it shows', () => {
  it('asks for every client, and names each run\'s own with a way to its page', async () => {
    cp.view.mockResolvedValue(view([run(), run({ accountId: 5, jobName: 'dms' })]))
    show()
    expect(await screen.findByRole('link', { name: 'Everest Foods' })).toHaveAttribute('href', '/migrations/3?tab=history')
    expect(screen.getByRole('link', { name: 'a.example to b.example' })).toHaveAttribute('href', '/migrations/5?tab=history')
    expect(cp.view).toHaveBeenCalledWith(undefined, { checks: false, limit: 200, fold: true })
  })

  it('shows one client alone without repeating its name', async () => {
    show(<RunsTable accountId={3} />)
    expect(await screen.findByText('Migration')).toBeInTheDocument()
    expect(screen.queryByRole('link')).toBeNull()
    expect(cp.view).toHaveBeenCalledWith(3, { checks: false, limit: 200, fold: true })
  })

  it('goes further back when asked, and shows the comparisons when asked', async () => {
    cp.view.mockResolvedValue(view([run()], { more: true }))
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Show older runs' }))
    await waitFor(() => expect(cp.view).toHaveBeenLastCalledWith(undefined, { checks: false, limit: 400, fold: true }))
    fireEvent.click(screen.getByRole('checkbox', { name: /comparisons, counts and repairs/ }))
    await waitFor(() => expect(cp.view).toHaveBeenLastCalledWith(undefined, { checks: true, limit: 200, fold: true }))
  })

  it('lists whatever job kinds it is handed, not a fixed set', async () => {
    cp.view.mockResolvedValue(view([run({ jobName: 'repair' }), run({ jobName: 'dms' }), run({ jobName: 'trim-filler' })]))
    show()
    for (const name of ['Repair', "Google's import", 'trim-filler']) expect(await screen.findByText(name)).toBeInTheDocument()
  })

  it('says how many clean catch-ups one row stands for', async () => {
    cp.view.mockResolvedValue(view([run({ jobName: 'delta', times: 14, since: '2026-09-25T01:00:00Z' }), run()]))
    show()
    const rows = await screen.findAllByTestId(/history-row-/)
    expect(rows[0]).toHaveTextContent(/The last of 14 since /)
    expect(rows[1]).not.toHaveTextContent('since')
  })

  it('says when nothing has ever run, rather than an empty table with no explanation', async () => {
    cp.view.mockResolvedValue(view([]))
    show()
    expect(await screen.findByText('Nothing has run yet.')).toBeInTheDocument()
  })

  it('shows the detail text for a run that has some, in the full view', async () => {
    setFullView(true)
    cp.view.mockResolvedValue(view([run({ detail: '3 grants reapplied' })]))
    show()
    expect(await screen.findByText('3 grants reapplied')).toBeInTheDocument()
  })

  it('says when it could not be read', async () => {
    cp.view.mockRejectedValue(new Error('ledger locked'))
    show()
    expect(await screen.findByText(/ledger locked/)).toBeInTheDocument()
  })

  it('renders each row with a stable test id, newest entries first as the API already sorted them', async () => {
    cp.view.mockResolvedValue(view([run({ jobName: 'seed' }), run({ jobName: 'migrate' })]))
    show()
    const rows = await screen.findAllByTestId(/history-row-/)
    expect(within(rows[0]).getByText('Test data added')).toBeInTheDocument()
    expect(within(rows[1]).getByText('Migration')).toBeInTheDocument()
  })
})
