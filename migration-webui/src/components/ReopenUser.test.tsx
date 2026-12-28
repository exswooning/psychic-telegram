import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import ReopenUser from './ReopenUser'

const reopenUser = vi.fn()
vi.mock('@/api/controlPlane', () => ({ reopenUser: (...a: unknown[]) => reopenUser(...a) }))

const confirm = (reason: string) => {
  fireEvent.change(screen.getByLabelText('Reason'), { target: { value: reason } })
  fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
}

describe('look at one person again', () => {
  beforeEach(() => reopenUser.mockReset())

  it('looks again only at what is ticked', async () => {
    reopenUser.mockResolvedValue({ ok: true, actionId: 1, detail: 'reopened gmail for a@src' })
    render(<ReopenUser email="a@src" />)
    fireEvent.click(screen.getByTestId('reopen-gmail'))
    expect(screen.getByTestId('reopen-go')).toHaveTextContent('Look at Email again')
    fireEvent.click(screen.getByTestId('reopen-go'))
    confirm('mail really has more')
    await waitFor(() => expect(reopenUser).toHaveBeenCalledWith('a@src', ['gmail'], 'mail really has more', undefined))
    expect(await screen.findByText(/^Done. The next run looks at Email again/)).toBeTruthy()
  })

  it('with nothing ticked, looks at everything again', async () => {
    reopenUser.mockResolvedValue({ ok: true, actionId: 1, detail: 'reopened a@src whole' })
    render(<ReopenUser email="a@src" />)
    expect(screen.getByTestId('reopen-go')).toHaveTextContent('Look at everything again')
    fireEvent.click(screen.getByTestId('reopen-go'))
    confirm('rerun everything')
    await waitFor(() => expect(reopenUser).toHaveBeenCalledWith('a@src', [], 'rerun everything', undefined))
  })
})
