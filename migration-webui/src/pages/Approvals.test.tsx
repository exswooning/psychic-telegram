import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'

const decideConsent = vi.fn().mockResolvedValue({ id: 5, status: 'approved' })
vi.mock('@/api/controlPlane', () => ({
  fetchConsentRequests: () => Promise.resolve({ requests: [{ id: 5, account_id: 11, requested_by: 'op',
    requested_at: '2026-12-17T00:00:00Z', items: [{ title: 'What moves', detail: 'Email' }], note: 'client agreed by phone',
    status: 'pending', decided_by: null, decided_at: null, decision_note: null }] }),
  decideConsent: (...a: unknown[]) => decideConsent(...a),
}))
import Approvals from './Approvals'

describe('Approvals', () => {
  it('shows what was ticked, approves, and needs a reason to disapprove', async () => {
    render(<Approvals />)
    expect(await screen.findByText('What moves')).toBeInTheDocument()
    expect(screen.getByText(/client agreed by phone/)).toBeInTheDocument()
    expect(screen.getByTestId('disapprove-5')).toBeDisabled()
    fireEvent.click(screen.getByTestId('approve-5'))
    await waitFor(() => expect(decideConsent).toHaveBeenCalledWith(5, true, ''))
  })
})
