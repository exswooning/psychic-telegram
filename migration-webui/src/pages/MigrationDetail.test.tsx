import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor, fireEvent, within } from '@testing-library/react'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
import MigrationDetail from './MigrationDetail'
import { setFullView } from '@/components/WorkspaceContext'

const fetchMigrationDetail = vi.fn()
const startDelta = vi.fn()
const startMigration = vi.fn()
vi.mock('@/components/QuickVerification', () => ({
  default: ({ accountId }: { accountId: number }) => <div data-testid="quick-panel">{accountId}</div>,
}))
vi.mock('@/components/SharingPanel', () => ({ default: () => null }))
vi.mock('@/components/RunPhasesCard', () => ({ default: () => null }))
vi.mock('@/components/RunReports', () => ({
  default: ({ accountId }: { accountId?: number }) => <div data-testid="reports-panel">{accountId}</div>,
}))
vi.mock('@/components/CopySafetyCard', () => ({ default: () => null }))
vi.mock('@/components/ParityGateCard', () => ({ default: () => null }))
vi.mock('@/components/OneToOneSummary', () => ({
  default: ({ accountId }: { accountId: number }) => <div data-testid="one-to-one-summary-panel">{accountId}</div>,
}))
vi.mock('@/api/controlPlane', () => ({
  fetchDmsPerUser: () => Promise.resolve({ at: null, users: [] }),
  fetchSourceGuard: () => Promise.resolve({ snapshotTakenAt: null, snapshotUsers: 0, latest: null }),
  runSourceGuard: () => Promise.resolve({ ok: true, actionId: 1, detail: '' }),
  fetchUserProfiles: () => Promise.resolve({ profiles: [] }),
  startUserProfileSync: () => Promise.resolve({ ok: true, actionId: 1, detail: '' }),
  fetchMigrationDetail: (...a: unknown[]) => fetchMigrationDetail(...a),
  startDelta: (...a: unknown[]) => startDelta(...a),
  startMigration: (...a: unknown[]) => startMigration(...a),
  // The page also surveys its failures. A mock missing an export the
  // component calls throws inside render, which surfaces as every assertion
  // failing rather than as the one missing name.
  fetchRepairSurvey: () => Promise.resolve({
    accountId: 7, total: 0, families: [], unclassified: 0, error: '' }),
  runRepair: vi.fn(),
}))

/**
 * The report a migration row opens onto.
 *
 * Failures are grouped by CAUSE. A run that fails 50 contacts fails them for
 * one reason, and fifty identical HTTP 400s scrolled down a page hides that
 * entirely -- the count and one example are what anybody acts on.
 */
// The heaviest page under test: every case opens dialogs full of controls. Alone each
// takes well under a second, but under the full suite's parallel load several crossed
// the 5 s default and failed as timeouts while being correct.
vi.setConfig({ testTimeout: 20_000 })

const detail = (over = {}) => ({
  accountId: 7,
  sourceDomain: 'source.example.com',
  targetDomain: 'target.example.com',
  running: false,
  progress: { users: 201, done: 199, running: 0, failed: 0, pending: 0,
              blocked: 2, items: 242234, itemsFailed: 30 },
  items: [{ type: 'message', count: 240731 }, { type: 'file', count: 82 }],
  failures: [
    { reason: 'HTTP 400 (INVALID_ARGUMENT): Fields with source ids are not allowed.',
      itemType: 'contact', count: 50,
      users: ['tom@source.example.com', 'uma@source.example.com'],
      userCount: 2 },
    { reason: 'HTTP 400 (failedPrecondition): Mail service not enabled',
      itemType: 'user', count: 2, users: ['zane@source.example.com'],
      userCount: 1 },
  ],
  failedUsers: [
    { sourceUser: 'zane@source.example.com', targetUser: 'zane@target.example.com',
      status: 'BLOCKED',
      detail: 'This almost always means the account has no Workspace licence' },
  ],
  users: [
    { sourceUser: 'zane@source.example.com', targetUser: 'zane@target.example.com',
      status: 'FAILED', services: '' },
    { sourceUser: 'ada@source.example.com', targetUser: 'ada@target.example.com',
      status: 'DONE', services: 'drive,gmail' },
  ],
  error: '',
  ...over,
})

const show = (d: unknown) => {
  fetchMigrationDetail.mockResolvedValue(d)
  render(
    <MemoryRouter initialEntries={['/migrations/7']}>
      <Routes>
        <Route path="/migrations/:accountId" element={<MigrationDetail />} />
      </Routes>
    </MemoryRouter>,
  )
}

