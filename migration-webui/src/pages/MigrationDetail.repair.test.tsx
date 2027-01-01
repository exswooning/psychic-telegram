import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import MigrationDetail from './MigrationDetail'
import { setFullView } from '@/components/WorkspaceContext'

const fetchMigrationDetail = vi.fn()
const runRepair = vi.fn()

vi.mock('@/components/RunReports', () => ({ default: () => null }))
vi.mock('@/components/SharingPanel', () => ({ default: () => null }))
vi.mock('@/components/RunPhasesCard', () => ({ default: () => null }))
vi.mock('@/components/QuickVerification', () => ({ default: () => null }))
vi.mock('@/components/CopySafetyCard', () => ({ default: () => null }))
vi.mock('@/components/ParityGateCard', () => ({ default: () => null }))
vi.mock('@/components/OneToOneSummary', () => ({ default: () => null }))
vi.mock('@/api/controlPlane', () => ({
  fetchDmsPerUser: () => Promise.resolve({ at: null, users: [] }),
  fetchSourceGuard: () => Promise.resolve({ snapshotTakenAt: null, snapshotUsers: 0, latest: null }),
  runSourceGuard: () => Promise.resolve({ ok: true, actionId: 1, detail: '' }),
  fetchUserProfiles: () => Promise.resolve({ profiles: [] }),
  startUserProfileSync: () => Promise.resolve({ ok: true, actionId: 1, detail: '' }),
  fetchMigrationDetail: (...a: unknown[]) => fetchMigrationDetail(...a),
  runRepair: (...a: unknown[]) => runRepair(...a),
  startDelta: vi.fn(),
  startMigration: vi.fn(),
}))
vi.mock('@/components/ReasonCodeDialog', () => ({ default: () => null }))
vi.mock('react-router-dom', () => ({
  useParams: () => ({ accountId: '7' }),
  useNavigate: () => vi.fn(),
  useSearchParams: () => [new URLSearchParams(), vi.fn()],
}))

/**
 * A failure total is not a diagnosis. Live, 119,600 failures were one real
 * bug plus two families describing states that had since stopped being true
 * — about six times the number that actually needed anybody.
 *
 * The survey rides inside the detail payload rather than arriving from its
 * own request. Fetched separately it drifted: the header read 382 failures
 * while the panel beside it read 383, because the two requests landed
 * seconds apart on a run producing failures continuously. Both were correct;
 * together they read as a bug.
 */
const survey = (over: Record<string, unknown> = {}) => ({
  accountId: 7,
  total: 119600,
  unclassified: 394,
  error: '',
  families: [
    {
      key: 'acl_no_account', count: 58642,
      label: 'share grants refused — the person had no account at the time',
      fix: 'resolvable now',
    },
    {
      key: 'gmail_invalid_label', count: 32967,
      label: 'emails rejected — label pointed at a deleted mailbox',
      fix: 'retried on the next migration',
    },
  ],
  ...over,
})

const detail = (over: Record<string, unknown> = {}) => ({
  accountId: 7,
  sourceDomain: 'a.com',
  targetDomain: 'b.com',
  running: false,
  error: '',
  progress: {
    users: 201, done: 200, running: 0, pending: 0, failed: 0, blocked: 0,
    items: 818000, itemsFailed: 119600, itemsSkipped: 0,
  },
  items: [], failures: [], users: [], failedUsers: [], skipped: [],
  repair: survey(),
  ...over,
})

