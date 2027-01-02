/** Making the sign-in file: the address before the making, the client's domain with the upload, and both ways to make it. */
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, expect, it, vi } from 'vitest'
import SigninFile from './SigninFile'

const put = vi.hoisted(() => vi.fn())
vi.mock('@/api/signins', () => ({ uploadSigninClient: put }))
beforeEach(() => { put.mockReset().mockResolvedValue({ ok: true, link: 'l' }) })

const ADDRESS = 'https://bp.example/api/v2/signin/callback'
const pick = (text: string) => fireEvent.change(screen.getByTestId('signin-file-input'), { target: { files: [{ text: async () => text }] } })      // jsdom's File has no text()

it('says which address the file must hold, and sends the old domain with it', async () => {
  const done = vi.fn()
  render(<SigninFile accountId={7} address={ADDRESS} onDone={done} />)
  expect(screen.getByText(ADDRESS)).toBeInTheDocument()
  expect(screen.getByRole('link', { name: 'Clients' })).toHaveAttribute('href', 'https://console.developers.google.com/auth/clients')
  expect(screen.getByRole('link', { name: 'Sheets' })).toHaveAttribute('href', 'https://console.cloud.google.com/apis/enableflow;apiid=sheets.googleapis.com')
  expect(screen.getByTestId('signin-file-input').closest('label')).toHaveAttribute('aria-disabled', 'true')      // no domain yet
  fireEvent.change(screen.getByLabelText("The client's old domain"), { target: { value: 'Info@Old.com ' } })
  expect(screen.getByTestId('signin-file-input').closest('label')).not.toHaveAttribute('aria-disabled', 'true')
  pick('not json')
  expect(await screen.findByText(/This is not the sign-in file/)).toBeInTheDocument()
  pick('{"web":{}}')
  await waitFor(() => expect(done).toHaveBeenCalled())
  expect(put).toHaveBeenCalledWith(7, { web: {} }, 'old.com')
})

it('says the server\'s reason when it refuses the file', async () => {
  put.mockRejectedValue(new Error('new.com is the new Workspace. Type the domain of the old one.'))
  render(<SigninFile accountId={7} address={ADDRESS} domain="new.com" onDone={() => {}} />)
  pick('{}')
  expect(await screen.findByText(/new.com is the new Workspace/)).toBeInTheDocument()
})

it('made in the operator\'s own account it is External, published, and Google warns each person', () => {
  render(<SigninFile accountId={7} address={ADDRESS} domain="old.com" onDone={() => {}} />)
  expect(screen.getByText(/Audience: Internal/)).toBeInTheDocument()
  expect(screen.queryByText(/Publish app/)).toBeNull()
  fireEvent.click(screen.getByLabelText('Make it with my own Google account'))
  expect(screen.getByText(/Audience: External/)).toBeInTheDocument()
  expect(screen.getByText(/Publish app/)).toBeInTheDocument()
  expect(screen.getByText(/hasn't verified this app/)).toBeInTheDocument()
  expect(screen.getByText(/Some Workspaces let no such app in/)).toBeInTheDocument()
})

it('the steps for the client carry the address and a page for each Google service', () => {
  const writeText = vi.fn().mockResolvedValue(undefined)
  Object.assign(navigator, { clipboard: { writeText } })
  render(<SigninFile accountId={7} address={ADDRESS} domain="old.com" onDone={() => {}} />)
  fireEvent.click(screen.getByRole('button', { name: 'Copy these steps for the client' }))
  const text = writeText.mock.calls[0][0]
  expect(text).toContain(`\n${ADDRESS}\n`)
  for (const api of ['gmail', 'drive', 'calendar-json', 'people', 'tasks', 'docs', 'sheets', 'slides', 'forms', 'cloudidentity']) {
    expect(text).toContain(`apiid=${api}.googleapis.com`)
  }
  expect(text).toContain('Nothing in your email or files is changed')
  expect(text).toContain('If Google does not let you do one of the steps, send us a picture')
  expect(screen.getByText(/does not let that account make a project, try another one of theirs, or your own/)).toBeInTheDocument()
  expect(text).toContain('Open New project (https://console.cloud.google.com/projectcreate), name it Migration')
  expect(text).not.toMatch(/\]\(/)
})

it('without a public address there is nothing to make yet', () => {
  render(<SigninFile accountId={7} address="" onDone={() => {}} />)
  expect(screen.getByText(/no public address yet/)).toBeInTheDocument()
})