describe('MigrationDetail', () => {
  beforeEach(() => { vi.clearAllMocks() })

  it('carries the run reports for this account, even before the detail has loaded', async () => {
    // The saved reports are the answer to "how did it go", so they must not
    // wait on (or depend on) the live detail.
    fetchMigrationDetail.mockReturnValue(new Promise(() => {}))     // never loads
    render(
      <MemoryRouter initialEntries={['/migrations/7']}>
        <Routes><Route path="/migrations/:accountId" element={<MigrationDetail />} /></Routes>
      </MemoryRouter>,
    )
    expect(await screen.findByTestId('reports-panel')).toHaveTextContent('7')
  })

  it('reports errors grouped by cause with a count', async () => {
    show(detail())
    await waitFor(() => expect(screen.getByTestId('failure-0')).toBeTruthy())
    const first = screen.getByTestId('failure-0')
    expect(first).toHaveTextContent('50')
    expect(first).toHaveTextContent('Fields with source ids are not allowed')
    expect(first).toHaveTextContent('contact')
  })

  it('names the affected mailboxes for each cause', async () => {
    /* "which users" is the next question every single time. */
    show(detail())
    await waitFor(() => expect(screen.getByTestId('failure-0')).toBeTruthy())
    expect(screen.getByTestId('failure-0'))
      .toHaveTextContent('tom@source.example.com')
  })

  it('lists users that did not migrate, with the diagnosis', async () => {
    show(detail())
    await waitFor(() => expect(screen.getByTestId('failed-users')).toBeTruthy())
    expect(screen.getByTestId('faileduser-zane@source.example.com'))
      .toHaveTextContent('no Workspace licence')
  })

  it('reports what moved, by type', async () => {
    show(detail())
    await waitFor(() => expect(screen.getByTestId('item-message')).toBeTruthy())
    expect(screen.getByTestId('item-message')).toHaveTextContent('240,731')
    expect(screen.getByTestId('item-file')).toHaveTextContent('82')
  })

  it('counts a licence-blocked user apart from a failure', async () => {
    /* They need opposite responses: one is waited on, the other
       investigated. A count that merges them stops meaning "investigate". */
    show(detail())
    await waitFor(() => expect(screen.getByTestId('stat-blocked')).toBeTruthy())
    expect(screen.getByTestId('stat-blocked')).toHaveTextContent('2')
    expect(screen.getByTestId('stat-failed')).toHaveTextContent('0')
  })

  it('labels a blocked user as waiting rather than broken', async () => {
    show(detail())
    await waitFor(() =>
      expect(screen.getByTestId('faileduser-zane@source.example.com')).toBeTruthy())
    expect(screen.getByTestId('faileduser-zane@source.example.com'))
      .toHaveTextContent('waiting on you')
  })

  it('separates users failed from items failed', async () => {
    /* Two users failed; thirty items did. Collapsing them into one number
       makes a widespread item failure look like a couple of bad mailboxes. */
    show(detail())
    await waitFor(() => expect(screen.getByTestId('stat-failed')).toBeTruthy())
    expect(screen.getByTestId('stat-failed')).toHaveTextContent('0')
    expect(screen.getByTestId('stat-itemsfailed')).toHaveTextContent('30')
  })

  it('sends a pair with no mapped users to Identities instead of offering "all 0 users"', async () => {
    show(detail({ failures: [], failedUsers: [], users: [],
                  progress: { users: 0, done: 0, running: 0, failed: 0,
                              pending: 0, items: 0, itemsFailed: 0 } }))
    await waitFor(() => expect(screen.getByTestId('no-users-mapped')).toBeTruthy())
    expect(screen.queryByTestId('who')).toBeNull()
    expect((screen.getByTestId('migrate-start') as HTMLButtonElement).disabled).toBe(true)
  })

  it('says plainly when there are no failures', async () => {
    show(detail({ failures: [], failedUsers: [], users: [],
                  progress: { users: 5, done: 5, running: 0, failed: 0,
                              pending: 0, items: 100, itemsFailed: 0 } }))
    await waitFor(() => expect(screen.getByTestId('no-failures')).toBeTruthy())
    expect(screen.queryByTestId('failed-users')).toBeNull()
  })

  it('surfaces a ledger that cannot be read instead of an empty report', async () => {
    show(detail({ error: 'this account has no migration ledger yet',
                  items: [], failures: [], failedUsers: [], users: [] }))
    await waitFor(() =>
      expect(screen.getByText(/no migration ledger yet/)).toBeTruthy())
  })

  it('shows every user with its state, inside the report', async () => {
    /* Per-user state only means anything against the tenant pair it belongs
       to, so it belongs here rather than on a page that has to guess which
       migration you meant. */
    show(detail())
    await waitFor(() => expect(screen.getByTestId('users-table')).toBeTruthy())
    expect(screen.getByTestId('user-ada@source.example.com'))
      .toHaveTextContent('done')
    expect(screen.getByTestId('user-ada@source.example.com'))
      .toHaveTextContent('Files, Email')
  })

  it('puts failures at the top of the user table', async () => {
    /* A 200-row table sorted alphabetically buries the two rows anybody
       opened this page to find. The server orders it; this pins that the
       page does not re-sort it away. */
    show(detail())
    await waitFor(() => expect(screen.getByTestId('users-table')).toBeTruthy())
    const rows = screen.getAllByTestId(/^user-/)
    expect(rows[0]).toHaveTextContent('zane@source.example.com')
  })

  it('offers a way back to the list', async () => {
    show(detail())
    await waitFor(() => expect(screen.getByTestId('back')).toBeTruthy())
  })
})


