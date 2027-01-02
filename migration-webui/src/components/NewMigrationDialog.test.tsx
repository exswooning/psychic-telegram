import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({ fetchMe: vi.fn(), fetchMigrations: vi.fn(), openMigration: vi.fn() }))
vi.mock('@/api/controlPlane', () => api)
const calls = vi.hoisted(() => [] as string[])
vi.mock('@/api/migration', () => ({ chooseMigration: (id: number) => calls.push(`on ${id}`) }))
import NewMigrationDialog from './NewMigrationDialog'

/* New migration went to the setup of whichever client was on screen, so naming the next client would have set it up over
   that one. It must open a migration of its own, and be on it, before anything else opens. */
const row = (accountId: number, accountName: string, over = {}) => ({ accountId, accountName, ownerId: 1, sourceDomain: '', targetDomain: '', ...over })
const name = (v: string) => fireEvent.change(screen.getByLabelText('Client name'), { target: { value: v } })

describe('New migration', () => {
  beforeEach(() => {
    calls.length = 0
    api.fetchMe.mockResolvedValue({ id: 1 })
    api.fetchMigrations.mockResolvedValue({ migrations: [row(13, 'Client A', { sourceDomain: 'a.example', targetDomain: 'b.example' })] })
    api.openMigration.mockReset().mockResolvedValue({ ok: true, accountId: 14 })
    vi.stubGlobal('location', { assign: (to: string) => calls.push(to) })
  })
  afterEach(() => { vi.unstubAllGlobals() })

  it('opens a migration of its own and is on it before the guided setup', async () => {
    render(<NewMigrationDialog open onClose={vi.fn()} />)
    name('  Client B ')
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() => expect(calls).toEqual(['on 14', '/app/start?account=14']))
    expect(api.openMigration).toHaveBeenCalledWith('Client B')
  })
  it('pairs two Workspaces on the new migration too, never on the one being viewed', async () => {
    render(<NewMigrationDialog open onClose={vi.fn()} />)
    name('Client B')
    fireEvent.click(screen.getByRole('button', { name: 'Pair them instead' }))
    await waitFor(() => expect(calls).toEqual(['on 14', '/app/migrations?link=1&account=14']))
  })
  it('carries on with one of that name that was never set up, and with no other', async () => {
    api.fetchMigrations.mockResolvedValue({ migrations: [row(20, 'Client B', { sourceDomain: 'c.example' }), row(21, 'Client C'),
      row(22, 'Client B', { ownerId: 2 }), row(23, 'Client B')] })
    render(<NewMigrationDialog open onClose={vi.fn()} />)
    name('Client B')
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() => expect(calls).toEqual(['on 23', '/app/start?account=23']))
    expect(api.openMigration).not.toHaveBeenCalled()
  })
  it.each(['Continue', 'Pair them instead'])('asks for the name when %s is pressed without one, and opens nothing', async (button) => {
    render(<NewMigrationDialog open onClose={vi.fn()} />)
    name('   ')
    fireEvent.click(screen.getByRole('button', { name: button }))
    expect(await screen.findByText("Type the client's name first.")).toBeInTheDocument()
    expect(api.openMigration).not.toHaveBeenCalled()
    expect(calls).toEqual([])
  })
  it('says why when it is refused, and goes nowhere', async () => {
    api.openMigration.mockResolvedValue({ ok: false, accountId: null, detail: 'this login may hold 1 migration(s) and holds 1' })
    render(<NewMigrationDialog open onClose={vi.fn()} />)
    name('Client B')
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('may hold 1 migration(s)')
    expect(calls).toEqual([])
    expect(screen.getByRole('button', { name: 'Continue' })).toBeEnabled()
  })
})