describe('MigrationDetail repair panel', () => {
  beforeEach(() => {
    fetchMigrationDetail.mockReset()
    runRepair.mockReset()
  })

  it('breaks the failure total into named causes', async () => {
    fetchMigrationDetail.mockResolvedValue(detail())
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('repair-panel')).toBeTruthy())
    expect(screen.getByTestId('repair-acl_no_account').textContent)
      .toContain('58,642')
    expect(screen.getByTestId('repair-gmail_invalid_label').textContent)
      .toContain('retried on the next migration')
  })

  it('shows what is not classified rather than hiding it', async () => {
    // A survey that only counts what it recognises reports a friendlier
    // number than the truth.
    fetchMigrationDetail.mockResolvedValue(detail())
    render(<MigrationDetail />)
    await waitFor(() =>
      expect(screen.getByTestId('repair-unclassified')).toBeTruthy())
    expect(screen.getByTestId('repair-unclassified').textContent).toContain('394')
  })

  it('agrees with the headline failure count', async () => {
    // The whole reason the survey moved into this payload: two totals on one
    // screen, read at different instants, disagreeing by one.
    fetchMigrationDetail.mockResolvedValue(detail({
      progress: {
        users: 201, done: 0, running: 48, pending: 153, failed: 0, blocked: 0,
        items: 54293, itemsFailed: 383, itemsSkipped: 55075,
      },
      repair: survey({ total: 383, unclassified: 25, families: [
        { key: 'acl_no_account', count: 85, label: 'no account at the time',
          fix: 'resolvable now' },
        { key: 'acl_quota', count: 273, label: 'rate limits',
          fix: 'checked against the target' },
      ] }),
    }))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('repair-panel')).toBeTruthy())
    expect(screen.getByTestId('stat-itemsfailed').textContent).toContain('383')
    expect(screen.getByTestId('repair-panel').textContent).toContain('383')
  })

  it('offers the repair button when nothing is running', async () => {
    fetchMigrationDetail.mockResolvedValue(detail())
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('run-repair')).toBeTruthy())
    expect(screen.getByTestId('run-repair').hasAttribute('disabled')).toBe(false)
  })

  it('disables it while a migration is running, and says why', async () => {
    // Repair runs automatically at the end; racing the run that is still
    // writing those rows is not useful.
    fetchMigrationDetail.mockResolvedValue(detail({ running: true }))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('run-repair')).toBeTruthy())
    const btn = screen.getByTestId('run-repair')
    expect(btn.hasAttribute('disabled')).toBe(true)
    expect(btn.textContent).toContain('when the migration finishes')
  })

  it('shows no panel when there is nothing to repair', async () => {
    fetchMigrationDetail.mockResolvedValue(detail({
      repair: survey({ total: 0, families: [], unclassified: 0 }),
    }))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('users-table')).toBeTruthy())
    expect(screen.queryByTestId('repair-panel')).toBeNull()
  })

  it('survives the survey being absent from the payload', async () => {
    fetchMigrationDetail.mockResolvedValue(detail({ repair: undefined }))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('users-table')).toBeTruthy())
    expect(screen.queryByTestId('repair-panel')).toBeNull()
  })
})

describe('MigrationDetail flags broken folder shares', () => {
  beforeEach(() => { fetchMigrationDetail.mockReset() })

  it('calls out folder shares separately from the total', async () => {
    // Sharing is folder-derived, so a failed folder grant gates every file
    // inside it. 147 folders once accounted for 1,050 inaccessible files
    // while sitting in the same total as 142 single-file failures.
    fetchMigrationDetail.mockResolvedValue(detail({
      repair: survey({
        brokenFolders: { folders: 147, grants: 265, files_behind: 1050 },
      }),
    }))
    render(<MigrationDetail />)
    await waitFor(() =>
      expect(screen.getByTestId('broken-folders')).toBeTruthy())
    const t = screen.getByTestId('broken-folders').textContent || ''
    expect(t).toContain('147')
    expect(t).toContain('1,050')
    expect(t).toContain('folders first')
  })

  it('agrees in number with the folder count, not the file count', async () => {
    // "inside it" refers to the FOLDER. Keying the pronoun off the file
    // count produced "1 folder share failed, and 60 files inside them".
    fetchMigrationDetail.mockResolvedValue(detail({
      repair: survey({
        brokenFolders: { folders: 1, grants: 2, files_behind: 60 },
      }),
    }))
    render(<MigrationDetail />)
    await waitFor(() =>
      expect(screen.getByTestId('broken-folders')).toBeTruthy())
    const t = screen.getByTestId('broken-folders').textContent || ''
    expect(t).toContain('1 folder share failed')
    expect(t).toContain('inside it')
    expect(t).not.toContain('inside them')
  })

  it('says nothing when no folder share failed', async () => {
    fetchMigrationDetail.mockResolvedValue(detail({
      repair: survey({
        brokenFolders: { folders: 0, grants: 0, files_behind: 0 },
      }),
    }))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('repair-panel')).toBeTruthy())
    expect(screen.queryByTestId('broken-folders')).toBeNull()
  })

  it('survives the field being absent entirely', async () => {
    fetchMigrationDetail.mockResolvedValue(detail())
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('repair-panel')).toBeTruthy())
    expect(screen.queryByTestId('broken-folders')).toBeNull()
  })
})