describe('MigrationDetail — delta pass', () => {
  beforeEach(() => { vi.clearAllMocks() })

  it('offers a delta run when the migration is idle', async () => {
    show(detail({ running: false }))
    await waitFor(() => expect(screen.getByTestId('run-delta')).toBeTruthy())
    expect(screen.getByTestId('run-delta')).toHaveTextContent('Run delta')
    expect(screen.getByTestId('run-delta')).not.toBeDisabled()
  })

  it('refuses to start one while a migration is running', async () => {
    /* Delta uses the same engine and the same machine-wide capacity slot,
       so starting it mid-run would be refused by job_admission anyway --
       better to say so before asking for a Reason Code. */
    show(detail({ running: true }))
    // Wait for the LOADED state, not just for the button to exist: it
    // renders before the detail fetch resolves, and in that frame `d` is
    // null so `disabled={d?.running || …}` is false. Waiting on existence
    // alone made this a race that only lost under full-suite load.
    await waitFor(() =>
      expect(screen.getByTestId('run-delta')).toHaveTextContent('migration running'))
    expect(screen.getByTestId('run-delta')).toBeDisabled()
  })

  it('asks for a Reason Code before starting', async () => {
    /* Every write action carries one; a catch-up pass writes into a live
       target like any other. */
    show(detail({ running: false }))
    await waitFor(() => expect(screen.getByTestId('run-delta')).toBeTruthy())
    fireEvent.click(screen.getByTestId('run-delta'))
    await waitFor(() => expect(screen.getByText(/Run a delta pass/)).toBeTruthy())
    expect(startDelta).not.toHaveBeenCalled()
  })

  it('carries the chosen look-back window', async () => {
    show(detail({ running: false }))
    await waitFor(() => expect(screen.getByTestId('delta-days')).toBeTruthy())
    fireEvent.change(screen.getByTestId('delta-days'), { target: { value: '7' } })
    expect((screen.getByTestId('delta-days') as HTMLInputElement).value).toBe('7')
  })

  it('scopes the pass to named users when asked', async () => {
    /* StartDelta has always carried `users`; the client sent [] every time,
       so the only delta reachable from the app was all 200 users. */
    startDelta.mockResolvedValue({ ok: true, detail: 'started' })
    show(detail({ running: false }))
    await waitFor(() => expect(screen.getByTestId('delta-users')).toBeTruthy())
    fireEvent.change(screen.getByTestId('delta-users'),
                     { target: { value: ' a@x.test , b@x.test ' } })
    fireEvent.click(screen.getByTestId('run-delta'))
    await waitFor(() => expect(screen.getByText(/Run a delta pass/)).toBeTruthy())
    fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'why-not' } })
    fireEvent.click(screen.getByRole('button', { name: /confirm/i }))
    await waitFor(() => expect(startDelta).toHaveBeenCalled())
    const args = startDelta.mock.calls[0]
    expect(args[4]).toEqual(['a@x.test', 'b@x.test'])
  })

  it('treats a blank scope as the whole batch', async () => {
    startDelta.mockResolvedValue({ ok: true, detail: 'started' })
    show(detail({ running: false }))
    await waitFor(() => expect(screen.getByTestId('run-delta')).toBeTruthy())
    fireEvent.click(screen.getByTestId('run-delta'))
    await waitFor(() => expect(screen.getByText(/Run a delta pass/)).toBeTruthy())
    fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'why-not' } })
    fireEvent.click(screen.getByRole('button', { name: /confirm/i }))
    await waitFor(() => expect(startDelta).toHaveBeenCalled())
    expect(startDelta.mock.calls[0][4]).toEqual([])
  })

  it('can start Google\'s import after the delta (the client catch-up, lesson 83)', async () => {
    startDelta.mockResolvedValue({ ok: true, detail: 'started' })
    show(detail({ running: false }))
    await waitFor(() => expect(screen.getByLabelText('then Google import')).toBeTruthy())
    fireEvent.click(screen.getByLabelText('then Google import'))
    fireEvent.click(screen.getByTestId('run-delta'))
    await waitFor(() => expect(screen.getByText(/Google's import starts/)).toBeTruthy())
    fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'catch up' } })
    fireEvent.click(screen.getByRole('button', { name: /confirm/i }))
    await waitFor(() => expect(startDelta).toHaveBeenCalled())
    expect(startDelta.mock.calls[0][5]).toBe(true)
  })

  it('starts one catch-up of everyone at a chosen time, and never calls one that waits in line started (lesson 197)', async () => {
    startDelta.mockResolvedValue({ ok: true, detail: 'set to start at 2099-01-02T11:45:00Z' })
    show(detail({ running: false }))
    const ask = async (at: string) => {
      fireEvent.click(await screen.findByTestId('catch-up-once'))
      expect((await screen.findByTestId('delta-start-at') as HTMLInputElement).value).toBe('')
      fireEvent.change(screen.getByTestId('delta-start-at'), { target: { value: at } })
      fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'asked by phone' } })
      fireEvent.click(screen.getByRole('button', { name: /confirm/i }))
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    }
    await ask('2099-01-02T17:30')
    expect(startDelta).toHaveBeenLastCalledWith('asked by phone', undefined, 7, ['all'], [], true, new Date('2099-01-02T17:30').toISOString())
    expect(screen.getByTestId('delta-started')).toHaveTextContent(/^Set to start by itself: /)
    startDelta.mockResolvedValue({ ok: true, detail: 'the box is busy -- queued at position 2; it will start on its own' })
    await ask('')
    expect(startDelta.mock.calls[1][6]).toBeUndefined()
    expect(screen.getByTestId('delta-started')).toHaveTextContent('The catch-up starts by itself when that ends.')
  })

  it('never lets the window fall below one day', async () => {
    /* A zero-day window asks the source what changed in no time at all --
       a pass that is guaranteed to copy nothing while consuming a slot. */
    show(detail({ running: false }))
    await waitFor(() => expect(screen.getByTestId('delta-days')).toBeTruthy())
    fireEvent.change(screen.getByTestId('delta-days'), { target: { value: '0' } })
    expect((screen.getByTestId('delta-days') as HTMLInputElement).value).toBe('1')
  })
})


