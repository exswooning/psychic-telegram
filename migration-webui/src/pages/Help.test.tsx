/** Help, Settings, search and sign-in as a beginner meets them (lesson 191): help explained propagation delays and 429s and said one job
 *  runs at a time; "stop" and "password" found nothing. */
import { fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, expect, it, vi } from 'vitest'
import { setFullView } from '@/components/WorkspaceContext'
import WorkspaceLogin from '@/components/WorkspaceLogin'
import { findFeatures } from '@/workspaceFeatures'
import HelpSystem from './HelpSystem'
import Settings from './Settings'

vi.mock('@/api/controlPlane', () => ({}))

beforeEach(() => setFullView(false))
const show = (page: JSX.Element) => render(<MemoryRouter>{page}</MemoryRouter>)

it('answers what a person wants to do, and says how it works inside only when asked', () => {
  show(<HelpSystem />)
  expect(screen.getByRole('button', { name: 'How do I stop it?' })).toBeInTheDocument()
  expect(screen.queryByText('How it works inside')).toBeNull()
  fireEvent.change(screen.getByLabelText('Search help'), { target: { value: '429' } })
  expect(screen.getByRole('button', { name: /Why is Drive so much slower/ })).toBeInTheDocument()
  fireEvent.change(screen.getByLabelText('Search help'), { target: { value: 'forgot password' } })
  expect(screen.getAllByRole('button', { name: /password/ })).toHaveLength(1)
  fireEvent.change(screen.getByLabelText('Search help'), { target: { value: 'chat' } })
  expect(screen.getByRole('button', { name: 'Are Google Chat conversations migrated?' })).toBeInTheDocument()
  fireEvent.change(screen.getByLabelText('Search help'), { target: { value: 'blocked' } })
  expect(screen.getByRole('button', { name: /access is blocked when somebody opens their sign-in link/ })).toBeInTheDocument()
})
it('explains Simple and Full where they are chosen, and keeps the server out of Simple', () => {
  show(<Settings />)
  expect(screen.queryByText(/127\.0\.0\.1/)).toBeNull()
  fireEvent.click(screen.getByRole('radio', { name: /^Full/ }))
  expect(screen.getByText(/127\.0\.0\.1/)).toBeInTheDocument()
})
it('finds a page by the word a person would type', () => {
  const found = (q: string) => findFeatures(q, false, false).map((f) => f.path)
  for (const q of ['stop', 'pause', 'domain']) expect(found(q), q).toContain('/migrations')
  expect(found('password')).toContain('/help'); expect(found('dark')).toContain('/settings'); expect(found('approve')).toContain('/report')
  expect(found('hybrid email')).toEqual(['/jobs'])
})
it('shows the password on request, and says who to ask', () => {
  show(<WorkspaceLogin email="a@b.example" password="x" busy={false} error="" onEmail={vi.fn()} onPassword={vi.fn()} onCloseError={vi.fn()} onSubmit={vi.fn()} />)
  const box = screen.getByLabelText(/^Password/)
  expect(box).toHaveAttribute('type', 'password')
  fireEvent.click(screen.getByRole('button', { name: 'Show password' }))
  expect(box).toHaveAttribute('type', 'text')
  expect(screen.getByText(/forgot your password\? Ask whoever runs Bitport/)).toBeInTheDocument()
})
