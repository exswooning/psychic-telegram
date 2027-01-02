import React from 'react'
import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

/* The pill is the only thing on screen that says work is happening, and it
   appears on every page. A reader who notices it has to be able to act on
   it -- before this, finding the run meant already knowing which page it
   lived on. */

const navigate = vi.fn()
vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>(
    'react-router-dom')
  return { ...actual, useNavigate: () => navigate }
})

const client = vi.hoisted(() => ({ fetchJob: vi.fn(), stopJob: vi.fn(), superadmin: true }))
vi.mock('@/api/client', () => ({
  fetchJob: client.fetchJob,
  fetchConfig: vi.fn().mockResolvedValue({ host: {} }),
  stopJob: client.stopJob,
}))
vi.mock('@/api/controlPlane', () => ({
  fetchMe: () => Promise.resolve({ id: 1, is_superadmin: client.superadmin }),
  logout: vi.fn(),
  fetchOwedGrants: vi.fn().mockResolvedValue({ migrations: [] }),
}))

import Layout from './Layout'
import { useMigrationStore } from '@/store'

describe('running job pill', () => {
  it('goes to Jobs when clicked', async () => {
    client.fetchJob.mockResolvedValue({
      running: true, name: 'wipe tenant data', elapsed: 23.9,
      progressPct: null, etaSeconds: null, lines: [],
    })
    render(<MemoryRouter><Layout><div /></Layout></MemoryRouter>)
    const pill = await screen.findByTestId('running-job-pill')
    fireEvent.click(pill)
    await waitFor(() => expect(navigate).toHaveBeenCalledWith('/jobs'))
  })

  it('is reachable from the keyboard', async () => {
    client.fetchJob.mockResolvedValue({
      running: true, name: 'seed', elapsed: 5,
      progressPct: 12, etaSeconds: null, lines: [],
    })
    render(<MemoryRouter><Layout><div /></Layout></MemoryRouter>)
    const pill = await screen.findByTestId('running-job-pill')
    expect(pill).toHaveAttribute('tabindex', '0')
    fireEvent.keyDown(pill, { key: 'Enter' })
    await waitFor(() => expect(navigate).toHaveBeenCalledWith('/jobs'))
  })

  it('says what it is for, for a screen reader', async () => {
    client.fetchJob.mockResolvedValue({
      running: true, name: 'seed', elapsed: 5,
      progressPct: null, etaSeconds: null, lines: [],
    })
    render(<MemoryRouter><Layout><div /></Layout></MemoryRouter>)
    const pill = await screen.findByTestId('running-job-pill')
    expect(pill.getAttribute('aria-label')).toMatch(/open Jobs/)
  })
})

describe('stopping the running job, from any page', () => {
  const run = (over = {}) => {
    client.fetchJob.mockResolvedValue({ running: true, name: 'migrate', elapsed: 60, progressPct: 40, etaSeconds: 5400, lines: [], external: false, ...over })
    render(<MemoryRouter><Layout><div /></Layout></MemoryRouter>)
  }
  it('is one visible button, which asks first', async () => {
    const ask = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true)
    run()
    const stop = await screen.findByRole('button', { name: 'Stop the running job' })
    fireEvent.click(stop)
    expect(client.stopJob).not.toHaveBeenCalled()
    fireEvent.click(stop)
    expect(client.stopJob).toHaveBeenCalledTimes(1)
    ask.mockRestore()
  })
  it('is not offered for a job another account started', async () => {
    run({ external: true })
    await screen.findByTestId('running-job-pill')
    expect(screen.queryByRole('button', { name: 'Stop the running job' })).toBeNull()
  })
  it('says how long is left', async () => {
    run()
    expect(await screen.findByTestId('running-job-pill')).toHaveTextContent('about 1h 30m left')
  })
})

describe('a full machine', () => {
  const at = (memory: number, disk: number) => {
    client.fetchJob.mockResolvedValue({ running: false, name: '', elapsed: 0, lines: [] })
    useMigrationStore.setState({ metrics: { ...useMigrationStore.getState().metrics, ram: { used: 0, total: 0, percentage: memory }, disk: { used: 0, total: 0, percentage: disk } } })
    render(<MemoryRouter><Layout><div /></Layout></MemoryRouter>)
  }
  it('warns the operator', async () => {
    at(91, 93)
    await waitFor(() => expect(document.querySelector('.MuiBadge-badge')?.textContent).toBe('2'))
    fireEvent.click(screen.getByRole('button', { name: 'Notifications' }))
    expect(await screen.findByText(/Memory at 91%/)).toBeInTheDocument()
    expect(screen.getByText(/Disk at 93%/)).toBeInTheDocument()
  })
  it('is not a client\'s business', async () => {
    client.superadmin = false
    at(91, 93)
    fireEvent.click(await screen.findByRole('button', { name: 'Notifications' }))
    expect(await screen.findByText('Nothing to report')).toBeInTheDocument()
    client.superadmin = true
  })
})