/*
 * Who moves the mail. Split is the default: the tool moves the mail that needs its
 * Drive links rewritten and Google's DMS moves the rest -- which is most of a
 * mailbox, so a run that stops at the handoff has not moved most of the mail. The
 * page must say so instead of counting it as skipped or showing 300 of 300 done.
 */
describe('MigrationDetail: who moves the mail', () => {
  beforeEach(() => { vi.clearAllMocks(); startMigration.mockResolvedValue({ ok: true, actionId: 1, detail: 'started' }) })

  const openDialog = async () => {
    show(detail())
    fireEvent.click(await screen.findByTestId('run-full'))
    await screen.findByText('Who moves the mail?')
  }
  const confirm = async () => {
    fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'full migration' } })
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
    await waitFor(() => expect(startMigration).toHaveBeenCalled())
  }

  it('offers all three and defaults to link scan plus DMS', async () => {
    await openDialog()
    expect(screen.getByTestId('mail-by-engine').querySelector('input')).not.toBeChecked()
    expect(screen.getByTestId('mail-by-split').querySelector('input')).toBeChecked()
    expect(screen.getByTestId('mail-by-dms').querySelector('input')).not.toBeChecked()
  })

  it('explains pre-delivery scanning, counts and optional full verification', async () => {
    await openDialog()
    const split = screen.getByTestId('mail-by-split')
    expect(split).toHaveTextContent('Link scan + Google DMS')
    expect(split).toHaveTextContent('Drive first')
    expect(split).toHaveTextContent('imports the mailbox afterward')
  })

  it('starts a split run by default and keeps the engine available', async () => {
    await openDialog(); await confirm()
    const [, services, users, dry, account, mode] = startMigration.mock.calls[0]
    expect([services, users, dry, account, mode]).toEqual([['all'], [], false, 7, 'split'])
  })

  it('sends the mode chosen, and never decides the service list itself', async () => {
    await openDialog()
    fireEvent.click(screen.getByTestId('mail-by-dms').querySelector('input')!)
    await confirm()
    expect(startMigration.mock.calls[0][1]).toEqual(['all'])          // the server drops mail for dms
    expect(startMigration.mock.calls[0][5]).toBe('dms')
  })

  it('reads every message for links by default', async () => {
    await openDialog(); await confirm()
    expect(startMigration.mock.calls[0][12]).toBe('exhaustive')
  })

  it('sends a search-first scan only when chosen, and says it is not safe by default', async () => {
    await openDialog()
    expect(screen.getByTestId('link-scan-search')).toHaveTextContent('Not safe by default')
    fireEvent.click(screen.getByTestId('link-scan-search').querySelector('input')!)
    await confirm()
    expect(startMigration.mock.calls[0][12]).toBe('search')
  })

  it('sends no link scan for an engine run, and does not offer one', async () => {
    await openDialog()
    fireEvent.click(screen.getByTestId('mail-by-engine').querySelector('input')!)
    expect(screen.queryByTestId('link-scan')).toBeNull()
    await confirm()
    expect(startMigration.mock.calls[0][12]).toBeUndefined()
  })

  it('asks the server to start the DMS itself, unless the box is unticked', async () => {
    await openDialog(); await confirm()
    expect(startMigration.mock.calls[0][7]).toBeUndefined()
  })

  it('sends dms_after=false when the box is unticked', async () => {
    await openDialog()
    fireEvent.click(screen.getByTestId('mail-by-split').querySelector('input')!)
    fireEvent.click(screen.getByLabelText('start the DMS automatically'))
    await confirm()
    expect(startMigration.mock.calls[0][7]).toBe(false)
  })

  it('offers no such box when this tool moves the mail', async () => {
    await openDialog()
    fireEvent.click(screen.getByTestId('mail-by-engine').querySelector('input')!)
    expect(screen.queryByLabelText('start the DMS automatically')).not.toBeInTheDocument()
  })

  it('can still run everything through the tool', async () => {
    await openDialog()
    fireEvent.click(screen.getByTestId('mail-by-engine').querySelector('input')!)
    await confirm()
    expect(startMigration.mock.calls[0][5]).toBe('engine')
  })
})