describe('MigrationDetail reports what was skipped', () => {
  beforeEach(() => { fetchMigrationDetail.mockReset() })

  it('shows skipped items alongside migrated and failed', async () => {
    // 56,975 items on a live tenant were neither migrated nor failed, and
    // the page showed nothing between those two numbers.
    fetchMigrationDetail.mockResolvedValue(detail({
      progress: {
        users: 201, done: 201, running: 0, pending: 0, failed: 0, blocked: 0,
        items: 818000, itemsFailed: 422, itemsSkipped: 56975,
      },
    }))
    render(<MigrationDetail />)
    await waitFor(() =>
      expect(screen.getByTestId('stat-itemsskipped')).toBeTruthy())
    expect(screen.getByTestId('stat-itemsskipped').textContent)
      .toContain('56,975')
  })

  it('says how many files moved, how many wait between the moves, and how many came back', async () => {
    fetchMigrationDetail.mockResolvedValue(detail({
      items: [{ type: 'file', count: 12 }],
      moves: { moved: 10, waiting: 2, movedBack: 1 },
    }))
    render(<MigrationDetail />)
    const line = await screen.findByTestId('moves')
    expect(line).toHaveTextContent('Moved, not copied: 10 files left')
    expect(line).toHaveTextContent('2 out of the source, not yet in place — the next run finishes them')
    expect(line).toHaveTextContent('1 moved back')
  })

  it('says nothing about moves when nothing ever moved', async () => {
    fetchMigrationDetail.mockResolvedValue(detail({ items: [{ type: 'file', count: 12 }] }))
    render(<MigrationDetail />)
    await screen.findByTestId('item-file')
    expect(screen.queryByTestId('moves')).toBeNull()
  })

  it('names each file Bitport could not move, for a person', async () => {
    fetchMigrationDetail.mockResolvedValue(detail({
      uncopyableCount: 3,
      uncopyable: [
        { user: 'f@tenanta.com', sourceId: 'site1', name: 'Team site', status: 'SKIPPED_UNEXPORTABLE',
          reason: 'no export mapping for application/vnd.google-apps.site' },
        { user: 'f@tenanta.com', sourceId: 'map1', name: '', status: 'SKIPPED_UNEXPORTABLE', reason: '' },
        { user: 'f@tenanta.com', sourceId: 'vm1', name: 'disk.vmdk', status: 'OVER_DAILY_CAP',
          reason: '800 GB, more than one account may copy in a day, and Google refused it even from '
            + 'an account with nothing charged to it today. Tried as f@tenanta.com. To move it by hand…' },
      ],
    }))
    render(<MigrationDetail />)
    const panel = await screen.findByTestId('uncopyable-panel')
    expect(panel).toHaveTextContent('A person has to look at these (3)')
    expect(panel).toHaveTextContent('Team site — f@tenanta.com — no export mapping')
    // Only the first sentence: the account's address has full stops in it.
    expect(panel).toHaveTextContent('disk.vmdk — f@tenanta.com — 800 GB, more than one account may '
      + 'copy in a day, and Google refused it even from an account with nothing charged to it today')
    expect(panel).not.toHaveTextContent('Tried as')
    expect(screen.getByText('Team site').closest('a')?.getAttribute('href'))
      .toBe('https://drive.google.com/open?id=site1')
  })

  it('says before a run what only a person can move, and after it which forms to relink', async () => {
    fetchMigrationDetail.mockResolvedValue(detail({
      handWork: { scanned: 2, totals: { site: 1, map: 2, earth: 18, jam: 0, form: 1, oversized: 0 },
                  users: [{ user: 'u@a.com', site: 1, map: 2, jam: 0, form: 1, oversized: 0 }] },
      relink: [{ user: 'u@a.com', formName: 'Signup', formTargetId: 'TF', sheetName: 'Signup (Responses)', sheetTargetId: 'TS' }],
    }))
    render(<MigrationDetail />)
    expect(await screen.findByTestId('hand-map')).toHaveTextContent('My Maps: 2 — no API at all')
    expect(screen.getByTestId('hand-earth')).toHaveTextContent('Google Earth projects: 18 — Google offers no way to migrate one')
    expect(screen.queryByTestId('hand-jam')).toBeNull()
    // Bitport has linked the new form itself since October when it can sign in as the new Workspace's admin.
    expect(screen.getByTestId('hand-form')).toHaveTextContent('Bitport links the new form to it when it keeps an admin sign-in')
    expect(screen.getByText(/The next check sees the link and takes the form off this list/)).toBeInTheDocument()
    expect(screen.getByText('Signup').closest('a')?.getAttribute('href')).toBe('https://docs.google.com/forms/d/TF/edit')
    expect(screen.getByText('Signup (Responses)').closest('a')?.getAttribute('href'))
      .toBe('https://docs.google.com/spreadsheets/d/TS/edit')
  })

  it('breaks the skips down by reason', async () => {
    fetchMigrationDetail.mockResolvedValue(detail({
      skipped: [
        { status: 'SKIPPED_GRANTEE_RECREATED', count: 55316 },
        { status: 'SKIPPED_IS_DRAFT', count: 1284 },
      ],
    }))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('skipped-panel')).toBeTruthy())
    expect(screen.getByTestId('skip-SKIPPED_IS_DRAFT').textContent)
      .toContain('1,284')
  })

  it('does not colour a skip as a failure', async () => {
    // Folding decisions into the failure count is how a clean run teaches
    // people to ignore red.
    fetchMigrationDetail.mockResolvedValue(detail({
      skipped: [{ status: 'SKIPPED_IS_DRAFT', count: 12 }],
    }))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('skipped-panel')).toBeTruthy())
    expect(screen.getByTestId('skipped-panel')
      .querySelector('.MuiChip-colorError')).toBeNull()
  })

  it('shows no skip panel when nothing was skipped', async () => {
    fetchMigrationDetail.mockResolvedValue(detail({ skipped: [] }))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('users-table')).toBeTruthy())
    expect(screen.queryByTestId('skipped-panel')).toBeNull()
  })
})

