import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const cfg = { source: { hasKey: false, domain: '' }, target: { hasKey: false, domain: '' } }
const signins: { adminless: boolean; signedIn: number; people?: object[] } = { adminless: false, signedIn: 0 }
const map = { running: false, mapped: 2, tail: ['Schema initialised at x'], at: null as string | null }
const status = { answer: null as unknown }
const buildIdentityMap = vi.fn()
const startMigration = vi.fn().mockResolvedValue({ ok: true, actionId: 1, detail: '' })
const setCatchUp = vi.fn().mockResolvedValue({ ok: true, actionId: 3, detail: '' })
const startFullSetup = vi.fn().mockResolvedValue({ ok: true, actionId: 2, detail: '' })
const approved = { id: 1, status: 'approved', decided_by: 'sup', decided_at: '2026-12-17T00:00:00Z', requested_by: 'op', requested_at: '2026-12-17T00:00:00Z' }
const consent: { request: unknown } = { request: approved }
const sendConsent = vi.fn().mockResolvedValue({ request: { ...approved, status: 'pending' } })
const setupStatus = { running: false, result: null as null | { ok: boolean; phases: [] }, resultAt: 0 }
let viewed: number | undefined = 7
vi.mock('@/hooks/useViewedAccount', () => ({ useViewedAccount: () => viewed }))
const fetchConsentSpy = vi.fn(() => Promise.resolve(consent))
vi.mock('@/components/SigninsPanel', () => ({ default: () => <div data-testid="signins-panel" /> }))
vi.mock('@/components/SigninFile', () => ({ default: () => <div data-testid="signin-file" /> }))
const metrics = { throughput: { etaSeconds: 7200 as number | null, expectedBytes: 3 * 1024 ** 3 } }
let estimateResult: unknown = { accountId: 7, scan: null }
vi.mock('@/api/controlPlane', () => ({
  fetchTenantConfigStatus: (side: 'source' | 'target') => Promise.resolve(cfg[side]),
  fetchStatus: () => (status.answer ? Promise.resolve(status.answer) : Promise.reject(new Error('no ledger'))),
  fetchIdentityMapStatus: () => Promise.resolve({ ...map }),
  buildIdentityMap: (...a: unknown[]) => buildIdentityMap(...a),
  fetchMetrics: () => Promise.resolve(metrics),
  fetchEstimate: () => Promise.resolve(estimateResult),
  startMigration: (...a: unknown[]) => startMigration(...a),
  setCatchUp: (...a: unknown[]) => setCatchUp(...a),
  startFullSetup: (...a: unknown[]) => startFullSetup(...a),
  fetchFullSetupStatus: () => Promise.resolve(setupStatus),
  fetchConsent: (...a: unknown[]) => (fetchConsentSpy as (...x: unknown[]) => unknown)(...a),
  fetchMe: () => Promise.resolve({ id: 9, migration_id: 12 }),
  migrationOf: (m: { id: number; migration_id?: number }) => m.migration_id ?? m.id,
  sendConsent: (...a: unknown[]) => sendConsent(...a),
}))
let second: { files: number; messages: number } | null = { files: 5, messages: 50 }
vi.mock('@/api/signins', () => ({
  fetchSignins: () => Promise.resolve(signins),
  fetchMigrationMap: () => Promise.resolve({ summary: { people: 3 }, people: [
    { result: 'PENDING', found: { files: 10, messages: 100 } }, { result: 'PENDING', found: second },
    { result: null, found: null }] }),      // an outsider something is shared with
}))

const went = vi.fn()      // to the page that shows how far it is
vi.mock('react-router-dom', async (real) => ({ ...await real<object>(), useNavigate: () => went }))

const store = new Map<string, string>()
vi.stubGlobal('localStorage', { getItem: (k: string) => store.get(k) ?? null,
  setItem: (k: string, v: string) => store.set(k, v), removeItem: (k: string) => store.delete(k) })

import GetStarted, { CLIENT_MESSAGE } from './GetStarted'
const show = () => render(<MemoryRouter><GetStarted /></MemoryRouter>)

