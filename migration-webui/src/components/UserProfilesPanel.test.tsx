import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import UserProfilesPanel from './UserProfilesPanel'
import { fetchUserProfiles } from '@/api/controlPlane'

vi.mock('@/api/controlPlane', () => ({ fetchUserProfiles: vi.fn(), startUserProfileSync: vi.fn() }))

describe('UserProfilesPanel', () => {
  it('promises profile details only where an administrator can show them (lesson 289)', async () => {
    vi.mocked(fetchUserProfiles).mockResolvedValue({ profiles: [], adminless: true })
    const { unmount } = render(<UserProfilesPanel accountId={7} busy={false} />)
    expect(await screen.findByText(/Each new account gets the name its owner has/)).toBeInTheDocument()
    expect(screen.queryByRole('button')).toBeNull()
    unmount()
    vi.mocked(fetchUserProfiles).mockResolvedValue({ profiles: [], adminless: false })
    render(<UserProfilesPanel accountId={7} busy={false} />)
    expect(await screen.findByRole('button', { name: 'Sync target profiles' })).toBeInTheDocument()
    expect(screen.queryByText(/Each new account gets the name/)).toBeNull()
  })
})
