/** The People list and one person's page, as a beginner meets them (lesson 191): nine columns of which three were always 0 or
 *  "Unknown", a job's pid, and a red "Retry" button that did nothing. */
import { fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { beforeEach, expect, it, vi } from 'vitest'
import { useMigrationStore } from '@/store'
import { chooseMigration } from '@/api/migration'
import type { User } from '@/types'
import Users from './Users'
import UserDetail from './UserDetail'

vi.mock('@/components/ReopenUser', () => ({ default: () => <div data-testid="reopen" /> }))
const kind = (done: number, total = done) => ({ status: 'completed', progress: 0, itemsCompleted: done, itemsTotal: total })
const person = (name: string, status: string, over = {}) => ({ id: name, name, email: `${name.toLowerCase()}@old.example`, status, progress: 0, currentOperation: `${name} note`,
  estimatedTimeRemaining: 'Unknown', retries: 0, warnings: 0, errors: 0, lastUpdate: '', details: {}, ...over }) as unknown as User
const open = (path: string) => render(<MemoryRouter initialEntries={[path]}><Routes>
  <Route path="/users" element={<Users />} /><Route path="/users/:email" element={<UserDetail />} /></Routes></MemoryRouter>)
beforeEach(() => {
  chooseMigration(7)
  useMigrationStore.setState({ isLoading: false, error: null, users: [person('Asha', 'completed', { progress: 100 }), person('Bina', 'in_progress', { progress: 40 }),
    person('Chandra', 'waiting'), person('Dev', 'needs_attention', { errors: 12, progress: 30, details: { mailbox: kind(5, 8), drive: kind(1240), chat: kind(0), verification: kind(0) } })] })
})

it('lists who is stuck first, one word each, and nothing that never holds a value', () => {
  open('/users')
  const rows = screen.getAllByTestId(/^person-/)
  expect(rows.map((r) => within(r).getByRole('link').textContent)).toEqual(['Dev', 'Bina', 'Chandra', 'Asha'])
  for (const [i, word] of ['Needs you', 'In progress', 'Waiting', 'Migrated'].entries()) expect(rows[i]).toHaveTextContent(word)
  for (const gone of [/ETA/, /Retries/, /Warnings/, /Unknown/, /pid/]) expect(document.body.textContent).not.toMatch(gone)
})
it('counts each group and shows only the one picked', () => {
  open('/users')
  fireEvent.click(screen.getByRole('button', { name: 'Stopped 1' }))
  expect(screen.getAllByTestId(/^person-/)).toHaveLength(1)
  fireEvent.click(screen.getByRole('button', { name: 'Everyone 4' }))
  fireEvent.change(screen.getByLabelText('Search people by name or email'), { target: { value: 'nobody' } })
  expect(screen.getByText('Nobody matches that.')).toBeInTheDocument()
})
it('opens a person: what is in the way, what is migrated in plain words, and a way to what is left', () => {
  open('/users')
  fireEvent.click(screen.getByRole('link', { name: 'Dev' }))
  expect(screen.getByRole('heading', { name: 'Dev' })).toBeInTheDocument()
  expect(screen.getByText('Dev note')).toBeInTheDocument()
  expect(screen.getByText('5 of 8 migrated')).toBeInTheDocument(); expect(screen.getByText('1,240 migrated')).toBeInTheDocument()
  expect(screen.getByText('Nothing yet for: Chat.')).toBeInTheDocument()
  expect(screen.getByRole('link', { name: 'See what is left' })).toHaveAttribute('href', '/migrations/7?tab=checks')
  expect(screen.queryByRole('button', { name: /retry/i })).toBeNull()
})
it('waits for the first answer before saying someone is not in the migration', () => {
  useMigrationStore.setState({ users: [], isLoading: true })
  const { unmount } = open('/users/dev@old.example')
  expect(screen.queryByText(/not in this migration/)).toBeNull()
  unmount(); useMigrationStore.setState({ isLoading: false }); open('/users/dev@old.example')
  expect(screen.getByText('dev@old.example is not in this migration.')).toBeInTheDocument()
})
