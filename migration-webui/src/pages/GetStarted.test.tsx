import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const cfg = { source: { hasKey: false, domain: '' }, target: { hasKey: false, domain: '' } }
const signins = { adminless: false, signedIn: 0 }
const startMigration = vi.fn().mockResolvedValue({ ok: true, actionId: 1, detail: '' })
const startFullSetup = vi.fn().mockResolvedValue({ ok: true, actionId: 2, detail: '' })
const approved = { id: 1, status: 'approved', decided_by: 'sup', decided_at: '2026-12-17T00:00:00Z', requested_by: 'op', requested_at: '2026-12-17T00:00:00Z' }
const consent: { request: unknown } = { request: approved }
const sendConsent = vi.fn().mockResolvedValue({ request: { ...approved, status: 'pending' } })
const setupStatus = { running: false, result: null as null | { ok: boolean; phases: [] }, resultAt: 0 }
let viewed: number | undefined = 7
vi.mock('@/hooks/useViewedAccount', () => ({ useViewedAccount: () => viewed }))
const fetchConsentSpy = vi.fn(() => Promise.resolve(consent))
vi.mock('@/components/SigninsPanel', () => ({ default: () => <div data-testid="signins-panel" /> }))
const metrics = { throughput: { etaSeconds: 7200 as number | null, expectedBytes: 3 * 1024 ** 3 } }
let estimateResult: unknown = { accountId: 7, scan: null }
vi.mock('@/api/controlPlane', () => ({
  fetchTenantConfigStatus: (side: 'source' | 'target') => Promise.resolve(cfg[side]),
  fetchStatus: () => Promise.reject(new Error('no ledger')),
  fetchMetrics: () => Promise.resolve(metrics),
  fetchEstimate: () => Promise.resolve(estimateResult),
  startMigration: (...a: unknown[]) => startMigration(...a),
  startFullSetup: (...a: unknown[]) => startFullSetup(...a),
  fetchFullSetupStatus: () => Promise.resolve(setupStatus),
  fetchConsent: (...a: unknown[]) => (fetchConsentSpy as (...x: unknown[]) => unknown)(...a),
  fetchMe: () => Promise.resolve({ id: 9, migration_id: 12 }),
  migrationOf: (m: { id: number; migration_id?: number }) => m.migration_id ?? m.id,
  sendConsent: (...a: unknown[]) => sendConsent(...a),
}))
vi.mock('@/api/signins', () => ({
  fetchSignins: () => Promise.resolve(signins),
  fetchMigrationMap: () => Promise.resolve({ summary: { people: 2 }, people: [
    { found: { files: 10, messages: 100 } }, { found: { files: 5, messages: 50 } }] }),
}))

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
    signins.adminless = false; signins.signedIn = 0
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
    expect(await screen.findByText('about 2h 0m')).toBeInTheDocument()
    expect(screen.getByText('3 GB')).toBeInTheDocument()
    await waitFor(() => expect(screen.getByTestId('start')).toBeEnabled())
    fireEvent.click(screen.getByTestId('start'))
    await waitFor(() => expect(startMigration).toHaveBeenCalledWith('started from Get started', ['all'], [], false, 7))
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
  })

  it('asks the client about Google Chat, which is migrated only when they want it (lesson 218)', () => {
    expect(CLIENT_MESSAGE).toMatch(/Google Chat conversations are migrated only if you ask for them\..*please tell us before we start/)
  })
})
