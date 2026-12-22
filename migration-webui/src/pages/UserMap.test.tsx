import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

let rows = [
  { source_email: 'a@old.com', target_email: 'a@new.com', entity_type: 'user', status: 'DONE' },
  { source_email: 'b@old.com', target_email: 'b@new.com', entity_type: 'user', status: 'PENDING' },
]
const saveIdentityMap = vi.fn().mockResolvedValue({ ok: true, actionId: 1, detail: '1 change(s) saved' })
vi.mock('@/hooks/useViewedAccount', () => ({ useViewedAccount: () => 5 }))
vi.mock('@/api/controlPlane', () => ({
  fetchIdentityMap: () => Promise.resolve({ rows }),
  saveIdentityMap: (...a: unknown[]) => saveIdentityMap(...a),
  fetchMe: () => Promise.resolve({ id: 1 }),
  migrationOf: (m: { id: number }) => m.id,
}))

import UserMap from './UserMap'

const show = () => render(<MemoryRouter><UserMap /></MemoryRouter>)

describe('UserMap', () => {
  beforeEach(() => { saveIdentityMap.mockClear() })

  it('shows both sides and saves a person taken out of the map (right-click on their socket)', async () => {
    show()
    await waitFor(() => expect(screen.getByTestId('source-a@old.com')).toBeTruthy())
    expect(screen.getByTestId('target-b@new.com')).toBeTruthy()
    expect((screen.getByTestId('save-map') as HTMLButtonElement).disabled).toBe(true)

    fireEvent.contextMenu(screen.getByLabelText('drag a wire from a@old.com'))
    expect(screen.getByTestId('save-map')).toHaveTextContent('Save 1 change')
    expect(screen.getByText(/moved again to the new account/)).toBeTruthy()   // a@ was DONE
    fireEvent.click(screen.getByTestId('save-map'))
    await waitFor(() => expect(saveIdentityMap).toHaveBeenCalledWith(
      'hand-mapped on the User map', [{ source: 'a@old.com', target: '' }], 5))
  })

  it('sends an empty map to the Setup Wizard', async () => {
    rows = []
    show()
    await waitFor(() => expect(screen.getByText(/No one is mapped yet/)).toBeTruthy())
  })
})
