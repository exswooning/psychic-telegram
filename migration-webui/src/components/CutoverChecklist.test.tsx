import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'

const fetchCutover = vi.fn()
const checkCutover = vi.fn()
const giveAddresses = vi.fn()
vi.mock('@/api/controlPlane', () => ({
  giveAddresses: (...a: unknown[]) => giveAddresses(...a),
  fetchCutover: (...a: unknown[]) => fetchCutover(...a),
  checkCutover: (...a: unknown[]) => checkCutover(...a),
}))
import CutoverChecklist from './CutoverChecklist'

const SWITCH = { recordedAt: '2026-12-17T15:30:00Z', appliedAt: '2026-12-17T15:40:00Z',
  sides: { source: { from: 'x.example', to: 'old.x.example' }, target: { from: 'new.x.example', to: 'x.example' } } }
const rows = (n: number) => Array.from({ length: n }, (_, i) => ({ label: `p${i}@x.example`, status: 'action', detail: 'ask' }))

describe('CutoverChecklist', () => {
  beforeEach(() => { vi.clearAllMocks() })

  it('shows nothing until something has migrated', async () => {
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

  it('prepares a switch: checks on request, and hands over the message without sending it', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.assign(navigator, { clipboard: { writeText } })
    fetchCutover.mockResolvedValue({ accountId: 13, switch: null, checkedAt: null, items: [
      { key: 'signatures', title: 'Signatures', status: 'unknown', detail: 'not checked yet', rows: [] }] })
    checkCutover.mockResolvedValue({ accountId: 13, switch: null, checkedAt: '2026-12-27T16:31:00Z', items: [
      { key: 'signatures', title: 'Signatures', status: 'action', detail: '2 to ask about', rows: [],
        message: { to: ['a@x.example', 'b@x.example'], text: 'Please keep a copy' } }] })
    render(<CutoverChecklist accountId={13} />)
    expect(await screen.findByTestId('cutover')).toHaveTextContent('Before the domain switch')
    expect(screen.getByTestId('cutover')).toHaveTextContent('Not checked yet.')
    fireEvent.click(screen.getByText('Check now'))
    expect(await screen.findByTestId('cutover-message')).toHaveTextContent('Bitport does not send this')
    fireEvent.click(screen.getByText('Copy message'))
    expect(await screen.findByText('Copied')).toBeInTheDocument()
    fireEvent.click(screen.getByText('Copy addresses'))
    await waitFor(() => expect(writeText).toHaveBeenLastCalledWith('a@x.example, b@x.example'))
    expect(writeText).toHaveBeenCalledWith('Please keep a copy')
  })

  it('gives everyone their address only after asking, then says how it went and reads the list again', async () => {
    const day = (detail: string) => ({ accountId: 13, switch: null, checkedAt: null, items: [
      { key: 'day', title: 'On the day', status: 'waiting', detail, rows: [], steps: ['one', 'two'],
        action: { label: 'Give everyone their address', ask: 'Do this once the new Workspace has x.example' } }] })
    fetchCutover.mockResolvedValueOnce(day('before')).mockResolvedValue(day('read again'))
    giveAddresses.mockResolvedValue({ ok: false, detail: 'Google refused the first address, so nothing was changed.' })
    render(<CutoverChecklist accountId={13} />)
    fireEvent.click(await screen.findByTestId('give-addresses'))
    expect(await screen.findByText('Do this once the new Workspace has x.example')).toBeInTheDocument()
    expect(giveAddresses).not.toHaveBeenCalled()
    expect(screen.getByText('Confirm')).toBeDisabled()
    fireEvent.change(screen.getByLabelText(/Reason/), { target: { value: 'the domain is there' } })
    fireEvent.click(screen.getByText('Confirm'))
    await waitFor(() => expect(giveAddresses).toHaveBeenCalledWith(13, 'the domain is there'))
    expect(await screen.findByText(/nothing was changed/)).toBeInTheDocument()
    await waitFor(() => expect(screen.getByTestId('cutover-day')).toHaveTextContent('read again'))
  })

  it('waits for the switch to be applied before it offers a check', async () => {
    fetchCutover.mockResolvedValue({ accountId: 11, switch: { ...SWITCH, appliedAt: null }, items: [
      { key: 'switch', title: 'Domain switch', status: 'waiting', detail: 'recorded', rows: [] }] })
    render(<CutoverChecklist accountId={11} />)
    expect(await screen.findByTestId('cutover-switch')).toHaveTextContent('recorded')
    expect(screen.getByTestId('cutover')).toHaveTextContent('The domain switch')
    expect(screen.queryByText('After the domain switch')).toBeNull()
    expect(screen.queryByTestId('cutover-check')).toBeNull()
  })
})