describe('MigrationDetail says how old its numbers are', () => {
  beforeEach(() => { fetchMigrationDetail.mockReset(); setFullView(true) })
  afterEach(() => setFullView(false))

  it('shows the age of a cached payload', async () => {
    // The payload is served from a 15s server cache. On a run moving 40
    // items a second that is a ~600-item gap against the ledger, and
    // unlabelled it reads as the counters being stuck.
    const twelveAgo = new Date(Date.now() - 12_000).toISOString()
    fetchMigrationDetail.mockResolvedValue(detail({ asOf: twelveAgo }))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('as-of')).toBeTruthy())
    expect(screen.getByTestId('as-of').textContent).toMatch(/1[0-9]s ago/)
  })

  it('says "just now" for a fresh payload', async () => {
    fetchMigrationDetail.mockResolvedValue(
      detail({ asOf: new Date().toISOString() }))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('as-of')).toBeTruthy())
    expect(screen.getByTestId('as-of').textContent).toContain('just now')
  })

  it('shows nothing when the server did not stamp it', async () => {
    fetchMigrationDetail.mockResolvedValue(detail())
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('users-table')).toBeTruthy())
    expect(screen.queryByTestId('as-of')).toBeNull()
  })
})

describe('MigrationDetail reports what Repair itself did', () => {
  beforeEach(() => { fetchMigrationDetail.mockReset() })

  const withRun = (over: Record<string, unknown>) => detail({
    repair: survey({
      lastRun: {
        id: 1, startedAt: new Date(Date.now() - 30_000).toISOString(),
        finishedAt: new Date().toISOString(), summary: '', error: '',
        running: false, ...over,
      },
    }),
  })

  it('says what the last repair actually changed', async () => {
    // The pass runs in a background thread and threw its own result away, so
    // a run that re-applied 273 grants looked exactly like one that did
    // nothing: same totals, no message, no log.
    fetchMigrationDetail.mockResolvedValue(withRun({
      summary: '430 failed item(s); 273 grant(s) re-applied in 3 pass(es)',
    }))
    render(<MigrationDetail />)
    await waitFor(() =>
      expect(screen.getByTestId('repair-last-run')).toBeTruthy())
    expect(screen.getByTestId('repair-last-run').textContent)
      .toContain('273 grant(s) re-applied')
  })

  it('marks a run still in flight, and warns the counts are stale', async () => {
    // The totals are counted from the ledger the run is still writing.
    fetchMigrationDetail.mockResolvedValue(withRun({
      finishedAt: null, running: true,
    }))
    render(<MigrationDetail />)
    await waitFor(() =>
      expect(screen.getByTestId('repair-last-run')).toBeTruthy())
    const t = screen.getByTestId('repair-last-run').textContent || ''
    expect(t).toContain('Repair is running')
    expect(t).toContain('before it finishes')
  })

  it('surfaces a repair that crashed instead of staying silent', async () => {
    fetchMigrationDetail.mockResolvedValue(withRun({
      error: 'invalid_grant: token expired',
    }))
    render(<MigrationDetail />)
    await waitFor(() =>
      expect(screen.getByTestId('repair-last-run')).toBeTruthy())
    expect(screen.getByTestId('repair-last-run').textContent)
      .toContain('token expired')
  })

  it('says so plainly when a clean run found nothing to do', async () => {
    fetchMigrationDetail.mockResolvedValue(withRun({ summary: '' }))
    render(<MigrationDetail />)
    await waitFor(() =>
      expect(screen.getByTestId('repair-last-run')).toBeTruthy())
    expect(screen.getByTestId('repair-last-run').textContent)
      .toContain('nothing needed fixing')
  })

  it('shows nothing when Repair has never been pressed', async () => {
    fetchMigrationDetail.mockResolvedValue(detail())
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('repair-panel')).toBeTruthy())
    expect(screen.queryByTestId('repair-last-run')).toBeNull()
  })
})

