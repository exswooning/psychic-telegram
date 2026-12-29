/** What Bitport still has at a client was only on GCP Teardown, as project and client ids; a past client's page said nothing (28 Dec 2026). */
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, expect, it, vi } from 'vitest'
import type { Account, TeardownSide } from '@/api/controlPlane'
import AccessPanel from './AccessPanel'
import { setFullView, WorkspaceContext, type WorkspaceState } from './WorkspaceContext'

const api = vi.hoisted(() => ({ fetchLifecycle: vi.fn(), fetchReadiness: vi.fn() }))
vi.mock('@/api/controlPlane', () => api)

const side = (over: Partial<TeardownSide> = {}): TeardownSide => ({ side: 'source', domain: 'old.example', project: 'p-old', clientId: '111',
  keyFile: 'keys/3/source-sa.json', keyPresent: true, signIns: 0, loginKept: true, adminEmail: 'admin@old.example', leftBecause: '', ...over })
const show = (over: object = {}, is_superadmin = true, target: Partial<TeardownSide> = {}) => {
  api.fetchLifecycle.mockResolvedValue({ accountId: 3, state: {}, teardownDays: 30, ...over,
    plan: [side(), side({ side: 'target', domain: 'new.example', project: '', clientId: '', keyFile: '', keyPresent: false, loginKept: false, ...target })] })
  const state = { account: { is_superadmin } as Account, config: null, host: null, job: null, owed: [] } as WorkspaceState
  render(<MemoryRouter><WorkspaceContext.Provider value={state}><AccessPanel accountId={3} /></WorkspaceContext.Provider></MemoryRouter>)
}
beforeEach(() => { setFullView(false); api.fetchLifecycle.mockReset(); api.fetchReadiness.mockReset() })

it('says for each Workspace whether Bitport has access, how it goes, and until when', async () => {
  show({ state: { approved_at: '2026-12-24T10:00:00Z', teardown_due_at: '2027-01-23T10:00:00Z' } })
  const old = await screen.findByTestId('access-source')
  expect(old).toHaveTextContent('Old Workspaceold.exampleAccess is set up')
  expect(old).toHaveTextContent('Bitport can remove it by itself, with the sign-in it kept for admin@old.example.')
  expect(screen.getByTestId('access-target')).toHaveTextContent('Nothing is set up')
  expect(screen.getByTestId('access')).toHaveTextContent(/Approved on .*2026.* removes its access on .*2027/)
  expect(screen.getByRole('link', { name: 'final report' })).toHaveAttribute('href', '/report?account=3')
  expect(screen.queryByText(/p-old/)).toBeNull()                     // ids belong to the full view
  setFullView(true)
  expect(await screen.findByText('Google Cloud project: p-old')).toBeInTheDocument()
})

it('asks Google only when pressed, and only about a side that has access', async () => {
  api.fetchReadiness.mockResolvedValue({ checks: [{ name: 'service: Drive', ok: true, detail: 'answers' }] })
  show()
  const button = await screen.findByRole('button', { name: 'Check it still works' })
  expect(api.fetchReadiness).not.toHaveBeenCalled()
  fireEvent.click(button)
  await waitFor(() => expect(screen.getByTestId('access-source')).toHaveTextContent('Works'))
  expect(api.fetchReadiness.mock.calls).toEqual([['source', 'migrate', 3]])
})

it('names an admin sign-in that is still saved where nothing else is left', async () => {
  show({}, true, { loginKept: true, adminEmail: 'info@new.example' })
  expect(await screen.findByTestId('access-target')).toHaveTextContent('Nothing is set upBitport still has the sign-in of info@new.example saved.')
})

it('offers the removal to the operator alone', async () => {
  show({}, false)
  await screen.findByTestId('access-source')
  expect(screen.queryByRole('link', { name: /Remove it now/ })).toBeNull()
})

it('shows nothing of another client when this login may not open this one', async () => {
  show({ accountId: 8 })
  expect(await screen.findByText('This login may not open this client.')).toBeInTheDocument()
  expect(screen.queryByTestId('access-source')).toBeNull()
})
