import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const cfg = { source: { hasKey: false, domain: '' }, target: { hasKey: false, domain: '' } }
const signins = { adminless: false, signedIn: 0 }
const startMigration = vi.fn().mockResolvedValue({ ok: true, actionId: 1, detail: '' })
const startFullSetup = vi.fn().mockResolvedValue({ ok: true, actionId: 2, detail: '' })
const setupStatus = { running: false, result: null as null | { ok: boolean; phases: [] }, resultAt: 0 }
vi.mock('@/hooks/useViewedAccount', () => ({ useViewedAccount: () => 7 }))
vi.mock('@/components/SigninsPanel', () => ({ default: () => <div data-testid="signins-panel" /> }))
vi.mock('@/api/controlPlane', () => ({
  fetchTenantConfigStatus: (side: 'source' | 'target') => Promise.resolve(cfg[side]),
  fetchStatus: () => Promise.reject(new Error('no ledger')),
  fetchMetrics: () => Promise.resolve({ throughput: { etaSeconds: 7200, expectedBytes: 3 * 1024 ** 3 } }),
  startMigration: (...a: unknown[]) => startMigration(...a),
  startFullSetup: (...a: unknown[]) => startFullSetup(...a),
  fetchFullSetupStatus: () => Promise.resolve(setupStatus),
}))
vi.mock('@/api/signins', () => ({
  fetchSignins: () => Promise.resolve(signins),
  fetchMigrationMap: () => Promise.resolve({ summary: { people: 2 }, people: [
    { found: { files: 10, messages: 100 } }, { found: { files: 5, messages: 50 } }] }),
}))

const store = new Map<string, string>()
vi.stubGlobal('localStorage', { getItem: (k: string) => store.get(k) ?? null,
  setItem: (k: string, v: string) => store.set(k, v), removeItem: (k: string) => store.delete(k) })

import GetStarted from './GetStarted'
const show = () => render(<MemoryRouter><GetStarted /></MemoryRouter>)

describe('GetStarted', () => {
  beforeEach(() => {
    store.clear(); store.set('bitport.getStarted.consent.7', '2026-12-17T00:00:00Z'); startMigration.mockClear()
    cfg.source = { hasKey: false, domain: '' }; cfg.target = { hasKey: false, domain: '' }
    signins.adminless = false; signins.signedIn = 0
    startFullSetup.mockClear(); setupStatus.running = false; setupStatus.result = null
  })

  it('shows the consent screen first, and the steps only once both boxes are ticked and agreed', async () => {
    store.clear()
    show()
    expect(screen.getByTestId('consent')).toBeInTheDocument()
    expect(screen.queryByTestId('route-admin')).toBeNull()
    expect(screen.getByTestId('consent-accept')).toBeDisabled()
    fireEvent.click(screen.getByLabelText('authorised'))
    expect(screen.getByTestId('consent-accept')).toBeDisabled()
    fireEvent.click(screen.getByLabelText('told'))
    fireEvent.click(screen.getByTestId('consent-accept'))
    expect(await screen.findByTestId('route-admin')).toBeInTheDocument()
    expect(store.get('bitport.getStarted.consent.7')).toBeTruthy()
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

  it('adminless is ready once the new side is connected and someone signed in', async () => {
    cfg.target = { hasKey: true, domain: 'new.com' }; signins.adminless = true; signins.signedIn = 1
    show()
    expect(await screen.findByText("No: each of the client's people will sign in once instead.")).toBeInTheDocument()
    await waitFor(() => expect(screen.getByTestId('start')).toBeEnabled())
  })
})
