/** The sign-ins card: who has signed in, a message to send, a withdrawn sign-in and a service left off named, who signed in late
 *  taken in with one click; an admin account sees only the way in. */
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { it, expect, vi, beforeEach } from 'vitest'
import SigninsPanel from './SigninsPanel'
import { setFullView } from './WorkspaceContext'

const cp = vi.hoisted(() => ({ get: vi.fn(), start: vi.fn(), list: vi.fn() }))
vi.mock('@/api/signins', () => ({ fetchSignins: cp.get }))
vi.mock('@/api/controlPlane', () => ({ startMigration: cp.start }))
vi.mock('@/utils/peopleList', () => ({ makePeopleList: cp.list }))
vi.mock('./SigninFile', () => ({ default: () => <div data-testid="signin-file" /> }))
beforeEach(() => {
  cp.get.mockReset(); cp.start.mockReset().mockResolvedValue({ ok: true }); cp.list.mockReset().mockResolvedValue(undefined)
  setFullView(false)
})

const person = (user: string, more = {}) => ({ user: `${user}@src.example`, signedIn: true, since: '2026-12-31T10:00:00+00:00', link: user, status: null, ...more })
const says = (people: object[], more = {}) => ({ adminless: true, link: 'https://x/api/v2/signin?account=7', domain: 'src.example',
  signedIn: people.filter((p) => (p as { signedIn: boolean }).signedIn).length, people, ...more })

it('lists who signed in, and asks Google by itself whether each still works and what is switched off', async () => {
  const people = [person('ann'), person('bob', { signedIn: false, since: null })]
  let asked = false      // Google no longer accepts ann's: from then on the list says so too
  cp.get.mockImplementation((_id: number, check?: boolean) => {
    asked ||= !!check
    return Promise.resolve(says(asked ? [person('ann', { signedIn: false, again: true, since: null }), people[1]] : people,
      check ? { off: ['Google Drive is switched off. Open https://g.example/drive and press Enable'] } : {}))
  })
  render(<SigninsPanel accountId={7} />)
  expect(await screen.findByText('No longer works: send the link again')).toBeInTheDocument()
  expect(screen.getByText('Sign-ins: 0 of 2 people have signed in')).toBeInTheDocument()
  expect(screen.getByText('Not yet')).toBeInTheDocument()
  expect(screen.getByRole('link', { name: 'this page' })).toHaveAttribute('href', 'https://g.example/drive')
  expect(cp.get).toHaveBeenCalledWith(7, true)
})

