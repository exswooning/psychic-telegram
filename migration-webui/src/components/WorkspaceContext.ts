import { createContext, useContext, useSyncExternalStore } from 'react'
import type { Account, OwedGrants } from '@/api/controlPlane'
import type { ConfigPayload, HostInfo, JobStatus } from '@/api/client'
export interface WorkspaceState {
  account: Account | null
  config: ConfigPayload['config'] | null
  host: HostInfo | null
  job: JobStatus | null
  owed: OwedGrants['migrations']
  /** New migrations waiting for this supervisor's approval; never their own. */
  approvals?: number
}
export const WorkspaceContext = createContext<WorkspaceState | null>(null)
export const useWorkspaceContext = () => useContext(WorkspaceContext)

/** Simple: the few places everyone needs. Full: every daily tool in the menu. Kept per browser; nothing is ever removed, only
 *  moved to All tools and search. */
const VIEW = 'bitport.fullView', VIEW_CHANGED = 'bitport-view'
let fullView = (() => { try { return localStorage.getItem(VIEW) === '1' } catch { return false } })()
export const setFullView = (full: boolean) => {
  fullView = full
  try { localStorage.setItem(VIEW, full ? '1' : '0') } catch { /* no storage (a private window): it holds until the page closes */ }
  window.dispatchEvent(new Event(VIEW_CHANGED))
}
export const useFullView = () => useSyncExternalStore(
  (cb) => { window.addEventListener(VIEW_CHANGED, cb); return () => window.removeEventListener(VIEW_CHANGED, cb) }, () => fullView)
