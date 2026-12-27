import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'

const fetchClientLinks = vi.fn()
const makeClientLink = vi.fn()
const revokeClientLinks = vi.fn()
vi.mock('@/api/controlPlane', () => ({
  fetchClientLinks: (...a: unknown[]) => fetchClientLinks(...a),
  makeClientLink: (...a: unknown[]) => makeClientLink(...a),
  revokeClientLinks: (...a: unknown[]) => revokeClientLinks(...a),
}))
import ClientLink from './ClientLink'

describe('ClientLink', () => {
  beforeEach(() => { vi.clearAllMocks(); fetchClientLinks.mockResolvedValue({ accountId: 13, links: [] }) })

  it('makes a link and shows it once', async () => {
    makeClientLink.mockResolvedValue({ ok: true, detail: 'made', url: 'https://box.example/api/v2/client-status/abc' })
    render(<ClientLink accountId={13} />)
    await waitFor(() => expect(fetchClientLinks).toHaveBeenCalledWith(13))
    expect(screen.queryByTestId('client-link-off')).toBeNull()
    fireEvent.click(screen.getByTestId('client-link-make'))
    expect(await screen.findByTestId('client-link-url')).toHaveValue('https://box.example/api/v2/client-status/abc')
    expect(makeClientLink).toHaveBeenCalledWith(13, 'client status link (Migration page)')
  })

  it('says when the link cannot be opened from outside yet', async () => {
    makeClientLink.mockResolvedValue({ ok: true, detail: 'made', url: '/api/v2/client-status/abc' })
    render(<ClientLink accountId={13} />)
    fireEvent.click(await screen.findByTestId('client-link-make'))
    expect(await screen.findByTestId('client-link-local')).toHaveTextContent('cannot be opened from outside yet')
  })

  it('turns every link of the migration off', async () => {
    fetchClientLinks.mockResolvedValue({ accountId: 13, links: [{ id: 1, created_by: 'boss', created_at: 'x' },
      { id: 2, created_by: 'boss', created_at: 'y' }] })
    revokeClientLinks.mockResolvedValue({ ok: true, detail: '2 turned off' })
    render(<ClientLink accountId={13} />)
    fireEvent.click(await screen.findByText('Turn off 2 links'))
    await waitFor(() => expect(revokeClientLinks).toHaveBeenCalledWith(13, 'client status links turned off (Migration page)'))
  })
})