describe('MigrationDetail names the job that is running', () => {
  beforeEach(() => { fetchMigrationDetail.mockReset() })

  it('names a delta pass and says how long it has been going', async () => {
    // Pressing Run delta changed nothing visible on the page: it moves the
    // same counters a finished migration already left on screen, and the
    // first press finished in one second.
    fetchMigrationDetail.mockResolvedValue(detail({
      running: true,
      activeJobs: [{ jobName: 'delta', pid: 4242,
                     startedAt: new Date(Date.now() - 45_000).toISOString() }],
    }))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('active-job')).toBeTruthy())
    const t = screen.getByTestId('active-job').textContent || ''
    expect(t).toContain('Delta pass')
    expect(t).toMatch(/4[0-9]s ago/)
  })

  it('shows a job with no start time without printing undefined', async () => {
    fetchMigrationDetail.mockResolvedValue(detail({
      running: true,
      activeJobs: [{ jobName: 'migrate', pid: null, startedAt: null }],
    }))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('active-job')).toBeTruthy())
    const t = screen.getByTestId('active-job').textContent || ''
    expect(t).toContain('migrate')
    expect(t).not.toContain('undefined')
    expect(t).not.toContain('null')
  })

  it('shows nothing when the tenant is idle', async () => {
    fetchMigrationDetail.mockResolvedValue(detail({ activeJobs: [] }))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('users-table')).toBeTruthy())
    expect(screen.queryByTestId('active-job')).toBeNull()
  })

  it('survives a server that does not send the field', async () => {
    fetchMigrationDetail.mockResolvedValue(detail())
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('users-table')).toBeTruthy())
    expect(screen.queryByTestId('active-job')).toBeNull()
  })
})

describe('MigrationDetail shows what this run has done', () => {
  beforeEach(() => { fetchMigrationDetail.mockReset() })

  const running = (sinceRun: unknown) => detail({
    running: true,
    activeJobs: [{ jobName: 'delta', pid: 1,
                   startedAt: new Date(Date.now() - 60_000).toISOString() }],
    sinceRun,
  })

  it('separates this run from the cumulative total', async () => {
    // 817,673 items migrated is the whole ledger; a delta moving 1,204
    // items barely shifts it.
    fetchMigrationDetail.mockResolvedValue(running({
      moved: 1204, failed: 12, skipped: 6102, since: '2026-08-26T02:36:57Z',
    }))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('since-run')).toBeTruthy())
    const t = screen.getByTestId('since-run').textContent || ''
    expect(t).toContain('1,204 moved')
    expect(t).toContain('12 failed')
    expect(t).toContain('this run')
  })

  it('does not print zero outcomes as though they were news', async () => {
    fetchMigrationDetail.mockResolvedValue(running({
      moved: 40, failed: 0, skipped: 0, since: '2026-08-26T02:36:57Z',
    }))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('since-run')).toBeTruthy())
    const t = screen.getByTestId('since-run').textContent || ''
    expect(t).toContain('40 moved')
    expect(t).not.toContain('0 failed')
    expect(t).not.toContain('0 unchanged')
  })

  it('shows no run figures when there is no run', async () => {
    fetchMigrationDetail.mockResolvedValue(running(null))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('active-job')).toBeTruthy())
    expect(screen.queryByTestId('since-run')).toBeNull()
  })
})

