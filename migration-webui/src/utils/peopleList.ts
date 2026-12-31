import { buildIdentityMap, fetchIdentityMapStatus } from '@/api/controlPlane'

const pause = (ms: number) => new Promise((done) => { setTimeout(done, ms) })

/** Makes the list of who is migrated (the User map) from both Workspaces and waits for it: seconds, or minutes for hundreds of
 *  people. Who is on it already stays as they are. */
export async function makePeopleList(accountId: number, reason: string): Promise<void> {
  if (!(await fetchIdentityMapStatus(accountId)).running) {
    const r = await buildIdentityMap(reason, true, accountId)
    if (!r.ok) throw new Error(r.detail || 'The list of people could not be started.')
  }
  for (let i = 0; i < 300; i += 1) {
    const s = await fetchIdentityMapStatus(accountId)
    if (!s.running) {
      if (s.mapped && s.tail.some((l) => l.startsWith('Schema initialised'))) return      // the last thing it says
      throw new Error(`The list of people could not be made. ${s.tail[s.tail.length - 1] ?? ''}`.trim())
    }
    await pause(2000)
  }
  throw new Error('The list of people is taking longer than it should. Come back to this page in a few minutes.')
}
