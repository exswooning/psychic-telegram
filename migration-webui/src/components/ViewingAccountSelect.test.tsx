import { render, screen, waitFor, fireEvent } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import ViewingAccountSelect from './ViewingAccountSelect'

const me = vi.hoisted(() => ({ superadmin: true }))
vi.mock('@/api/controlPlane', () => ({
  fetchMe: () => Promise.resolve({ id: 1, is_superadmin: me.superadmin }),
  fetchAdminAccounts: () => Promise.resolve([
    { id: 1, email: 'admin@bitport.local', source_domain: null, target_domain: null },
    { id: 7, email: 'c@x.com', source_domain: 's.com', target_domain: 't.com' }]),
}))
const mig = vi.hoisted(() => ({ to: vi.fn(), chosen: '' }))
vi.mock('@/api/migration', () => ({ CHANGED: 'bitport:migration-changed', chosenMigration: () => mig.chosen, switchMigration: mig.to }))

const Where = () => <div data-testid="where">{useLocation().search}</div>
const view = () => render(<MemoryRouter initialEntries={['/setup']}><ViewingAccountSelect /><Where /></MemoryRouter>)

describe('Viewing account selector', () => {
  beforeEach(() => { me.superadmin = true; mig.chosen = ''; mig.to.mockClear() })
  it('is hidden for a non-superadmin', async () => {
    me.superadmin = false
    view()
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.queryByTestId('viewing-account')).toBeNull()
  })
  it('says "My own account" when nothing is chosen, not a blank box', async () => {
    view()
    expect((await screen.findByRole('combobox')).textContent).toBe('My own account')
    expect(screen.getByTestId('where')).toBeEmptyDOMElement()
  })
  it('names the migration this tab is on, in the box and in the address', async () => {
    mig.chosen = '7'
    view()
    await waitFor(() => expect(screen.getByRole('combobox').textContent).toBe('s.com → t.com'))
    expect(screen.getByTestId('where')).toHaveTextContent('?account=7')
  })
  it('puts the tab on the account picked, and back on its own', async () => {
    mig.chosen = '1'
    view()
    fireEvent.mouseDown(await screen.findByRole('combobox'))
    fireEvent.click(await screen.findByText('s.com → t.com'))
    expect(mig.to).toHaveBeenLastCalledWith(7)
    fireEvent.mouseDown(screen.getByRole('combobox'))
    fireEvent.click(await screen.findByText('My own account'))
    expect(mig.to).toHaveBeenLastCalledWith(null)
  })
})
