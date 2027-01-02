/** Simple shows progress and plain words only: no job, log or operator detail even when the server sends it. */
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { it, expect, vi } from 'vitest'
import Simple from './Simple'
import type { StatusView } from '@/api/controlPlane'

const view: StatusView = {
  generatedAt: '2026-12-06T16:00:00Z', source: 'a.example.com', target: 'b.example.com',
  headline: { state: 'all_moved', text: 'Everything is migrated.' },
  accounts: { total: 300, moved: 300, running: 0, secondPass: 0, waiting: 0 },
  counts: { files: 151154, folders: 10450, emails: 230406 },
  stages: [{ key: 'files', title: 'Files and folders', done: 300, total: 300, state: 'done', detail: '' },
           { key: 'checks', title: 'Final checks', done: 296, total: 300, state: 'active', detail: '' }],
  attention: [], activity: [], progress: [], accountList: [],
  check: { verdict: 'NOT_PARITY', asOf: '2026-12-06T16:00:00Z', users: 300, atParity: 296, accepted: 100, notChecked: [],
           left: [{ kind: 'k', title: 'Line spacing differs in a few Docs', items: 4, accounts: ['p250', 't01', 't11'], who: 'Needs you' }] },
  internal: { jobs: [{ name: 'verify', pid: 4242, startedAt: null }] } as unknown as StatusView['internal'],
}
vi.mock('@/api/controlPlane', () => ({
  fetchMe: () => Promise.resolve({ id: 5 }), migrationOf: (m: { id: number }) => m.id, fetchStatus: () => Promise.resolve(view),
}))

it('shows progress and what is left, and no technical detail', async () => {
  render(<MemoryRouter initialEntries={['/simple?account=5']}><Simple /></MemoryRouter>)
  expect(await screen.findByText('Everything is migrated.')).toBeInTheDocument()
  expect(screen.getByText('296 of 300 people match exactly')).toBeInTheDocument()
  expect(screen.getByText(/Line spacing differs in a few Docs \(3 people\)/)).toBeInTheDocument()
  expect(screen.getByText('296 of 300')).toBeInTheDocument()
  expect(screen.queryByText(/4242|verify|Operator/)).toBeNull()
  expect(screen.queryByTestId('simple-needs')).toBeNull()
})

it('says what waits for a person, not what Bitport does itself (lesson 276)', async () => {
  view.attention = [{ user: 'ann@old.example has to sign in again', note: 'Send them their link.', who: 'Needs you' },
                    { user: 'ben', note: 'A few items need another try', who: 'Bitport' }]
  render(<MemoryRouter initialEntries={['/simple?account=5']}><Simple /></MemoryRouter>)
  expect(await screen.findByTestId('simple-needs')).toHaveTextContent('Needs youann@old.example has to sign in againSend them their link.')
  expect(screen.queryByText('A few items need another try')).toBeNull()
})

it('asks for nothing any more once it is approved', async () => {
  view.headline = { state: 'approved', text: 'Approved: the migration is complete.' }
  render(<MemoryRouter initialEntries={['/simple?account=5']}><Simple /></MemoryRouter>)
  expect(await screen.findByText('Approved: the migration is complete.')).toBeInTheDocument()
  expect(screen.queryByTestId('simple-needs')).toBeNull()
})
