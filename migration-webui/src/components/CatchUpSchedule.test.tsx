import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'

const fetchCatchUp = vi.fn()
const setCatchUp = vi.fn()
vi.mock('@/api/controlPlane', () => ({
  fetchCatchUp: (...a: unknown[]) => fetchCatchUp(...a),
  setCatchUp: (...a: unknown[]) => setCatchUp(...a),
}))
import CatchUpSchedule from './CatchUpSchedule'

const onOnce = vi.fn()
describe('CatchUpSchedule', () => {
  beforeEach(() => { vi.clearAllMocks(); setCatchUp.mockResolvedValue({ ok: true, detail: 'saved' }) })

  it('says it is off and saves how often', async () => {
    fetchCatchUp.mockResolvedValue({ accountId: 13, everyHours: 0 })
    render(<CatchUpSchedule accountId={13} onOnce={onOnce} />)
    expect(screen.queryByText(/^Off\./)).toBeNull()      // not known yet: one that is on read "Off" until its answer came
    expect(screen.getByLabelText('How often')).toBeDisabled()      // and Save would have switched it off
    expect(screen.getByTestId('catch-up-save')).toBeDisabled()
    expect(await screen.findByText(/^Off\./)).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('How often'), { target: { value: '0.5' } })
    fireEvent.click(screen.getByTestId('catch-up-save'))
    await waitFor(() => expect(setCatchUp).toHaveBeenCalledWith(13, 0.5, 'catch-up every half hour (Migration page)'))
    fireEvent.click(screen.getByRole('button', { name: 'Catch up once…' }))
    expect(onOnce).toHaveBeenCalled()
  })

  it('shows the last and next catch-up, and what kept one from starting', async () => {
    const s = { accountId: 13, everyHours: 4, lastCatchUpAt: '2026-12-26T16:21:06Z', nextAt: '2026-12-26T20:21:06Z', stopped: null }
    fetchCatchUp.mockResolvedValue({ ...s, lastResult: 'not started: 409' })
    const { unmount } = render(<CatchUpSchedule accountId={13} onOnce={onOnce} />)
    expect(await screen.findByTestId('catch-up-state')).toHaveTextContent(/Every 4 hours\..*not started: 409/)
    unmount()
    fetchCatchUp.mockResolvedValue({ ...s, lastResult: 'started: pid 7' })
    render(<CatchUpSchedule accountId={13} onOnce={onOnce} />)
    expect(await screen.findByTestId('catch-up-state')).not.toHaveTextContent('pid')
  })

  it('says what happens when one takes longer than half an hour, and keeps a time it does not offer', async () => {
    fetchCatchUp.mockResolvedValue({ accountId: 13, everyHours: 0.5, stopped: null })
    const { unmount } = render(<CatchUpSchedule accountId={13} onOnce={onOnce} />)
    expect(await screen.findByTestId('catch-up-state')).toHaveTextContent(/^Every half hour\..*the next starts right after it\.$/)
    expect(screen.getByLabelText('How often')).toHaveValue('0.5')
    unmount()
    fetchCatchUp.mockResolvedValue({ accountId: 13, everyHours: 6, stopped: null })
    render(<CatchUpSchedule accountId={13} onOnce={onOnce} />)
    expect(await screen.findByTestId('catch-up-state')).toHaveTextContent('Every 6 hours.')
    expect(screen.getByLabelText('How often')).toHaveValue('6')
  })

  it('says when the schedule could not be read, and offers nothing to save', async () => {
    fetchCatchUp.mockRejectedValue(new Error('HTTP 500'))
    render(<CatchUpSchedule accountId={13} onOnce={onOnce} />)
    expect(await screen.findByText('The schedule could not be read: HTTP 500')).toBeInTheDocument()
    expect(screen.getByTestId('catch-up-save')).toBeDisabled()
  })

  it('says why it stopped', async () => {
    fetchCatchUp.mockResolvedValue({ accountId: 13, everyHours: 4, stopped: 'the migration is approved' })
    render(<CatchUpSchedule accountId={13} onOnce={onOnce} />)
    expect(await screen.findByTestId('catch-up-stopped')).toHaveTextContent('Stopped: the migration is approved.')
  })
})
