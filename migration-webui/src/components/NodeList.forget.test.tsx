import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'

const fetchFleet = vi.fn()
const forgetNode = vi.fn()
vi.mock('@/api/controlPlane', () => ({
  fetchFleet: () => fetchFleet(),
  forgetNode: (id: string) => forgetNode(id),
  setNodeTakesWork: vi.fn(),
}))
import NodeList from './NodeList'

const node = (id: string, healthy: boolean) => ({
  node_id: id, hostname: id, healthy, last_seen: '2026-11-12T05:27:26Z', takes_work: 1,
  users_done: 0, users_failed: 0, secondsSinceHeartbeat: healthy ? 5 : 3000000,
})

describe('forgetting a node', () => {
  beforeEach(() => {
    fetchFleet.mockResolvedValue([node('dead', false), node('live', true)])
    forgetNode.mockResolvedValue({ nodeId: 'dead', forgotten: true })
    vi.spyOn(window, 'confirm').mockReturnValue(true)
  })
  it('offers Forget only for an offline machine, and forgets it', async () => {
    render(<NodeList />)
    const btn = await screen.findByTestId('forget-dead')
    expect(screen.queryByTestId('forget-live')).toBeNull()
    fireEvent.click(btn)
    await waitFor(() => expect(forgetNode).toHaveBeenCalledWith('dead'))
  })
})
