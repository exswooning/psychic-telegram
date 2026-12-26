import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'

const fetchCatchUp = vi.fn()
const setCatchUp = vi.fn()
vi.mock('@/api/controlPlane', () => ({
  fetchCatchUp: (...a: unknown[]) => fetchCatchUp(...a),
  setCatchUp: (...a: unknown[]) => setCatchUp(...a),
}))
import CatchUpSchedule from './CatchUpSchedule'

describe('CatchUpSchedule', () => {
  beforeEach(() => { vi.clearAllMocks(); setCatchUp.mockResolvedValue({ ok: true, detail: 'saved' }) })

  it('says it is off and saves a number of hours', async () => {
    fetchCatchUp.mockResolvedValue({ accountId: 13, everyHours: 0 })
    render(<CatchUpSchedule accountId={13} />)
    expect(await screen.findByText(/^Off\./)).toBeInTheDocument()
    fireEvent.change(screen.getByTestId('catch-up-hours'), { target: { value: '4' } })
    fireEvent.click(screen.getByTestId('catch-up-save'))
    await waitFor(() => expect(setCatchUp).toHaveBeenCalledWith(13, 4, 'catch up every 4 h (Migration page)'))
  })

  it('shows the last and next catch-up and what happened', async () => {
    fetchCatchUp.mockResolvedValue({ accountId: 13, everyHours: 4, lastCatchUpAt: '2026-12-26T16:21:06Z',
      nextAt: '2026-12-26T20:21:06Z', lastResult: 'started: pid 7', stopped: null })
    render(<CatchUpSchedule accountId={13} />)
    expect(await screen.findByTestId('catch-up-state')).toHaveTextContent(/Every 4 hours\..*started: pid 7/)
  })

  it('says why it stopped', async () => {
    fetchCatchUp.mockResolvedValue({ accountId: 13, everyHours: 4, stopped: 'the migration is approved' })
    render(<CatchUpSchedule accountId={13} />)
    expect(await screen.findByTestId('catch-up-stopped')).toHaveTextContent('Stopped: the migration is approved.')
  })
})
