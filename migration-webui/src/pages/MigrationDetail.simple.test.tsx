/** The migration page as someone sees it who has never used Bitport: where it stands, what to do, a way to stop. The workings stay
 *  one press away. Found by walking the page as a beginner (28 Dec 2026): a red FAIL during a healthy run, no Stop, no "carry on". */
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { beforeEach, expect, it, vi } from 'vitest'
import { setFullView } from '@/components/WorkspaceContext'

const api = vi.hoisted(() => ({ fetchMigrationDetail: vi.fn(), fetchStatus: vi.fn(), stopJob: vi.fn(), startFinalChecks: vi.fn(), fetchHistory: vi.fn(), fetchLifecycle: vi.fn() }))
vi.mock('@/api/controlPlane', () => ({ ...api, fetchCutover: () => Promise.resolve({ accountId: 7, switch: null, items: [] }) }))
for (const c of ['RunReports', 'QuickVerification', 'OneToOneSummary', 'ParityGateCard', 'RunPhasesCard', 'SharingPanel', 'CopySafetyCard', 'SourceGuardPanel',
  'MigrationMapPanel', 'UserProfilesPanel', 'SigninsPanel', 'ClientLink', 'CatchUpSchedule', 'ScheduledRuns', 'ExperimentPanel', 'MoveRouteProbe'])
  vi.doMock(`@/components/${c}`, () => ({ default: () => <div data-testid={c} /> }))

const status = (over = {}) => ({ generatedAt: '2026-12-28T00:00:00Z', source: 'old.example', target: 'new.example', client: 'Everest Foods', running: true, hoursLeft: 6,
  headline: { state: 'on_track', text: 'The migration is under way.' }, accounts: { total: 3, moved: 1, running: 1, secondPass: 0, waiting: 1 },
  counts: { files: 10, folders: 1, emails: 5 }, stages: [{ key: 'mail', title: 'Email', done: 1, total: 3, state: 'active', detail: '' }], attention: [], activity: [], progress: [],
  accountList: [{ user: 'asha', status: 'Needs you', note: 'No licence is free for this person.' }], check: null, ...over })
const detail = (over = {}) => ({ accountId: 7, sourceDomain: 'old.example', targetDomain: 'new.example', running: true, items: [], failures: [], failedUsers: [],
  progress: { users: 3, done: 1, running: 1, failed: 0, pending: 1, items: 16, itemsFailed: 0 }, activeJobs: [{ jobName: 'migrate', pid: 41 }, { jobName: 'verify', pid: 42 }],
  users: [{ sourceUser: 'asha@old.example', targetUser: 'asha@new.example', status: 'BLOCKED', services: 'drive,gmail' }], uncopyable: [{ user: 'asha@old.example', sourceId: 's1', name: 'Team site' }], ...over })
const open = async (tab = '', st = {}, dt = {}) => {
  api.fetchStatus.mockResolvedValue(status(st)); api.fetchMigrationDetail.mockResolvedValue(detail(dt))
  const { default: Page } = await import('./MigrationDetail')
  render(<MemoryRouter initialEntries={[`/migrations/7${tab && `?tab=${tab}`}`]}><Routes><Route path="/migrations/:accountId" element={<Page />} /></Routes></MemoryRouter>)
  await screen.findByRole('heading', { name: 'Everest Foods' })
}
beforeEach(() => { setFullView(false); for (const f of Object.values(api)) f.mockReset(); api.stopJob.mockResolvedValue({ ok: true }); api.startFinalChecks.mockResolvedValue({ ok: true }) })

