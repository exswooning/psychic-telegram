import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'

/* A phase whose ACTION succeeded and whose CHECK could not run is neither
   "ok" nor "failed". Live, the DWD revoke deleted the delegation, the
   re-read of the list aborted, and the panel showed a red "failed" -- so an
   operator went hunting in Admin Console for a row that was not there. */

const fetchTeardownStatus = vi.fn()
const sendTeardownNotice = vi.fn()
const fetchTeardownKnown = vi.fn().mockResolvedValue({ tenants: [] })
vi.mock('@/api/controlPlane', () => ({
  startTeardown: vi.fn(),
  sendTeardownNotice: (...a: unknown[]) => sendTeardownNotice(...a),
  sendTeardownCode: vi.fn(),
  sendFullSetupNotice: vi.fn(),
  sendFullSetupCode: vi.fn(),
  fetchTeardownStatus: (...a: unknown[]) => fetchTeardownStatus(...a),
  fetchTeardownKnown: () => fetchTeardownKnown(),
  fetchLifecycle: vi.fn().mockResolvedValue({ accountId: 1, state: {}, plan: [], teardownDays: 30 }),
  fetchGcloudIdentities: vi.fn().mockResolvedValue({ identities: [] }),
}))

import GcpTeardown from './GcpTeardown'

const withPhases = (...p: { name: string; status: string; detail?: string }[]) => ({
  running: false,
  result: { ok: p.every((x) => x.status === 'ok'), phases: p },
})

function mount(...p: { name: string; status: string; detail?: string }[]) {
  fetchTeardownStatus.mockResolvedValue(withPhases(...p))
  return render(<GcpTeardown />)
}

describe('teardown result', () => {
  it('calls a run with an unverified phase "unverified", not "failed"', async () => {
    mount({ name: 'revoke DWD delegation', status: 'unverified' },
          { name: 'delete project', status: 'ok' })
    expect(await screen.findByText('unverified')).toBeInTheDocument()
    expect(screen.queryByText('failed')).toBeNull()
  })

  it('still says failed when something actually failed', async () => {
    mount({ name: 'revoke DWD delegation', status: 'failed' },
          { name: 'delete project', status: 'ok' })
    expect(await screen.findByText('failed')).toBeInTheDocument()
  })

  it('prefers failed over unverified when both are present', async () => {
    mount({ name: 'a', status: 'unverified' }, { name: 'b', status: 'failed' })
    expect(await screen.findByText('failed')).toBeInTheDocument()
    expect(screen.queryByText('unverified')).toBeNull()
  })

  it('tells the operator that re-running is the check', async () => {
    mount({ name: 'revoke DWD delegation', status: 'unverified' })
    expect(await screen.findByText(/Re-running is the check/i)).toBeInTheDocument()
  })

  it('marks the phase line distinctly from ok and FAIL', async () => {
    mount({ name: 'revoke DWD delegation', status: 'unverified' })
    expect(await screen.findByText(/\?\?\?\?\s+revoke DWD delegation/)).toBeInTheDocument()
  })

  it('an all-ok run is unchanged', async () => {
    mount({ name: 'delete project', status: 'ok' })
    expect(await screen.findByText('ok')).toBeInTheDocument()
  })
})


describe('teardown notice (lesson 84)', () => {
  it("shows Google's notice and approves it through the teardown's own route", async () => {
    fetchTeardownStatus.mockResolvedValue({
      running: true, result: null, progressPct: 60, progressLabel: 'Needs approval: Review Google Cloud SDK access',
      handoff: { kind: 'review', category: 'cloud_sdk_access', title: 'Review Google Cloud SDK access',
        adminEmail: 'info@client.com', requestId: 'a'.repeat(48), noticeHash: 'b'.repeat(64),
        expiresAt: Date.now() / 1000 + 300, text: 'Google Cloud SDK wants access to your Google Account info@client.com' },
    })
    sendTeardownNotice.mockResolvedValue({ ok: true, detail: 'Notice response recorded for this teardown only' })
    render(<GcpTeardown />)
    expect(await screen.findByText('Review Google Cloud SDK access')).toBeInTheDocument()
    expect(screen.getByText(/so the teardown can delete the migration project/)).toBeInTheDocument()
    const approve = screen.getByRole('button', { name: 'Approve and continue' })
    expect(approve).toBeDisabled()
    fireEvent.click(screen.getByRole('checkbox'))
    fireEvent.click(approve)
    await waitFor(() => expect(sendTeardownNotice).toHaveBeenCalledWith('a'.repeat(48), 'b'.repeat(64), 'approve'))
  })
})

it('names the client, and shows the one chosen at the top until every one is asked for', async () => {
  const tenant = (accountId: number, accountName: string) => ({ accountId, accountName, accountEmail: 'migration-9@migrations.bitport.local', side: 'source',
    domain: `${accountId}.example`, adminEmail: '', keyPath: '', projectId: 'p', clientId: '1', keyPresent: true })
  fetchTeardownKnown.mockResolvedValue({ tenants: [tenant(2, 'Gorkha'), tenant(7, 'Everest Foods')] })
  sessionStorage.setItem('bitport.migration', '7')
  try {
    mount()
    expect(await screen.findByText('Everest Foods')).toBeInTheDocument()
    expect(screen.queryByText('Gorkha')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Show every client' }))
    expect(screen.getByText('Gorkha')).toBeInTheDocument()
  } finally { sessionStorage.clear(); fetchTeardownKnown.mockResolvedValue({ tenants: [] }) }
})