/**
 * How Drive content moves. Left at "Default", nothing is sent -- the account keeps
 * whatever the server is configured for, same as before this existed.
 */
describe('MigrationDetail: how Drive content moves', () => {
  beforeEach(() => { vi.clearAllMocks(); startMigration.mockResolvedValue({ ok: true, actionId: 1, detail: 'started' }) })

  const openDialog = async () => {
    show(detail())
    fireEvent.click(await screen.findByTestId('run-full'))
    await screen.findByText('How does Drive content move?')
  }
  const confirm = async () => {
    fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'full migration' } })
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
    await waitFor(() => expect(startMigration).toHaveBeenCalled())
  }

  it('defaults to leaving it up to the server', async () => {
    await openDialog()
    expect(screen.getByTestId('transfer-mode-default').querySelector('input')).toBeChecked()
  })

  it('sends nothing at all when left at the default', async () => {
    await openDialog(); await confirm()
    expect(startMigration.mock.calls[0][8]).toBeUndefined()
  })

  it('sends server_side when chosen', async () => {
    await openDialog()
    fireEvent.click(screen.getByTestId('transfer-mode-server-side').querySelector('input')!)
    await confirm()
    expect(startMigration.mock.calls[0][8]).toBe('server_side')
  })

  it('sends download_upload when chosen explicitly', async () => {
    await openDialog()
    fireEvent.click(screen.getByTestId('transfer-mode-download-upload').querySelector('input')!)
    await confirm()
    expect(startMigration.mock.calls[0][8]).toBe('download_upload')
  })

  it('does not touch which mail mode gets sent', async () => {
    await openDialog()
    fireEvent.click(screen.getByTestId('mail-by-dms').querySelector('input')!)
    fireEvent.click(screen.getByTestId('transfer-mode-server-side').querySelector('input')!)
    await confirm()
    expect(startMigration.mock.calls[0][5]).toBe('dms')
    expect(startMigration.mock.calls[0][8]).toBe('server_side')
  })

  it('will not move the files out of the source until MOVE is typed', async () => {
    await openDialog()
    expect(screen.queryByTestId('move-confirm')).toBeNull()
    fireEvent.click(screen.getByTestId('transfer-mode-move').querySelector('input')!)
    expect(screen.getByTestId('move-confirm')).toHaveTextContent('leaves')
    fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'full migration' } })
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
    expect(await screen.findByText(/the files leave the source/)).toBeInTheDocument()
    expect(startMigration).not.toHaveBeenCalled()

    fireEvent.change(screen.getByTestId('move-confirm-input'), { target: { value: 'MOVE' } })
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
    await waitFor(() => expect(startMigration).toHaveBeenCalled())
    expect(startMigration.mock.calls[0][8]).toBe('move')
    expect(startMigration.mock.calls[0][11]).toBe('MOVE')
  })
})