it('opens on where it stands and how long it still takes; the workings come with the full view', async () => {
  await open()
  expect(screen.getByText('1 of 3 people migrated')).toBeVisible()
  expect(screen.getByText('1 being migrated now · about 6 hours left')).toBeVisible()
  for (const inner of ['RunPhasesCard', 'stat-items']) expect(screen.getByTestId(inner)).not.toBeVisible()
  fireEvent.click(screen.getByRole('button', { name: 'Show the technical details' }))
  await waitFor(() => expect(screen.getByTestId('RunPhasesCard')).toBeVisible())
})
it('keeps every run and what Bitport still has under History and access, and asks for them only there', async () => {
  api.fetchHistory.mockResolvedValue({ accountId: 7, runs: [{ jobName: 'delta', pid: 1, startedAt: '2026-12-20T01:00:00Z', finishedAt: '2026-12-20T02:00:00Z', rc: 0, detail: '', running: false }] })
  api.fetchLifecycle.mockResolvedValue({ accountId: 7, state: {}, plan: [], teardownDays: 30 })
  await open()
  expect(api.fetchHistory).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('tab', { name: 'History and access' }))
  expect(await screen.findByText('Catch-up')).toBeVisible()
  expect(await screen.findByText('Bitport keeps its access until this migration is approved as finished.')).toBeVisible()
  expect(screen.getByText('1 of 3 people migrated')).not.toBeVisible()
})
it('stops every job of the migration, after asking once', async () => {
  await open()
  fireEvent.click(screen.getByRole('button', { name: 'Stop' }))
  expect(api.stopJob).not.toHaveBeenCalled()
  const ask = await screen.findByRole('dialog')
  expect(ask).toHaveTextContent('Nothing already migrated is lost')
  fireEvent.click(within(ask).getByRole('button', { name: 'Stop it' }))
  await waitFor(() => expect(api.stopJob.mock.calls.map((c) => c[0])).toEqual([41, 42]))
})
it('offers no Stop when nothing runs, and says a step is not finished rather than in progress', async () => {
  await open('', { running: false, hoursLeft: null, headline: { state: 'attention', text: 'Nothing is running now.' } }, { running: false, activeJobs: [] })
  expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull()
  expect(screen.getByRole('link', { name: /Carry on migrating/ })).toHaveAttribute('href', '/migrations/7?run=full')
  expect(screen.getByText('Not finished · 1 of 3')).toBeInTheDocument()
})
it('names each person in words, with what is in their way', async () => {
  await open('people')
  const row = screen.getByTestId('user-asha@old.example')
  expect(row).toHaveTextContent('Needs you'); expect(row).toHaveTextContent('No licence is free for this person.'); expect(row).toHaveTextContent('Files, Email')
  expect(screen.getByTestId('MigrationMapPanel')).not.toBeVisible()
})
it('says what is left and what to do about it, and shows no test results of its own workings', async () => {
  const check = { verdict: 'NOT_PARITY', asOf: '2026-12-28T00:00:00Z', users: 3, atParity: 2, accepted: 0, notChecked: [], left: [
    { kind: 'a', title: 'A Google Site to rebuild', items: 1, accounts: ['asha'], who: 'Needs you', todo: 'Rebuild it in the new Workspace.' },
    { kind: 'b', title: 'Labels differ', items: 4, accounts: ['asha'], who: 'Bitport repairs it' }] }
  await open('checks', { check, running: false, headline: { state: 'all_moved', text: '' } }, { running: false, activeJobs: [] })
  expect(screen.getByText(/^2 of 3 people match/)).toBeVisible()
  expect(screen.getByText('Rebuild it in the new Workspace.')).toBeVisible()
  expect(screen.getByText('Bitport is still working on 4 more items by itself: labels differ.')).toBeVisible()
  expect(screen.getByTestId('uncopyable-panel')).toBeVisible()
  for (const inner of ['ParityGateCard', 'SourceGuardPanel', 'RunReports', 'CopySafetyCard', 'OneToOneSummary']) expect(screen.getByTestId(inner)).not.toBeVisible()
  fireEvent.click(screen.getByRole('button', { name: 'Compare again' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Start' }))
  await waitFor(() => expect(api.startFinalChecks).toHaveBeenCalledWith('Started from the migration page', 7))
  await act(async () => {})
})