describe('MigrationDetail can start a full migration', () => {
  beforeEach(() => { fetchMigrationDetail.mockReset() })

  it('offers a full pass when nothing is running', async () => {
    // "Start a new migration" on the list page opens the setup wizard for a
    // NEW tenant pair. After a ledger reset there was no way to re-run an
    // existing migration at all, and a delta would not do it: delta asks
    // the source what changed in a short window.
    fetchMigrationDetail.mockResolvedValue(detail())
    render(<MigrationDetail />)
    // Wait for the LOADED state, not merely for the button to exist. The
    // button renders before the detail fetch resolves, and in that first
    // frame `d` is null, so `disabled={d?.running || fullBusy}` is false --
    // which is what this test asserts. Waiting only for existence therefore
    // passed without ever observing the loaded data, and its sibling below
    // (which expects the opposite) lost the same race whenever the suite
    // was under enough load to delay the microtask. Assert on settled text.
    await waitFor(() =>
      expect(screen.getByTestId('run-full').textContent).toContain('Run full migration'))
    expect(screen.getByTestId('run-full').hasAttribute('disabled')).toBe(false)
  })

  it('disables it while a migration is running', async () => {
    fetchMigrationDetail.mockResolvedValue(detail({ running: true }))
    render(<MigrationDetail />)
    await waitFor(() =>
      expect(screen.getByTestId('run-full').textContent).toContain('migration running'))
    expect(screen.getByTestId('run-full').hasAttribute('disabled')).toBe(true)
  })

  it('sits beside the delta control rather than replacing it', async () => {
    fetchMigrationDetail.mockResolvedValue(detail())
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('run-full')).toBeTruthy())
    expect(screen.getByTestId('run-delta')).toBeTruthy()
  })
})

describe('MigrationDetail shows who is in flight', () => {
  beforeEach(() => { fetchMigrationDetail.mockReset() })

  const running = (users: unknown) => detail({
    running: true,
    progress: {
      users: 201, done: 0, running: 24, pending: 175, failed: 2, blocked: 0,
      items: 130448, itemsFailed: 2, itemsSkipped: 175,
    },
    runningUsers: users,
  })

  const someone = (over: Record<string, unknown> = {}) => ({
    sourceUser: 'george2@source.example.com', items: 7736, lastType: 'file',
    lastAt: new Date(Date.now() - 4000).toISOString(),
    startedAt: new Date(Date.now() - 7_200_000).toISOString(),
    ...over,
  })

  it('names each working user and what it has moved', async () => {
    // done/running/pending sat unchanged for hours while 130,000 items
    // moved, so the page read as stuck.
    fetchMigrationDetail.mockResolvedValue(running([someone()]))
    render(<MigrationDetail />)
    await waitFor(() =>
      expect(screen.getByTestId('running-users')).toBeTruthy())
    const row = screen.getByTestId('running-george2@source.example.com')
    expect(row.textContent).toContain('george2')
    expect(row.textContent).toContain('7,736')
    expect(row.textContent).toContain('file')
  })

  it('says how recently each one wrote, which is what proves it is alive',
     async () => {
    fetchMigrationDetail.mockResolvedValue(running([someone()]))
    render(<MigrationDetail />)
    await waitFor(() =>
      expect(screen.getByTestId('running-users')).toBeTruthy())
    expect(screen.getByTestId('running-george2@source.example.com').textContent)
      .toMatch(/[0-9]+s ago/)
  })

  it('counts the users in flight in its own heading', async () => {
    fetchMigrationDetail.mockResolvedValue(running([
      someone(), someone({ sourceUser: 'b@source.example.com', items: 12 }),
    ]))
    render(<MigrationDetail />)
    await waitFor(() =>
      expect(screen.getByTestId('running-users')).toBeTruthy())
    expect(screen.getByTestId('running-users').textContent)
      .toContain('In flight now (2)')
  })

  it('shows nothing when nothing is in flight', async () => {
    fetchMigrationDetail.mockResolvedValue(running([]))
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('users-table')).toBeTruthy())
    expect(screen.queryByTestId('running-users')).toBeNull()
  })

  it('survives a server that does not send the field', async () => {
    fetchMigrationDetail.mockResolvedValue(detail())
    render(<MigrationDetail />)
    await waitFor(() => expect(screen.getByTestId('users-table')).toBeTruthy())
    expect(screen.queryByTestId('running-users')).toBeNull()
  })
})
