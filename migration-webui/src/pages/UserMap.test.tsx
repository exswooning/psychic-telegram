import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

let rows = [
  { source_email: 'a@old.com', target_email: 'a@new.com', entity_type: 'user', status: 'DONE' },
  { source_email: 'b@old.com', target_email: 'b@new.com', entity_type: 'user', status: 'PENDING', mail_email: 'inbox@new.com' },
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

  it('a person\'s mail can go apart from the rest; right-click undoes a socket', async () => {
    show()
    await waitFor(() => expect(screen.getByTestId('source-a@old.com')).toBeTruthy())
    expect(screen.getByTestId('target-b@new.com')).toBeTruthy()
    expect((screen.getByTestId('save-map') as HTMLButtonElement).disabled).toBe(true)

    fireEvent.contextMenu(screen.getByLabelText('drag Drive & rest of a@old.com'))    // a left out
    expect(screen.getByTestId('save-map')).toHaveTextContent('Save 1 change')
    fireEvent.contextMenu(screen.getByLabelText('drag Mail of b@old.com'))           // b's mail back with the rest
    expect(screen.getByTestId('save-map')).toHaveTextContent('Save 2 changes')
    fireEvent.click(screen.getByTestId('save-map'))
    await waitFor(() => expect(saveIdentityMap).toHaveBeenCalledWith('hand-mapped on the User map', [
      { source: 'a@old.com', target: '', mail: '' }, { source: 'b@old.com', target: 'b@new.com', mail: '' }], 5))
  })

  it('shows who is in the old Workspace but not in the migration (lesson 222)', async () => {
    rows = [...rows, { source_email: 'nina@old.com', target_email: '', entity_type: 'user', status: 'NOT MIGRATED' }]
    show()
    await waitFor(() => expect(screen.getByTestId('source-nina@old.com')).toHaveTextContent('not migrated'))
    expect(screen.getByText(/3 people · 1 with mail apart · 1 not in this migration/)).toBeTruthy()
    expect((screen.getByTestId('save-map') as HTMLButtonElement).disabled).toBe(true)
  })

  it('sends an empty map to Get started, which makes it', async () => {
    rows = []
    show()
    await waitFor(() => expect(screen.getByRole('button', { name: 'Get started' })).toBeTruthy())
  })
})
