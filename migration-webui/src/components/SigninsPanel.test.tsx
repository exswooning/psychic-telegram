/** The sign-ins card: who has signed in, a link per person, a withdrawn sign-in named; an admin account sees only the way in. */
import { act, render, screen, waitFor } from '@testing-library/react'
import { it, expect, vi, beforeEach } from 'vitest'
import SigninsPanel from './SigninsPanel'
import { setFullView } from './WorkspaceContext'

const cp = vi.hoisted(() => ({ get: vi.fn() }))
vi.mock('@/api/signins', () => ({ fetchSignins: cp.get, uploadSigninClient: vi.fn() }))
beforeEach(() => { cp.get.mockReset(); setFullView(false) })

it('lists who signed in and names a withdrawn sign-in', async () => {
  cp.get.mockResolvedValue({ adminless: true, link: 'https://x/api/v2/signin?account=7', domain: 'src.example', signedIn: 1,
    people: [{ user: 'ann@src.example', signedIn: true, since: null, link: 'l1', token: 'refused: invalid_grant' },
             { user: 'bob@src.example', signedIn: false, since: null, link: 'l2' }] })
  render(<SigninsPanel accountId={7} />)
  expect(await screen.findByText('Sign-ins: 1 of 2 people have signed in')).toBeInTheDocument()
  expect(screen.getByText('Withdrawn: send the link again')).toBeInTheDocument()
  expect(screen.getByText('Not yet')).toBeInTheDocument()
})

// The first thing on the People tab was a way to make everybody sign in, for clients whose admin was already connected.
it('an account with a source admin only offers the upload, and only in the full view', async () => {
  cp.get.mockResolvedValue({ adminless: false })
  const { container } = render(<SigninsPanel accountId={5} />)
  await waitFor(() => expect(cp.get).toHaveBeenCalled())
  await act(async () => {})
  expect(container).toBeEmptyDOMElement()
  act(() => setFullView(true))
  expect(await screen.findByTestId('signins-setup')).toBeInTheDocument()
  expect(screen.queryByTestId('signins')).toBeNull()
})

it('warns when the links only work on this computer and names the address to add', async () => {
  cp.get.mockResolvedValue({ adminless: true, link: 'http://localhost:8765/api/v2/signin?account=12', domain: 'src.example', signedIn: 0,
    people: [], localOnly: true, addRedirect: 'https://bp.example/api/v2/signin/callback' })
  render(<SigninsPanel accountId={12} />)
  expect(await screen.findByText(/work only on this computer/)).toBeInTheDocument()
  expect(screen.getByText('https://bp.example/api/v2/signin/callback')).toBeInTheDocument()
})
