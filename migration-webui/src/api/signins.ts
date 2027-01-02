/* Adminless source: each person signs in once (api_server /api/v2/signins). Its own small fetch, the same base and
   cookie as controlPlane.ts, so pages whose tests mock controlPlane wholesale need not know about it. */
const base = () => localStorage.getItem('cp_base') || import.meta.env.VITE_CP_BASE || window.location.origin
async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(`${base()}${path}`, { ...init, credentials: 'include',
    headers: { 'Content-Type': 'application/json', 'X-Operator': localStorage.getItem('cp_operator') ?? '' } })
  const body = await r.json().catch(() => ({}))
  if (!r.ok) throw new Error(typeof body.detail === 'string' ? body.detail : `${path}: ${r.status}`)
  return body as T
}

/** `status`: how far this person's migration is; null for who signed in and is not in it yet. `again`: Google no longer
 *  accepts their sign-in. */
export interface SigninPerson { user: string; signedIn: boolean; again?: boolean; since: string | null; link: string; status?: string | null }
/** `returnAddress`: what the sign-in app must hold. `off` (only when asked to check): Google services nobody switched on for it,
 *  or that none of those asked has. `people` names who has not signed in too; `everybody` false: Google does not say who else
 *  has an account there. */
export interface Signins { adminless: boolean; domain?: string; returnAddress?: string; link?: string; people?: SigninPerson[];
  signedIn?: number; everybody?: boolean; localOnly?: boolean; running?: boolean; off?: string[] }
export const fetchSignins = (accountId: number, check = false) =>
  call<Signins>(`/api/v2/signins?account_id=${accountId}${check ? '&check=true' : ''}`)
export const uploadSigninClient = (accountId: number, client: unknown, domain = '') =>
  call<{ ok: boolean; link: string }>(`/api/v2/signins/client?account_id=${accountId}&domain=${encodeURIComponent(domain)}`,
    { method: 'PUT', body: JSON.stringify(client) })

export interface MapPerson { source: string; target: string | null; status: string; moved: Record<string, number>;
  found: { files: number; messages: number } | null; result: string | null; waitingOnThem: Record<string, number>;
  waitingTotal: number; waitingLands: string | null }
export interface MapShared { kind: string; source: string; target: string | null; via: string | null; detail: string | null }
export interface MigrationMap { adminless: boolean; people: MapPerson[]; shared: MapShared[]; cannotMove: string[];
  summary: { people: number; byStatus: Record<string, number>; waitingItems: number; waitingOnPeople: number; shared: number } }
export const fetchMigrationMap = (accountId: number) => call<MigrationMap>(`/api/v2/migration-map?account_id=${accountId}`)