it('says when Google does not show who else works there, and only then', async () => {
  cp.get.mockResolvedValue(says([person('ann')], { everybody: false }))
  const { unmount } = render(<SigninsPanel accountId={7} />)
  expect(await screen.findByText(/compare this list with the client's own: people, and mailboxes such as info@/)).toBeInTheDocument()
  unmount()
  cp.get.mockResolvedValue(says([person('ann'), person('info', { signedIn: false, since: null })], { everybody: true }))
  render(<SigninsPanel accountId={7} />)
  expect(await screen.findByText('Sign-ins: 1 of 2 people have signed in')).toBeInTheDocument()
  expect(screen.queryByText(/does not show Bitport/)).toBeNull()
  expect(screen.getByText(/a group such as sales@, shows only when somebody in it has signed in/)).toBeInTheDocument()
})

it('gives a message for the client\'s people, in plain words', async () => {
  const writeText = vi.fn().mockResolvedValue(undefined)
  Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
  cp.get.mockResolvedValue(says([]))
  render(<SigninsPanel accountId={7} />)
  fireEvent.click(await screen.findByRole('button', { name: 'Copy message for everyone' }))
  const text = writeText.mock.calls[0][0]
  expect(text).toContain('\nhttps://x/api/v2/signin?account=7\n')
  expect(text).toContain('Choose your src.example account')
  expect(text).toContain('Nothing in your account is changed or deleted')
  expect(text).toMatch(/If Google says that access is blocked, open the link in Chrome or Safari and choose your src\.example account/)
  expect(screen.getByText(/Try it with one person first/)).toBeInTheDocument()
  expect(cp.get).not.toHaveBeenCalledWith(7, true)      // nobody to ask about
})

// Nobody comes back from Google's own page when it stops them there, so Bitport never heard of it and nothing said what helps (lesson 292).
it('says for each code on Google\'s page what helps somebody it stops', async () => {
  cp.get.mockResolvedValue(says([person('ann')]))
  render(<SigninsPanel accountId={7} />)
  fireEvent.click(await screen.findByRole('button', { name: 'Google stops somebody at the sign-in?' }))
  const about = (code: string) => screen.getByText(code, { selector: 'strong' }).parentElement
  expect(about('org_internal')).toHaveTextContent('choose their src.example account')
  expect(about('disallowed_useragent')).toHaveTextContent('Chrome or Safari')
  expect(about('admin_policy_enforced or access_not_configured')).toHaveTextContent('Make one with a src.example account of the client')
  expect(screen.getByRole('link', { name: 'this page' })).toHaveAttribute('href', 'https://console.developers.google.com/auth/audience')
  expect(screen.queryByText(/Try it with one person first/)).toBeNull()      // somebody got in
})

it('who signed in after the start is migrated with one click', async () => {
  cp.get.mockResolvedValue(says([person('ann', { status: 'DONE' }), person('bob'), person('cy', { status: 'PENDING' })]))
  render(<SigninsPanel accountId={7} />)
  expect(await screen.findByTestId('signins-late')).toHaveTextContent('bob@src.example, cy@src.example')
  fireEvent.click(screen.getByRole('button', { name: 'Migrate them too' }))
  await waitFor(() => expect(cp.start).toHaveBeenCalledWith('signed in after the migration started', ['all'],
    ['bob@src.example', 'cy@src.example'], false, 7))
  expect(cp.list).toHaveBeenCalledWith(7, expect.any(String))
})

it('before the start they are added only, and Get started does that by itself', async () => {
  cp.get.mockResolvedValue(says([person('ann', { status: 'PENDING' }), person('bob')]))
  const { unmount } = render(<SigninsPanel accountId={7} />)
  expect(await screen.findByTestId('signins-late')).toHaveTextContent('not in the migration yet: bob@src.example.')
  fireEvent.click(screen.getByRole('button', { name: 'Add them' }))
  await waitFor(() => expect(cp.list).toHaveBeenCalled())
  expect(cp.start).not.toHaveBeenCalled()
  unmount()
  const heard = vi.fn()
  render(<SigninsPanel accountId={7} onLoad={heard} />)
  await waitFor(() => expect(heard).toHaveBeenCalled())
  expect(screen.queryByTestId('signins-late')).toBeNull()
})

it('nobody is offered while a job runs', async () => {
  cp.get.mockResolvedValue(says([person('ann', { status: 'DONE' }), person('bob')], { running: true }))
  render(<SigninsPanel accountId={7} />)
  expect(await screen.findByText('2 people have signed in')).toBeInTheDocument()
  expect(screen.queryByTestId('signins-late')).toBeNull()
})

// The first thing on the People tab was a way to make everybody sign in, for clients whose admin was already connected.
it('an account with a source admin only offers the way in, and only in the full view', async () => {
  cp.get.mockResolvedValue({ adminless: false })
  const { container } = render(<SigninsPanel accountId={5} />)
  await waitFor(() => expect(cp.get).toHaveBeenCalled())
  await act(async () => {})
  expect(container).toBeEmptyDOMElement()
  act(() => setFullView(true))
  expect(await screen.findByTestId('signins-setup')).toBeInTheDocument()
  expect(screen.queryByTestId('signins')).toBeNull()
})

it('asks for a new sign-in file when the links only work on this computer', async () => {
  cp.get.mockResolvedValue(says([], { localOnly: true }))
  render(<SigninsPanel accountId={12} />)
  expect(await screen.findByText(/work only on this computer/)).toBeInTheDocument()
  expect(screen.getByTestId('signin-file')).toBeInTheDocument()
})