describe('MigrationDetail: settings for measured runs', () => {
  beforeEach(() => { vi.clearAllMocks(); startMigration.mockResolvedValue({ ok: true, actionId: 1, detail: 'started' }) })

  const open = async () => {
    show(detail())
    fireEvent.click(await screen.findByTestId('run-full'))
    await screen.findByTestId('run-full-tuning')
  }
  const confirm = async () => {
    fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'perf test 1' } })
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
    await waitFor(() => expect(startMigration).toHaveBeenCalled())
  }

  it('left blank, every user and nothing overridden', async () => {
    await open(); await confirm()
    const call = startMigration.mock.calls[0]
    expect(call[2]).toEqual([])
    expect(call[9]).toEqual({ userWorkers: undefined, driveFileWorkers: undefined,
                              mappingCacheUserCap: undefined, processes: undefined })
  })

  it('offers no way to migrate less than everything', async () => {
    // Full scope, always: every optional pass is on, and one a tenant has not
    // granted is switched off by the run itself and named, not by a checkbox.
    await open()
    expect(screen.queryByTestId('run-full-fidelity')).toBeNull()
  })

  it('sends each number that was filled in', async () => {
    await open()
    fireEvent.change(screen.getByTestId('run-full-file-workers'), { target: { value: '12' } })
    fireEvent.change(screen.getByTestId('run-full-cache-cap'), { target: { value: '0' } })
    fireEvent.change(screen.getByTestId('run-full-processes'), { target: { value: '2' } })
    await confirm()
    const call = startMigration.mock.calls[0]
    expect(call[2]).toEqual([])
    expect(call[9]).toEqual({ userWorkers: undefined, driveFileWorkers: 12, mappingCacheUserCap: 0,
                              processes: 2 })
  })
})

describe('MigrationDetail: who to migrate', () => {
  beforeEach(() => { vi.clearAllMocks(); startMigration.mockResolvedValue({ ok: true, actionId: 1, detail: 'started' }) })

  const card = async () => {
    show(detail())
    return await screen.findByTestId('migrate-card')
  }
  const reasonAndConfirm = () => {
    fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'these users' } })
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
  }
  const radio = (id: string) => screen.getByTestId(id).querySelector('input')!

  it('is a card on the page, every user by default, and sends no list', async () => {
    const c = await card()
    expect(c).toHaveTextContent('Who to migrate?')
    expect(radio('who-all')).toBeChecked()
    expect(screen.getByTestId('migrate-start')).toHaveTextContent('Migrate all 2 people…')
    fireEvent.click(screen.getByTestId('migrate-start'))
    expect(await screen.findByTestId('who-summary')).toHaveTextContent('all 2 people')
    reasonAndConfirm()
    await waitFor(() => expect(startMigration).toHaveBeenCalled())
    expect(startMigration.mock.calls[0][2]).toEqual([])
  })

  it('migrates only the users chosen, their mail through this tool by default', async () => {
    await card()
    fireEvent.click(radio('who-some'))
    fireEvent.click(screen.getByTestId('pick-failed'))       // zane, the one failed user
    expect(screen.getByTestId('migrate-start')).toHaveTextContent('Migrate 1 chosen person…')
    fireEvent.click(screen.getByTestId('migrate-start'))
    expect(await screen.findByTestId('who-summary')).toHaveTextContent('1 chosen person: zane@source.example.com')
    expect(radio('mail-by-engine')).toBeChecked()
    reasonAndConfirm()
    await waitFor(() => expect(startMigration).toHaveBeenCalled())
    const call = startMigration.mock.calls[0]
    expect(call[2]).toEqual(['zane@source.example.com'])
    expect(call[5]).toBe('engine')
  })

  it('opens short: the options stay folded until asked for', async () => {
    await card()
    fireEvent.click(screen.getByTestId('migrate-start'))
    const more = await screen.findByTestId('run-more-options')
    expect(more).toHaveTextContent('More options')
    expect(screen.getByText('Who moves the mail?')).not.toBeVisible()
    fireEvent.click(more)
    await waitFor(() => expect(screen.getByText('Who moves the mail?')).toBeVisible())
  })

  it('says plainly what Split means for chosen users, and still allows it', async () => {
    await card()
    fireEvent.click(radio('who-some'))
    fireEvent.click(screen.getByTestId('pick-failed'))
    fireEvent.click(screen.getByTestId('migrate-start'))
    await screen.findByTestId('who-summary')
    expect(screen.queryByTestId('who-dms-warning')).toBeNull()
    fireEvent.click(radio('mail-by-split'))
    expect(screen.getByTestId('who-dms-warning')).toHaveTextContent('does not start on its own')
  })

  it('can repair the links in mail and events already copied for the chosen users', async () => {
    setFullView(true)
    await card()
    fireEvent.click(screen.getByRole('tab', { name: 'Migrate' }))
    fireEvent.click(radio('who-some'))
    fireEvent.click(screen.getByTestId('pick-failed'))
    fireEvent.click(within(screen.getByTestId('redo-links')).getByRole('checkbox'))
    fireEvent.click(screen.getByTestId('migrate-start'))
    await screen.findByTestId('who-summary')
    reasonAndConfirm()
    await waitFor(() => expect(startMigration).toHaveBeenCalled())
    expect(startMigration.mock.calls[0][10]).toBe(true)
    setFullView(false)
  })

  it('does not repair links unless asked', async () => {
    await card()
    fireEvent.click(radio('who-some'))
    fireEvent.click(screen.getByTestId('pick-failed'))
    fireEvent.click(screen.getByTestId('migrate-start'))
    await screen.findByTestId('who-summary')
    reasonAndConfirm()
    await waitFor(() => expect(startMigration).toHaveBeenCalled())
    expect(startMigration.mock.calls[0][10]).toBe(false)
  })

  it('offers the users who are not finished in one click', async () => {
    await card()
    fireEvent.click(radio('who-some'))
    expect(screen.getByTestId('pick-not-done')).toHaveTextContent('Add the 1 not finished')
  })

  it('cannot start with nobody chosen', async () => {
    await card()
    fireEvent.click(radio('who-some'))
    expect(screen.getByTestId('migrate-start')).toBeDisabled()
  })

  it('is where the Migrations list sends ?run=full, highlighted, with no dialog over it', async () => {
    fetchMigrationDetail.mockResolvedValue(detail())
    render(
      <MemoryRouter initialEntries={['/migrations/7?run=full']}>
        <Routes><Route path="/migrations/:accountId" element={<MigrationDetail />} /></Routes>
      </MemoryRouter>,
    )
    expect(await screen.findByTestId('migrate-card')).toHaveAttribute('data-highlighted', 'true')
    expect(screen.queryByRole('dialog')).toBeNull()
  })
})