describe('GetStarted', () => {
  beforeEach(() => {
    store.clear(); consent.request = approved; sendConsent.mockClear(); startMigration.mockClear()
    viewed = 7; fetchConsentSpy.mockClear()
    cfg.source = { hasKey: false, domain: '' }; cfg.target = { hasKey: false, domain: '' }
    signins.adminless = false; signins.signedIn = 0; signins.people = undefined
    map.mapped = 2; map.at = null; map.tail = ['Schema initialised at x']; status.answer = null
    buildIdentityMap.mockReset().mockImplementation(() => { map.mapped = 2; return Promise.resolve({ ok: true }) })
    startFullSetup.mockClear(); setupStatus.running = false; setupStatus.result = null
  })

  it('opens on the login\'s own migration when no other account is chosen (it waited for ever)', async () => {
    viewed = undefined
    show()
    await waitFor(() => expect(fetchConsentSpy).toHaveBeenCalledWith(12))
    expect(screen.queryByText('Loading…')).toBeNull()
  })

  it('the checklist must be fully ticked and is sent to a supervisor; the steps wait for approval', async () => {
    consent.request = null
    show()
    expect(await screen.findByTestId('consent')).toBeInTheDocument()
    expect(screen.queryByTestId('route-admin')).toBeNull()
    const boxes = screen.getAllByRole('checkbox')
    boxes.slice(1).forEach((b) => fireEvent.click(b))
    expect(screen.getByTestId('consent-send')).toBeDisabled()
    fireEvent.click(boxes[0])
    fireEvent.click(screen.getByTestId('consent-send'))
    await waitFor(() => expect(sendConsent).toHaveBeenCalled())
    const items = sendConsent.mock.calls[0][1] as { ticked: boolean }[]
    expect(items.length).toBe(boxes.length)
    expect(items.every((i) => i.ticked)).toBe(true)
    expect(await screen.findByTestId('consent-pending')).toBeInTheDocument()
    expect(screen.queryByTestId('route-admin')).toBeNull()
  })

  it('offers the message for the client and copies it', async () => {
    consent.request = null
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    show()
    expect(await screen.findByTestId('client-message')).toHaveTextContent('Nothing in your current Workspace is changed or deleted')
    fireEvent.click(screen.getByTestId('copy-client-message'))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(expect.stringContaining('Please reply to confirm')))
    expect(await screen.findByText('Copied')).toBeInTheDocument()
  })

  it('a disapproval shows the supervisor\'s reason above the checklist', async () => {
    consent.request = { ...approved, status: 'disapproved', decision_note: 'storage not checked' }
    show()
    expect(await screen.findByTestId('consent-disapproved')).toHaveTextContent('storage not checked')
  })

  it('asks about admin access first and shows only that route', async () => {
    show()
    fireEvent.click(await screen.findByTestId('route-adminless'))
    expect(screen.getByText(/Connect the client's NEW Workspace/)).toBeInTheDocument()
    expect(screen.queryByText(/Connect the client's old Workspace/)).toBeNull()
    expect(screen.getByTestId('start')).toBeDisabled()
  })

  it('Connect asks for the admin email and password and runs the full setup for that domain', async () => {
    show()
    fireEvent.click(await screen.findByTestId('route-admin'))
    fireEvent.click(screen.getByTestId('connect-source'))
    fireEvent.change(screen.getByTestId('admin-email-source'), { target: { value: 'admin@old.com' } })
    fireEvent.change(screen.getByTestId('admin-password-source'), { target: { value: 'pw' } })
    setupStatus.running = true
    fireEvent.click(screen.getByTestId('connect-go-source'))
    await waitFor(() => expect(startFullSetup).toHaveBeenCalledWith(
      'connected from Get started (source)', 'source', 'old.com', 'admin@old.com', 'pw', { dryRun: false }))
    expect(await screen.findByTestId('connecting-source')).toBeInTheDocument()
    setupStatus.running = false
  })

  it('knows the admin route when the old side is already connected, and starts when both are', async () => {
    cfg.source = { hasKey: true, domain: 'old.com' }; cfg.target = { hasKey: true, domain: 'new.com' }
    show()
    expect(await screen.findByText("Yes: Bitport will use the client's admin sign-in.")).toBeInTheDocument()
    expect(await screen.findByText('15')).toBeInTheDocument()       // files found
    expect(screen.getByTestId('found')).toHaveTextContent('2Users')  // not the outsider
    expect(buildIdentityMap).not.toHaveBeenCalled()                  // the list is there
    expect(await screen.findByText('about 2h 0m')).toBeInTheDocument()
    expect(screen.getByText('3 GB')).toBeInTheDocument()
    await waitFor(() => expect(screen.getByTestId('start')).toBeEnabled())
    fireEvent.click(screen.getByTestId('start'))
    await waitFor(() => expect(startMigration).toHaveBeenCalledWith('started from Get started', ['all'], [], false, 7))
  })

  // Nobody was asked, and nothing that changed afterwards ever arrived by itself (lesson 278).
  it('has what is new brought over every half hour from the start, unless somebody chose Off', async () => {
    cfg.source = { hasKey: true, domain: 'old.com' }; cfg.target = { hasKey: true, domain: 'new.com' }
    const start = async (off: boolean) => {
      startMigration.mockClear(); setCatchUp.mockClear()
      const { unmount } = show()
      await waitFor(() => expect(screen.getByTestId('start')).toBeEnabled())
      if (off) fireEvent.change(screen.getByTestId('keep-up'), { target: { value: '0' } })
      fireEvent.click(screen.getByTestId('start'))
      await waitFor(() => expect(startMigration).toHaveBeenCalledTimes(1))
      await waitFor(() => expect(went).toHaveBeenCalled())
      unmount(); went.mockClear()
      return setCatchUp.mock.calls
    }
    expect(await start(false)).toEqual([[7, 0.5, 'chosen in Get started']])
    expect(await start(true)).toEqual([])
  })

  it('before any run, the time comes from the scan at this system\'s own measured speed', async () => {
    cfg.source = { hasKey: true, domain: 'old.com' }; cfg.target = { hasKey: true, domain: 'new.com' }
    metrics.throughput = { etaSeconds: null, expectedBytes: 0 }
    estimateResult = { accountId: 7, scan: { users: 2, files: 15, folders: 1, bytes: 5 * 1024 ** 3, messages: 150 },
      hours: { drive: 1.5, mail: 2.0, total: 3.5 }, basis: { migrations: 21, itemsPerHour: 33588, imports: 5, emailsPerHour: 5093 } }
    show()
    expect(await screen.findByText('about 3h 30m')).toBeInTheDocument()
    expect(screen.getByText('5 GB')).toBeInTheDocument()
    expect(screen.getByTestId('estimate-basis')).toHaveTextContent('past migrations (21) and email imports (5)')
    metrics.throughput = { etaSeconds: 7200, expectedBytes: 3 * 1024 ** 3 }; estimateResult = { accountId: 7, scan: null }
  })

  it('says what each route needs, in plain words', async () => {
    cfg.source = { hasKey: true, domain: 'old.com' }; cfg.target = { hasKey: true, domain: 'new.com' }
    show()
    const needs = await screen.findByTestId('needs')
    expect(needs).toHaveTextContent('as a super administrator, once for the old Workspace and once for the new one')
    expect(needs).toHaveTextContent('Nothing from the people themselves.')
    expect(needs).not.toHaveTextContent('clicks Allow')
  })

  it('adminless is ready once the new side is connected and someone signed in', async () => {
    cfg.target = { hasKey: true, domain: 'new.com' }; signins.adminless = true; signins.signedIn = 1
    show()
    expect(await screen.findByText("No: each of the client's people will sign in once instead.")).toBeInTheDocument()
    expect(screen.getByTestId('needs')).toHaveTextContent('Each person on the old Workspace signs in once and clicks Allow')
    await waitFor(() => expect(screen.getByTestId('start')).toBeEnabled())
    // The link is tried with one person first, and nothing beside Start said that it would begin with that one (lesson 294).
    expect(screen.getByText(/It starts with the one person who signed in\. When somebody signs in later, Bitport tells you/)).toBeInTheDocument()
  })

  // Nothing on this page made the list: nobody was counted, and Start was refused with a button that is on another page (lesson 234).
  it('makes the list of people by itself once both sides are connected', async () => {
    cfg.source = { hasKey: true, domain: 'old.com' }; cfg.target = { hasKey: true, domain: 'new.com' }; map.mapped = 0
    show()
    await waitFor(() => expect(buildIdentityMap).toHaveBeenCalledWith(expect.any(String), true, 7))
    await waitFor(() => expect(screen.getByTestId('start')).toBeEnabled())
    expect(screen.queryByText(/who signed in/)).toBeNull()      // with an administrator nobody signs in themselves
    expect(buildIdentityMap).toHaveBeenCalledTimes(1)
  })

  it('says why the list could not be made, once, and tries again when asked', async () => {
    cfg.source = { hasKey: true, domain: 'old.com' }; cfg.target = { hasKey: true, domain: 'new.com' }; map.mapped = 0
    map.tail = ['Google did not answer']
    buildIdentityMap.mockReset().mockResolvedValue({ ok: true })
    show()
    expect(await screen.findByTestId('list-error')).toHaveTextContent('Google did not answer')
    expect(screen.getByTestId('start')).toBeDisabled()
    expect(buildIdentityMap).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(buildIdentityMap).toHaveBeenCalledTimes(2))
  })

  it('takes in who signed in since the list was made, and nobody taken off it by hand', async () => {
    cfg.target = { hasKey: true, domain: 'new.com' }; signins.adminless = true; signins.signedIn = 2; map.at = '2026-12-31T10:00:00Z'
    signins.people = [{ user: 'ann@old.com', signedIn: true, status: null, since: '2026-12-31T09:00:00+00:00' }]      // taken off
    const { unmount } = show()
    await waitFor(() => expect(screen.getByTestId('start')).toBeEnabled())
    expect(buildIdentityMap).not.toHaveBeenCalled()
    unmount()
    signins.people.push({ user: 'bob@old.com', signedIn: true, status: null, since: '2026-12-31T11:00:00+00:00' })
    show()
    await waitFor(() => expect(buildIdentityMap).toHaveBeenCalled())
  })

  it('says who is not counted yet, so what is there is not taken for all of it', async () => {
    cfg.source = { hasKey: true, domain: 'old.com' }; cfg.target = { hasKey: true, domain: 'new.com' }; second = null
    const { unmount } = show()
    expect(await screen.findByText('Without one person, not counted yet.')).toBeInTheDocument()
    unmount(); second = { files: 5, messages: 50 }
    show()
    expect(await screen.findByText('15')).toBeInTheDocument()
    expect(screen.queryByText(/not counted yet/)).toBeNull()
  })

  it('people who only wait on the list are not a start', async () => {
    cfg.source = { hasKey: true, domain: 'old.com' }; cfg.target = { hasKey: true, domain: 'new.com' }
    const waiting = { headline: { state: 'attention', text: '' }, accounts: { total: 2, waiting: 2 }, counts: { files: 0, folders: 0, emails: 0 } }
    status.answer = waiting
    metrics.throughput = { etaSeconds: null, expectedBytes: 0 }
    const { unmount } = show()
    await waitFor(() => expect(screen.getByTestId('start')).toBeEnabled())
    expect(screen.getByTestId('found')).toHaveTextContent('shown once the migration starts')
    unmount()
    status.answer = { ...waiting, accounts: { total: 2, waiting: 1 } }
    show()
    expect(await screen.findByText('See progress')).toBeInTheDocument()
    await waitFor(() => expect(screen.getByTestId('found')).not.toHaveTextContent('Time to migrate'))
    metrics.throughput = { etaSeconds: 7200, expectedBytes: 3 * 1024 ** 3 }
  })

  it('without an admin the steps to the sign-in file come after the new side', async () => {
    store.set('bitport.getStarted.route', 'adminless')
    const { unmount } = show()
    expect(await screen.findByText('Do step 2 first.')).toBeInTheDocument()
    expect(screen.queryByTestId('signin-file')).toBeNull()
    unmount()
    cfg.target = { hasKey: true, domain: 'new.com' }
    show()
    expect(await screen.findByTestId('signin-file')).toBeInTheDocument()
  })

  it('asks the client about Google Chat, which is migrated only when they want it (lesson 218)', () => {
    expect(CLIENT_MESSAGE).toMatch(/Google Chat conversations are migrated only if you ask for them\..*please tell us before we start/)
  })
})
