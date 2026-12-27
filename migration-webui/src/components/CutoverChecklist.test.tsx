import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'

const fetchCutover = vi.fn()
const checkCutover = vi.fn()
vi.mock('@/api/controlPlane', () => ({
  fetchCutover: (...a: unknown[]) => fetchCutover(...a),
  checkCutover: (...a: unknown[]) => checkCutover(...a),
}))
import CutoverChecklist from './CutoverChecklist'

const SWITCH = { recordedAt: '2026-12-17T15:30:00Z', appliedAt: '2026-12-17T15:40:00Z',
  sides: { source: { from: 'x.example', to: 'old.x.example' }, target: { from: 'new.x.example', to: 'x.example' } } }
const rows = (n: number) => Array.from({ length: n }, (_, i) => ({ label: `p${i}@x.example`, status: 'action', detail: 'ask' }))

describe('CutoverChecklist', () => {
  beforeEach(() => { vi.clearAllMocks() })

  it('shows nothing before a domain switch is recorded', async () => {
    fetchCutover.mockResolvedValue({ accountId: 11, switch: null })
    const { container } = render(<CutoverChecklist accountId={11} />)
    await waitFor(() => expect(fetchCutover).toHaveBeenCalledWith(11))
    expect(container).toBeEmptyDOMElement()
  })

  it('lists each item with what is left, only the rows still to do, and checks again', async () => {
    fetchCutover.mockResolvedValue({ accountId: 11, switch: SWITCH, checkedAt: '2026-12-17T16:31:00Z', items: [
      { key: 'finalDelta', title: 'Final Delta', status: 'ok', detail: 'finished', at: '2026-12-17T16:30:00Z' },
      { key: 'signatures', title: 'Signatures on the new addresses', status: 'error', detail: '1 not carried',
        rows: [{ label: 'a@x.example', status: 'ok', detail: 'set on a@x.example' },
               { label: 'b@x.example', status: 'error', detail: 'the old account has one' }] },
      { key: 'apps', title: 'Apps people signed into with Google', status: 'action', detail: '14 to sign back in',
        rows: rows(14) },
    ] })
    checkCutover.mockResolvedValue({ accountId: 11, switch: SWITCH, items: [] })
    render(<CutoverChecklist accountId={11} />)
    expect(await screen.findByTestId('cutover')).toHaveTextContent('target new.x.example → x.example')
    const sig = screen.getByTestId('cutover-signatures')
    expect(sig).toHaveTextContent('b@x.example: the old account has one')
    expect(sig).not.toHaveTextContent('set on a@x.example')
    expect(screen.getByTestId('cutover-apps')).toHaveTextContent('and 2 more')
    expect(screen.getByTitle('problem')).toBeInTheDocument()
    fireEvent.click(screen.getByTestId('cutover-check'))
    await waitFor(() => expect(checkCutover).toHaveBeenCalledWith(11))
  })

  it('waits for the switch to be applied before it offers a check', async () => {
    fetchCutover.mockResolvedValue({ accountId: 11, switch: { ...SWITCH, appliedAt: null }, items: [
      { key: 'switch', title: 'Domain switch', status: 'waiting', detail: 'recorded', rows: [] }] })
    render(<CutoverChecklist accountId={11} />)
    expect(await screen.findByTestId('cutover-switch')).toHaveTextContent('recorded')
    expect(screen.queryByTestId('cutover-check')).toBeNull()
  })
})