describe('MigrationDetail: what a split run says about itself', () => {
  beforeEach(() => { vi.clearAllMocks() })

  it('says plainly that mail is waiting for the DMS, and where to start it', async () => {
    show(detail({ progress: { users: 201, done: 201, running: 0, failed: 0, pending: 0, items: 12000,
                              itemsFailed: 0, itemsSkipped: 3, itemsDeferred: 349560 } }))
    const alert = await screen.findByTestId('awaiting-dms')
    expect(alert).toHaveTextContent('349,560 email(s) are waiting')
    expect(alert).toHaveTextContent('not on the target yet')
    expect(alert).toHaveTextContent('after this run has finished')
    expect(screen.getByTestId('to-services')).toBeInTheDocument()
  })

  it('shows deferred mail as its own figure, never folded into skipped', async () => {
    show(detail({ progress: { users: 201, done: 201, running: 0, failed: 0, pending: 0, items: 12000,
                              itemsFailed: 0, itemsSkipped: 3, itemsDeferred: 349560 } }))
    expect(await screen.findByTestId('stat-itemsdeferred')).toHaveTextContent('349,560')
    expect(screen.getByTestId('stat-itemsskipped')).toHaveTextContent('3')
    expect(screen.getByTestId('stat-itemsskipped')).not.toHaveTextContent('349,560')
  })

  it('shows the link mail the engine wrote beside what the DMS owes and has delivered', async () => {
    show(detail({ progress: { users: 4, done: 4, running: 0, failed: 0, pending: 0, items: 100,
                              itemsFailed: 0, itemsSkipped: 0, itemsDeferred: 900,
                              mailWithLinks: 120, mailDelivered: 30 } }))
    expect(await screen.findByTestId('stat-mailwithlinks')).toHaveTextContent('120')
    expect(screen.getByTestId('stat-itemsdeferred')).toHaveTextContent('900')
    expect(screen.getByTestId('stat-maildelivered')).toHaveTextContent('30')
  })

  it('says nothing about the DMS when nothing is waiting for it', async () => {
    show(detail())
    await screen.findByTestId('stat-users')
    expect(screen.queryByTestId('awaiting-dms')).toBeNull()
    expect(screen.queryByTestId('stat-itemsdeferred')).toBeNull()
  })

  it('says which pass an ordered run is on, so 300 of 300 done is not misread', async () => {
    show(detail({ running: true, run: { pass: 2, of: 3, services: ['gmail'] } }))
    const chip = await screen.findByTestId('run-pass')
    expect(chip).toHaveTextContent('Pass 2 of 3')
    expect(chip).toHaveTextContent('gmail')
    expect(chip).toHaveTextContent('finished the earlier passes')
  })

  it('shows no pass when nothing ordered is running', async () => {
    show(detail({ run: null }))
    await screen.findByTestId('stat-users')
    expect(screen.queryByTestId('run-pass')).toBeNull()
  })
})


/*
 * Quick migrate: a small slice of each user's data, small enough to check one to one.
 * What must hold: it asks the server for a SAMPLE, always through the engine (a
 * sample handed to the DMS could not be compared), names its users on the SOURCE
 * tenant, and refuses a nonsense limit before anything is sent.
 */
describe('MigrationDetail: quick migrate', () => {
  beforeEach(() => { vi.clearAllMocks(); startMigration.mockResolvedValue({ ok: true, actionId: 1, detail: 'started' }) })

  const open = async () => {
    show(detail())
    fireEvent.click(await screen.findByTestId('run-quick'))
    await screen.findByText(/Quick migrate from/)
  }
  const send = async () => {
    fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'sample check' } })
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
  }
  const field = (id: string) => screen.getByTestId(id) as HTMLInputElement

  it('offers a few users to start with, so one click is a small run', async () => {
    await open()
    expect(field('quick-users').value).toBe('zane@source.example.com, ada@source.example.com')
    expect(field('quick-limit').value).toBe('20')
  })

  it('asks the server for a sample through the engine, for the users and services chosen', async () => {
    await open(); await send()
    await waitFor(() => expect(startMigration).toHaveBeenCalled())
    const [, services, users, dry, account, mode, sample] = startMigration.mock.calls[0]
    // Not Chat: naming it counts as the client having asked for it (lesson 218).
    expect(services).toEqual(['drive', 'gmail', 'calendar', 'contacts', 'tasks'])
    expect(users).toEqual(['zane@source.example.com', 'ada@source.example.com'])
    expect([dry, account, mode, sample]).toEqual([false, 7, 'engine', 20])
  })

  it('checks Chat too once it is ticked', async () => {
    await open()
    fireEvent.click(screen.getByTestId('quick-svc-chat'))
    await send()
    await waitFor(() => expect(startMigration).toHaveBeenCalled())
    expect(startMigration.mock.calls[0][1]).toContain('chat')
  })

  it('takes a bare name as the address on the SOURCE tenant', async () => {
    await open()
    fireEvent.change(field('quick-users'), { target: { value: 'george, ivan@elsewhere.com' } })
    await send()
    await waitFor(() => expect(startMigration).toHaveBeenCalled())
    expect(startMigration.mock.calls[0][2]).toEqual(['george@source.example.com', 'ivan@elsewhere.com'])
  })

  it('sends the limit and services as changed', async () => {
    await open()
    fireEvent.change(field('quick-limit'), { target: { value: '5' } })
    fireEvent.click(screen.getByTestId('quick-svc-gmail'))
    await send()
    await waitFor(() => expect(startMigration).toHaveBeenCalled())
    expect(startMigration.mock.calls[0][6]).toBe(5)
    expect(startMigration.mock.calls[0][1]).not.toContain('gmail')
  })

  it('can run the quick check in the mode the real run will use', async () => {
    await open()
    fireEvent.click(screen.getByTestId('quick-transfer-server-side').querySelector('input')!)
    await send()
    await waitFor(() => expect(startMigration).toHaveBeenCalled())
    expect(startMigration.mock.calls[0][8]).toBe('server_side')
  })

  it('leaves the transfer mode to the server unless one is chosen', async () => {
    await open(); await send()
    await waitFor(() => expect(startMigration).toHaveBeenCalled())
    expect(startMigration.mock.calls[0][8]).toBeUndefined()
  })

  it('says blank means every user, and creates accounts', async () => {
    await open()
    expect(screen.getByText(/Blank means EVERY user/)).toBeInTheDocument()
    expect(screen.getByText(/licences/)).toBeInTheDocument()
  })

  it('says the users are left unfinished, so a full migration still copies the rest', async () => {
    await open()
    expect(screen.getByText(/unfinished/)).toBeInTheDocument()
  })

  it.each(['0', '-3', '1001', '2.5', ''])('refuses %j before anything is sent', async (bad) => {
    await open()
    fireEvent.change(field('quick-limit'), { target: { value: bad } })
    await send()
    expect(await screen.findByText(/whole number from 1 to 1000/)).toBeInTheDocument()
    expect(startMigration).not.toHaveBeenCalled()
  })

  it('refuses no services', async () => {
    await open()
    for (const svc of ['drive', 'gmail', 'calendar', 'contacts', 'tasks']) fireEvent.click(screen.getByTestId(`quick-svc-${svc}`))
    await send()
    expect(await screen.findByText(/Tick at least one service/)).toBeInTheDocument()
    expect(startMigration).not.toHaveBeenCalled()
  })

  it('shows why the server refused it', async () => {
    startMigration.mockResolvedValue({ ok: false, actionId: 1, detail: 'the box is at capacity' })
    await open(); await send()
    expect(await screen.findByText('the box is at capacity')).toBeInTheDocument()
  })

  it('cannot be started while a migration is running', async () => {
    show(detail({ running: true }))
    expect(await screen.findByTestId('run-quick')).toBeDisabled()
  })

  it('puts the saved verification on the page', async () => {
    show(detail())
    expect(await screen.findByTestId('quick-panel')).toHaveTextContent('7')
  })
})


describe('MigrationDetail: repair with nothing failed', () => {
  it('still offers Repair, which puts back modified times a copy did not keep', async () => {
    show(detail({ repair: { accountId: 7, total: 0, families: [], unclassified: 0, error: '' } }))
    const row = await screen.findByTestId('repair-no-failures')
    expect(row).toHaveTextContent('No failures recorded')
    expect(row).toHaveTextContent('modified time')
    expect(screen.getByTestId('run-repair')).toBeEnabled()
  })
})
