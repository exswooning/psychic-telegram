/**
 * controlPlane.ts
 * ===============
 * Client for api_server.py (port 8090) -- the Migration Command Center.
 *
 * Separate from client.ts on purpose. That file talks to webui.py (8080,
 * stdlib, polling); this one talks to the FastAPI control plane over a
 * WebSocket. Keeping them apart means the existing pages keep working
 * untouched if the control plane is not running, which is the normal state
 * on a node that is only executing migrations.
 */

// Overridable at runtime (not just at build time via VITE_CP_BASE) so a
// dashboard already loaded in a browser can be pointed at a different
// tunnel/port without a rebuild -- see the "VPS Connection" panel in
// Settings, which is the only place this setter is called from.
import { chosenMigration } from './migration'
import { coalesce } from './inflight'

// Production uses the public origin, including its API and WebSocket proxy.
// An empty production setting must not fall back to a developer's localhost.
const CP_BASE_DEFAULT = import.meta.env.VITE_CP_BASE || window.location.origin
let CP_BASE = localStorage.getItem('cp_base') || CP_BASE_DEFAULT

export const getCpBase = () => CP_BASE
export const setCpBase = (url: string) => {
  CP_BASE = url.replace(/\/+$/, '') || CP_BASE_DEFAULT
  localStorage.setItem('cp_base', CP_BASE)
}
// A websocket cannot carry a header, so the chosen migration rides in the query.
const cpWs = () => {
  const id = chosenMigration()
  return CP_BASE.replace(/^http/, 'ws') + '/ws' + (id ? `?bp_migration=${encodeURIComponent(id)}` : '')
}

/** Set once at login. Sent on every request; the server resolves it to a
 *  role and records it against every action in operator_actions_log. */
let OPERATOR = localStorage.getItem('cp_operator') ?? ''
export const setOperator = (name: string) => {
  OPERATOR = name
  localStorage.setItem('cp_operator', name)
}
export const getOperator = () => OPERATOR

/**
 * Probes an arbitrary base URL (not necessarily the one currently in use)
 * so the Settings panel can test a candidate address before committing to
 * it with setCpBase. /api/v2/whoami is the cheapest real round-trip: it
 * needs no reason code, mutates nothing, and still proves RBAC and CORS are
 * both working, not just that something is listening on the port.
 */
export async function checkConnection(base: string): Promise<{ ok: true; role: Role; ms: number } | { ok: false; error: string }> {
  const url = base.replace(/\/+$/, '') || CP_BASE_DEFAULT
  const started = performance.now()
  try {
    const res = await fetch(`${url}/api/v2/whoami`, {
      headers: { 'X-Operator': OPERATOR },
      credentials: 'include',
      signal: AbortSignal.timeout(5000),
    })
    const ms = Math.round(performance.now() - started)
    if (!res.ok) return { ok: false, error: `HTTP ${res.status}` }
    const op = (await res.json()) as Operator
    return { ok: true, role: op.role, ms }
  } catch (e: unknown) {
    const timeout = e instanceof Error && e.name === 'TimeoutError'
    return {
      ok: false,
      error: timeout ? 'timed out after 5s'
        : e instanceof Error ? e.message : String(e),
    }
  }
}

async function cpFetch<T>(path: string, init?: RequestInit): Promise<T> {
  // GET only. Coalescing a write would silently drop it.
  const method = (init?.method ?? 'GET').toUpperCase()
  if (method === 'GET') return coalesce(`${CP_BASE}${path}`, () => cpFetchRaw<T>(path, init))
  return cpFetchRaw<T>(path, init)
}

async function cpFetchRaw<T>(path: string, init?: RequestInit): Promise<T> {
  const read = (init?.method ?? 'GET').toUpperCase() === 'GET'
  const res = await fetch(`${CP_BASE}${path}`, {
    // Reads give up (see client.ts READ_TIMEOUT_MS); a write is never cut short.
    ...(read && !init?.signal ? { signal: AbortSignal.timeout(20_000) } : {}),
    ...init,
    // Carries the bp_session cookie an account signed in with -- it lives
    // on this server's own origin (CP_BASE), a different one than the page
    // itself (webui.py's), so the browser needs this opt-in to send it at
    // all. See api_server.py's CORS setup: allow_credentials=True exists
    // specifically to accept it back.
    credentials: 'include',
    headers: {
      'Content-Type': 'application/json',
      'X-Operator': OPERATOR,
      ...(init?.headers ?? {}),
    },
  }).catch((e) => {
    if (e instanceof Error && e.name === 'TimeoutError') throw new Error(`${path}: no answer after 20s`)
    throw e
  })
  if (!res.ok) {
    // FastAPI puts the human-readable cause in `detail`; surfacing the raw
    // status alone ("403") tells an operator nothing about what to do next.
    let detail = `HTTP ${res.status}`
    try {
      const body = await res.json()
      detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail)
    } catch { /* non-JSON error body -- keep the status */ }
    throw Object.assign(new Error(detail), { status: res.status })
  }
  return res.json() as Promise<T>
}

// -- types -----------------------------------------------------------------
export type Role = 'admin' | 'viewer'
export interface Operator { name: string; role: Role; account_id: number | null }

// -- SaaS accounts -----------------------------------------------------------
export interface Account {
  id: number; email: string; name: string; plan: string; created_at: string
  subscription_active: boolean; is_superadmin: boolean
  /** Opt-in per account (default off) -- whether this account may seed a
   *  tenant with fabricated test data. See accounts_auth.set_seed_enabled. */
  seed_enabled: boolean
  /** The Google Workspace domains this account migrates, from its
   *  tenant_configs rows. Empty until the wizard has run. An operator
   *  picking a tenant recognises "source.acme.com", not the address
   *  somebody signed up with. */
  source_domain?: string | null
  target_domain?: string | null
  /** The migration requests are about now: the one chosen, else this login's own. */
  migration_id?: number | null
  owner_id?: number | null
  pair_limit?: number
}

export const signup = (email: string, password: string, name: string, plan = 'trial') =>
  cpFetch<{ ok: boolean; accountId: number }>('/api/v2/auth/signup', {
    method: 'POST',
    body: JSON.stringify({ email, password, name, plan }),
  })

export const login = (email: string, password: string) =>
  cpFetch<{ ok: boolean; accountId: number }>('/api/v2/auth/login', {
    method: 'POST',
    body: JSON.stringify({ email, password }),
  })

// -- Admin (superadmin only -- see require_superadmin in api_server.py) -----
export const fetchAdminAccounts = () => cpFetch<Account[]>('/api/v2/admin/accounts')

export const setAccountSubscription = (accountId: number, active: boolean, reason: string) =>
  cpFetch<ActionResult>(`/api/v2/admin/accounts/${accountId}/subscription`, {
    method: 'POST',
    body: JSON.stringify({ reason, active }),
  })

export const setAccountSeedEnabled = (accountId: number, enabled: boolean, reason: string) =>
  cpFetch<ActionResult>(`/api/v2/admin/accounts/${accountId}/seed`, {
    method: 'POST',
    body: JSON.stringify({ reason, enabled }),
  })

/** A throwaway account: refused for a superadmin, your own, one with a tenant set up
 *  or a job running. The email typed back is the confirmation. */
/** A new account for a new tenant pair: the Setup Wizard configures the signed-in
 *  account, and sign-up is closed once an install has one. Superadmin only. */
export const createAccount = (email: string, password: string, name: string, reason: string) =>
  cpFetch<ActionResult>('/api/v2/admin/accounts', {
    method: 'POST',
    body: JSON.stringify({ reason, email, password, name }),
  })

export interface GcloudIdentity { config: string; accounts: string[] }

export interface TeardownSide {
  side: string; domain: string; project: string; clientId: string; keyFile: string
  loginKept: boolean; adminEmail: string; leftBecause: string
  /** false: the key is gone, so Bitport cannot get in, whatever is still set up there. */
  keyPresent?: boolean
  /** People whose own sign-in is kept (a source without an admin). */
  signIns?: number
}
export interface LifecycleView {
  accountId: number | null
  state: { approved_at?: string | null; approved_by?: string | null; teardown_due_at?: string | null
           torn_down_at?: string | null; last_result?: string | null; first_seen_at?: string }
  plan: TeardownSide[]
  teardownDays: number
  /** When Bitport last changed something in either Workspace, by its own records. */
  lastChangeAt?: string | null
  /** Tenants whose "Allow users to create projects" setup turned on for this migration
   *  and nobody has turned off yet. unattended: an admin login is kept, so approval does
   *  it; otherwise the card asks for the password once. */
  projectCreation?: { side: 'source' | 'target'; domain: string; admin: string
                      turnedOnAt: string; unattended: boolean
                      /** Which setting: Cloud project creation, or the Drive SDK. */
                      setting?: 'project_creation' | 'drive_sdk'; name?: string }[]
}

/** Turn a tenant's project creation back off; the password is used once, never kept. */
export const restoreProjectCreation = (side: 'source' | 'target', adminPassword = '',
                                       setting: 'project_creation' | 'drive_sdk' = 'project_creation') =>
  cpFetch<ActionResult>('/api/v2/project-creation/restore', {
    method: 'POST',
    body: JSON.stringify({ side, setting, admin_password: adminPassword,
                           reason: `turn ${setting.replace('_', ' ')} back off after the migration` }),
  })

/** Where this pair is in its end of life, and what its teardown will do. */
export const fetchLifecycle = (accountId?: number) =>
  cpFetch<LifecycleView>(accountId ? `/api/v2/lifecycle?account_id=${accountId}` : '/api/v2/lifecycle')

/** Take an approval back (a re-run is wanted), so no teardown is due. Superadmin only. */
export const undoApproval = (reason: string, accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/lifecycle/undo', {
    method: 'POST',
    body: JSON.stringify({ reason, account_id: accountId }),
  })

/** Which gcloud sign-ins this server holds. Superadmin only. */
export const fetchGcloudIdentities = () =>
  cpFetch<{ identities: GcloudIdentity[] }>('/api/v2/gcloud/identities')

/** Approve a migration as complete -- which also revokes every gcloud sign-in on this
 *  server (a tenant admin's must not outlive its migration). Superadmin only. */
export const approveMigrationComplete = (reason: string, accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/migrations/approve', {
    method: 'POST',
    body: JSON.stringify({ reason, account_id: accountId }),
  })

export const deleteAccount = (accountId: number, confirmEmail: string, reason: string) =>
  cpFetch<ActionResult>(`/api/v2/admin/accounts/${accountId}/delete`, {
    method: 'POST',
    body: JSON.stringify({ reason, confirm_email: confirmEmail }),
  })

/** One run's kept numbers, labelled with the domains it ran between. */
export interface RunMetrics {
  runKey: string; kind: string; sourceDomain: string | null; targetDomain: string | null
  startedAt: string; updatedAt: string
  calls?: number; retries?: number; failures?: number; p50?: number; p95?: number
  elapsed_sec?: number; requests_per_sec?: number; peak_requests_per_sec?: number | null
  peak_rss_mb?: number | null; peak_workers?: number | null
}
export const fetchMetricRuns = (accountId: number) =>
  cpFetch<{ accountId: number; runs: RunMetrics[] }>(`/api/v2/metrics/${accountId}/runs`)

export interface RateCeiling { tenant: string; ceiling: number; updated_at: string }
/** The per-project Drive rate each tenant side has proven; a fresh run starts there. */
export const fetchRateCeilings = (accountId: number) =>
  cpFetch<{ accountId: number; ceilings: RateCeiling[] }>(`/api/v2/rate-ceilings/${accountId}`)
export const forgetRateCeiling = (accountId: number, tenant: string, reason: string) =>
  cpFetch<ActionResult>(`/api/v2/rate-ceilings/${accountId}/forget`, {
    method: 'POST',
    body: JSON.stringify({ reason, tenant }),
  })

/** The next migrate reattempts these services for this user; none named = the whole user. */
export const reopenUser = (sourceEmail: string, services: string[], reason: string,
                           accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/users/reopen', {
    method: 'POST',
    body: JSON.stringify({ reason, source_email: sourceEmail, services, account_id: accountId }),
  })

export const logout = () => cpFetch<{ ok: boolean }>('/api/v2/auth/logout', { method: 'POST' })

export const fetchMe = () => cpFetch<Account>('/api/v2/auth/me')
/** The migration this browser is on: the one chosen in the header, else the login's
 *  own. Not `me.id` -- live, One-to-one and Tally showed gorkhatweed.com's users
 *  while s. -> t. was the migration chosen. */
export const migrationOf = (me: Account) => me.migration_id ?? me.id

export interface FleetNode {
  node_id: string
  hostname: string | null
  location: string | null
  code_commit: string | null
  last_seen: string
  cpu_pct: number | null
  ram_pct: number | null
  disk_pct: number | null
  active_job: string | null
  job_pid: number | null
  transfer_mode: string | null
  users_done: number
  users_running: number
  users_failed: number
  error_rate: number
  /** Whether this machine may pick up work at all -- ANDed with the
   *  tenant's directive, so one laptop can sit out a run. */
  takes_work?: number
  /** What the machine IS, as opposed to how busy it is. Null on an older
   *  node, or for any one reading it could not take. */
  cpu_cores?: number | null
  ram_gb?: number | null
  disk_gb?: number | null
  platform?: string | null
  /** A node running seed_sandbox.py directly, outside main.py -- parsed
   *  from its own "still seeding: X/Y users done ... (Z in flight)" line,
   *  so it shows up on the seed job's own page rather than as an idle row
   *  on /nodes. Null/undefined on a node that isn't seeding. */
  seed_domain?: string | null
  seed_users_done?: number | null
  seed_users_total?: number | null
  seed_in_flight?: number | null
  seed_req_per_sec?: number | null
  seed_retried_pct?: number | null
  /** A user that never produced a result at all -- distinct from the
   *  per-item warnings a FINISHED user can still carry. "<email>: <reason>",
   *  truncated at the source. */
  seed_last_failure?: string | null
  /** Derived server-side from last_seen, not stored -- a node that dies
   *  cannot mark itself down, so liveness has to be computed on read. */
  healthy: boolean
  secondsSinceHeartbeat: number | null
}

export interface UserProgress {
  source_email: string
  target_email: string
  status: 'PENDING' | 'RUNNING' | 'DONE' | 'FAILED'
  services_done: string
  itemsDone: number
  itemsFailed: number
  itemsSkipped: number
  percent: number
}

export interface FailureRow {
  id: number
  source_user: string
  item_id: string
  item_type: string
  status: string
  error_message: string | null
  timestamp: string
}

export interface ForensicDetail {
  sourceUser: string
  itemId: string
  attempts: Array<{
    id: number; item_type: string; status: string
    error_message: string | null; timestamp: string; bytes_moved: number
  }>
  mapping: { target_id: string; type: string; source_name: string | null } | null
  identity: { target_email: string; status: string } | null
  /** A FAILED row that nonetheless has a mapping was fixed by a later pass.
   *  Without this the UI invites operators to retry finished work. */
  supersededBySuccess: boolean
}

export interface PublicShare {
  id: number; tenant: string; user_email: string; file_id: string
  file_name: string | null; grant_type: string; role: string; detected_at: string
}

export interface OperatorAction {
  id: number; started_at: string; finished_at: string | null
  actor: string; actor_role: string; action: string; target: string | null
  reason: string; outcome: 'PENDING' | 'OK' | 'FAILED' | 'REFUSED'; detail: string | null
}

// -- reads -----------------------------------------------------------------
export const fetchWhoami = () => cpFetch<Operator>('/api/v2/whoami')
export const fetchFleet = () => cpFetch<FleetNode[]>('/api/v2/fleet')

export interface ActiveJobRow {
  account_id: number | null; job_name: string; pid: number | null; started_at: string
  /** When a Stop was first sent to it; the server forces the next Stop. */
  stop_asked_at?: string | null
  /** A Repair (a thread in the API, no pid): its current step of repair.REPAIR_STEPS. */
  progress?: { index: number; total: number; step: string; startedAt?: string } | null
}
// job_admission.py's admission table, unscoped by caller -- the one place
// that shows what's occupying the shared capacity slot regardless of which
// account is asking. See RunningNow.tsx: the other sources here (webui.py's
// per-account Job, full-setup/status's own ps scan) only ever see the
// CALLING account's own job, so another account's run -- exactly what a
// "capacity is full" refusal is usually caused by -- was invisible.
export const fetchActiveJobs = () => cpFetch<ActiveJobRow[]>('/api/v2/active-jobs')
export const fetchUsers = () => cpFetch<UserProgress[]>('/api/v2/users')
export const fetchFailures = (user?: string) =>
  cpFetch<FailureRow[]>(`/api/v2/failures${user ? `?source_user=${encodeURIComponent(user)}` : ''}`)
export const fetchForensics = (user: string, itemId: string) =>
  cpFetch<ForensicDetail>(`/api/v2/forensics/${encodeURIComponent(user)}/${encodeURIComponent(itemId)}`)
export const fetchPublicShares = (tenant = 'target') =>
  cpFetch<PublicShare[]>(`/api/v2/public-shares?tenant=${tenant}`)
export const fetchActions = () => cpFetch<OperatorAction[]>('/api/v2/actions')

// -- writes ----------------------------------------------------------------
// Every one takes a `reason`. The server rejects a request without one at the
// type layer (422) before any handler logic runs, so this is not merely a
// UI convention that a future caller could skip.
export interface ActionResult { ok: boolean; actionId: number; detail: string }

/** Who moves the mail. `split` is the full-run default; `engine`: this tool moves all of
 *  it. `dms`: Google's Data Migration Service does, and this run does everything
 *  else. `split`: this tool moves only mail that carries a Drive link, rewriting
 *  it, and the DMS moves the rest AFTER the run. */
export type MailMode = 'engine' | 'dms' | 'split'

/** How Drive content moves. Left out, the account gets the server's own default.
 *  `download_upload` streams every file's bytes through the migration host itself --
 *  works between any two tenants, but is bounded by that host's own CPU/network.
 *  `server_side` asks Drive to copy the file itself, never touching this host, but
 *  needs a per-user staging shared drive that depends on the target tenant's
 *  external-sharing settings actually allowing it. `move` moves the file itself through
 *  that drive: it LEAVES the source (no copy, no 750 GB a day, same id, history and
 *  comments), needs the source admin to let content leave, and is sent only with
 *  `confirmMove` = "MOVE". */
export type TransferMode = 'download_upload' | 'server_side' | 'move'

/** Per-launch overrides for measured runs; each omitted = the job sizes itself. */
export interface MigrationTuning {
  userWorkers?: number
  driveFileWorkers?: number
  /** 0 = no cap. */
  mappingCacheUserCap?: number
  /** Every optional pass whose scopes are granted. The server's default is on. */
  fullFidelity?: boolean
  /** OS processes each pass is split across. */
  processes?: number
}

/** Split mail's link scan: Gmail search names the candidates, or every message is read. */
export type MailLinkScan = 'search' | 'exhaustive'

/** One user's latest split-mail link scan, as the engine recorded it. */
export interface MailLinkScanReport {
  source: string; mode: MailLinkScan; state: 'SEARCHING' | 'READING' | 'DONE' | 'BLOCKED' | 'INTERRUPTED'
  startedAt: string; finishedAt?: string; messages?: number; candidates?: number
  searches?: Record<string, number>; knownLinkMessages?: number | null; recallMissed?: number | null
  examined: number; blocked: number; notRead: number; bodiesRead: number; bytesRead: number
  attachmentReads: number; listCalls: number; searchSeconds?: number; scanSeconds?: number; maxRssMb?: number
  scanWorkers?: number; scanQps?: number | null
  /** Links to source files the source answers 404 for: not rewritten, not blocking. */
  unreachableLinks?: number
}

/** What the server answers when a start was set for an hour instead of now. */
export interface ScheduledStart { id: number; runAt: string }
export interface ScheduledRun { id: number; accountId: number; runAt: string; status: string; detail: string; requestedBy: string; kind?: string | null }
/** run_digest.py from the UI: bookmark an experiment's logs, fold what it wrote into a digest. */
export interface ExperimentRow { name: string; startedAt: string | null; building: boolean; digestAt: string | null }
export const fetchExperiments = (accountId: number, name?: string) =>
  cpFetch<{ experiments: ExperimentRow[]; digest?: string }>(
    `/api/v2/experiments?account_id=${accountId}${name ? `&name=${encodeURIComponent(name)}` : ''}`)
export const experimentAction = (name: string, action: 'start' | 'digest', accountId: number, reason: string) =>
  cpFetch<ActionResult>(`/api/v2/experiments/${encodeURIComponent(name)}/${action}`,
    { method: 'POST', body: JSON.stringify({ reason, account_id: accountId }) })

/** A migration's catch-up every N hours (catch_up.py): 0.5 = half an hour, 0 = off; `stopped` says why it no longer runs. */
export interface CatchUpSchedule {
  accountId: number; everyHours: number; setBy?: string; setAt?: string; lastCatchUpAt?: string | null
  nextAt?: string; lastResult?: string | null; stopped?: string | null
}
export const fetchCatchUp = (accountId: number) =>
  cpFetch<CatchUpSchedule>(`/api/v2/catch-up?account_id=${accountId}`)
export const setCatchUp = (accountId: number, everyHours: number, reason: string) =>
  cpFetch<ActionResult>('/api/v2/catch-up', {
    method: 'PUT', body: JSON.stringify({ reason, every_hours: everyHours, account_id: accountId }) })

/** The checklist before and after a domain switch (cutover.py). */
export type CutoverStatus = 'ok' | 'waiting' | 'action' | 'error' | 'unknown'
export interface CutoverRow { label: string; status: CutoverStatus; detail: string }
export interface CutoverItem {
  key: string; title: string; status: CutoverStatus; detail: string; at?: string | null; rows?: CutoverRow[]
  /** What a person does, in order. */
  steps?: string[]
  /** For a person to send; Bitport never does. */
  message?: { to: string[]; text: string }
  /** The button that gives the addresses (switch_addresses.py), and what it says before it does. */
  action?: { label: string; ask: string }
}
export interface Cutover {
  accountId: number
  switch: { recordedAt: string; appliedAt: string | null; sides: Record<string, { from: string; to: string }> } | null
  checkedAt?: string | null
  items?: CutoverItem[]
}
export const fetchCutover = (accountId: number) => cpFetch<Cutover>(`/api/v2/cutover?account_id=${accountId}`)
export const checkCutover = (accountId: number) =>
  cpFetch<Cutover>(`/api/v2/cutover/check?account_id=${accountId}`, { method: 'POST' })
/** Every migrated person and group gets their address on the domain that switched. Again does what is left. */
export const giveAddresses = (accountId: number, reason: string) =>
  cpFetch<ActionResult>('/api/v2/cutover/addresses', {
    method: 'POST', body: JSON.stringify({ reason, account_id: accountId }) })

/** The client's read-only status link (client_link.py): the link itself comes back once, when it is made. */
export interface ClientLinks { accountId: number; links: { id: number; created_by: string; created_at: string }[] }
export const fetchClientLinks = (accountId: number) =>
  cpFetch<ClientLinks>(`/api/v2/client-link?account_id=${accountId}`)
export const makeClientLink = (accountId: number, reason: string) =>
  cpFetch<ActionResult & { url?: string }>('/api/v2/client-link', {
    method: 'POST', body: JSON.stringify({ reason, account_id: accountId }) })
export const revokeClientLinks = (accountId: number, reason: string) =>
  cpFetch<ActionResult>('/api/v2/client-link/revoke', {
    method: 'POST', body: JSON.stringify({ reason, account_id: accountId }) })

/** How long migrating the scanned source would take, at the rates this box measured (estimate.py). */
export interface MigrationEstimate {
  accountId: number
  scan: { users: number; files: number; folders: number; bytes: number; messages: number; largestBytes?: number } | null
  hours?: { drive: number | null; mail: number | null; total: number | null }
  basis?: { migrations: number; itemsPerHour: number | null; imports: number; emailsPerHour: number | null }
}
export const fetchEstimate = (accountId: number) =>
  cpFetch<MigrationEstimate>(`/api/v2/estimate?account_id=${accountId}`)

export const fetchScheduledRuns = (accountId?: number) =>
  cpFetch<{ runs: ScheduledRun[] }>(`/api/v2/migrate/schedule${accountId ? `?account_id=${accountId}` : ''}`)
export const cancelScheduledRun = (id: number, accountId?: number) =>
  cpFetch<{ cancelled: number }>(`/api/v2/migrate/schedule/${id}${accountId ? `?account_id=${accountId}` : ''}`, { method: 'DELETE' })

export const startMigration = (
  reason: string, services: string[], users: string[], dryRun = false,
  accountId?: number, mailMode?: MailMode, sample?: number, dmsAfter?: boolean,
  transferMode?: TransferMode, tuning?: MigrationTuning, redoLinks = false,
  confirmMove?: string, mailLinkScan?: MailLinkScan, runAt?: string) =>
  cpFetch<ActionResult & Partial<ScheduledStart>>(runAt ? '/api/v2/migrate/schedule' : '/api/v2/migrate/start', {
    method: 'POST',
    // accountId is the migration on screen. Without it the server falls back
    // to the caller's own account -- the same trap the delta button hit.
    // Omitted means link scan + DMS for full runs; bounded samples use engine.
    // sample: a quick run that copies only the first N items of each service per
    // user and leaves the users unfinished (see sample_budget.py).
    body: JSON.stringify({ reason, services, users, dry_run: dryRun,
                           account_id: accountId ?? null,
                           ...(runAt ? { run_at: runAt } : {}),
                           ...(mailMode ? { mail_mode: mailMode } : {}),
                           ...(mailLinkScan ? { mail_link_scan: mailLinkScan } : {}),
                           ...(sample ? { sample } : {}),
                           // off only when asked; the server starts the DMS on its own otherwise
                           ...(dmsAfter === false ? { dms_after: false } : {}),
                           ...(transferMode ? { transfer_mode: transferMode } : {}),
                           ...(confirmMove ? { confirm_move: confirmMove } : {}),
                           ...(redoLinks ? { redo_links: true } : {}),
                           ...(tuning?.userWorkers !== undefined ? { user_workers: tuning.userWorkers } : {}),
                           ...(tuning?.driveFileWorkers !== undefined ? { drive_file_workers: tuning.driveFileWorkers } : {}),
                           ...(tuning?.mappingCacheUserCap !== undefined
                             ? { mapping_cache_user_cap: tuning.mappingCacheUserCap } : {}),
                           ...(tuning?.fullFidelity === false ? { full_fidelity: false } : {}),
                           ...(tuning?.processes !== undefined ? { processes: tuning.processes } : {}) }),
  })
    .then((r) => (runAt
      ? { ok: true, actionId: r.id ?? 0, detail: `scheduled for ${new Date(r.runAt ?? runAt).toLocaleString()}` }
      : r))

export interface OwedGrants {
  migrations: { accountId: number; accountName: string; targetDomain: string; shares: number;
                colleagues: number; examples: string[]
                /** Files Bitport can't move (no API copies them, or bigger than a day's 750 GB) -- for a person. */
                uncopyable?: number; uncopyableExamples?: string[] }[]
}

/** Shares waiting for colleagues who have no target account yet, per migration. */
export const fetchOwedGrants = () => cpFetch<OwedGrants>('/api/v2/owed-grants')

// force is SIGKILL, for a run that took the interrupt and is still going.
export const stopJob = (pid: number, reason: string, force = false) =>
  cpFetch<ActionResult>(`/api/v2/jobs/${pid}/stop`, {
    method: 'POST', body: JSON.stringify({ reason, ...(force ? { force } : {}) }),
  })

export const retryItem = (sourceUser: string, itemId: string, reason: string) =>
  cpFetch<ActionResult>('/api/v2/retry', {
    method: 'POST',
    body: JSON.stringify({ reason, source_user: sourceUser, item_id: itemId }),
  })

export interface ProvisionUser {
  email: string
  state: 'created' | 'existing' | 'failed'
  detail: string
}

export interface ProvisionStatus {
  running: boolean; pid: number | null; created: number; failed: number
  /** Accounts that were already there. Counted separately from `created`
   *  because "nothing to do" and "nothing happened" look identical as a
   *  bare 0. */
  existing?: number
  /** The accounts themselves, so the panel can show which addresses are
   *  being created rather than only a fraction. Passwords are stripped
   *  server-side -- provision.py prints each new one once, and this
   *  response goes to a browser. */
  users?: ProvisionUser[]
  total: number; tail: string[]
}

// -- Identity map ------------------------------------------------------------
// Which source user becomes which target user. Provisioning and migration
// both read it, and on a fresh target neither can populate it: auto-mapping
// pairs only accounts that already exist on both sides, and provisioning
// only creates accounts already mapped. includeMissing breaks that cycle.
export interface IdentityMapStatus {
  running: boolean
  mapped: number
  tail: string[]
  /** When the list was last made; null when it never was. */
  at?: string | null
}

export const buildIdentityMap = (reason: string, includeMissing = true, accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/identities/auto-map', {
    method: 'POST',
    body: JSON.stringify({ reason, include_missing: includeMissing, account_id: accountId }),
  })

export interface IdentityPair { source_email: string; target_email: string; entity_type: string; status: string; mail_email?: string | null }
/** One migration's identity map, for the User map page. */
export const fetchIdentityMap = (accountId?: number) =>
  cpFetch<{ rows: IdentityPair[] }>(`/api/v2/identities/map${accountId ? `?account_id=${accountId}` : ''}`)
/** Hand-drawn pairs: target = where everything goes ("" leaves the person out); mail = where their mail
 *  goes if not there ("" = with everything else). */
export const saveIdentityMap = (reason: string, pairs: { source: string; target?: string; mail?: string }[], accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/identities/map', {
    method: 'POST', body: JSON.stringify({ reason, pairs, account_id: accountId }),
  })

export const fetchIdentityMapStatus = (accountId?: number) =>
  cpFetch<IdentityMapStatus>(`/api/v2/identities/status${accountId ? `?account_id=${accountId}` : ''}`)

export const startProvision = (reason: string, tenant: 'source' | 'target' = 'target', dryRun = false) =>
  cpFetch<ActionResult>('/api/v2/provision/start', {
    method: 'POST',
    body: JSON.stringify({ reason, tenant, dry_run: dryRun }),
  })

export const fetchProvisionStatus = (tenant: 'source' | 'target' = 'target') =>
  cpFetch<ProvisionStatus>(`/api/v2/provision/status?tenant=${tenant}`)

export interface BenchmarkResult {
  file: string; label: string; startedAt: string; passed: boolean
  elapsedS: number; secPerFile: number; totalFiles: number
  driveFileWorkers: number | null; fidelityPct: number | null
  extraGrants: number | null; failures: string[]
  migrateReturnCode: number | null
  /** The verdict was recomputed under the current gates and disagrees with
   *  the one stored at the time. Shown, not hidden: a row that silently
   *  flipped from PASS to FAIL is indistinguishable from a bug in the table. */
  verdictRestated?: boolean
  storedPassed?: boolean
}

export interface StartBenchmarkBody {
  reason: string; label: string; confirm_domain: string; services: string
  drive_file_workers: number; drive_write_qps: number; skip_wipe: boolean
}

export const startBenchmark = (body: StartBenchmarkBody) =>
  cpFetch<ActionResult>('/api/v2/benchmark/start', {
    method: 'POST', body: JSON.stringify(body),
  })

export const fetchBenchmarkResults = () =>
  cpFetch<BenchmarkResult[]>('/api/v2/benchmark/results')

/** Live state of an in-flight benchmark. `phase` is derived server-side from
 *  which child process is alive, so it stays right regardless of where the
 *  run's own output was redirected. */
export interface BenchmarkRunning {
  running: boolean
  pid?: number
  label?: string
  elapsedS?: number
  phase?: 'starting' | 'wipe' | 'ledger' | 'migrate' | 'audit' | 'judging'
  phaseLabel?: string
  phases?: string[]
  progress?: { files: number; folders: number; failed: number; aclFailed: number }
}

export const fetchBenchmarkRunning = () =>
  cpFetch<BenchmarkRunning>('/api/v2/benchmark/running')

/** The controlled A/B (ab_transfer.py): one pinned corpus, one arm per transfer mode x mail mode. */
export interface AbArm {
  arm: string; seconds: number | null; failed: number | null; clean: boolean
  /** Failed items + every counted difference. null when the arm is not ranked on it (judged false). */
  errors?: number | null; judged?: boolean; why?: string | null
  /** 'alone' = timed with the box to itself; 'side by side' = shared with other arms, so not a speed. */
  timing?: 'alone' | 'side by side' | null; contendedSeconds?: number | null
  /** Whose data this arm moved, and how much: arms on different users are compared per item. */
  corpus?: { user: string; files: number; bytes: number; messages: number | null; items: number } | null
  errorsPer1k?: number | null; secondsPer100?: number | null
  verdicts: Record<string, string>
  dms?: string | null
  differences?: Record<string, {
    counts?: Record<string, number> | null; failedChecks?: string[]
    /** The same findings grouped by known kind, with each kind's cause and whether Bitport fixes it on its own. */
    kinds?: { kind: string; count: number; title: string; cause?: string | null; fix?: string | null; auto: boolean }[]
  }>
}
export interface AbView {
  running: boolean
  progress: {
    startedAt?: string; finishedAt?: string; updatedAt?: string
    current?: { mode: string; mailMode: string | null; stage: string } | null
    /** Every arm in flight: several at once while the arms run side by side. */
    arms?: { arm: string; stage: string; user?: string }[]; phase?: string | null; skipped?: string[]
    users?: string[]; corpus?: { files: number; bytes: number }
    total?: number; done?: number; alive: boolean; armsFinished: number
    /** Why the run stopped, when it did not finish: a refusal's own words, never a bare 0 of N. */
    error?: string | null
    meanArmSeconds: number | null
    /** Seconds left. null until one arm has finished: one measurement is not a mean. */
    etaSeconds: number | null; etaNote: string | null
  } | null
  results: { runs: unknown[] } | null
  /** Clean arms first, fastest first; a fast arm that did not finish clean is listed, never hidden. */
  ranking: AbArm[]
  /** Fewest errors, then fastest, among arms whose own check ran: what new runs use by default. */
  best?: { arm: string; mode: string; mailMode: string; errors: number; seconds: number | null
    errorsPer1k?: number | null; secondsPer100?: number | null } | null
}
export const fetchAbBenchmark = () => cpFetch<AbView>('/api/v2/benchmark/ab')

// -- AI diagnostics ---------------------------------------------------------
export interface AiStatus {
  configured: boolean; keyMask: string; model: string; logFile: string | null
}
export interface AiAnalysis {
  markdown: string; error: string; context: string; model: string; actor: string
}

export const fetchAiStatus = () => cpFetch<AiStatus>('/api/v2/ai/status')

export const saveAiKey = (reason: string, key: string) =>
  cpFetch<ActionResult>('/api/v2/ai/key', {
    method: 'POST', body: JSON.stringify({ reason, key }),
  })

/** The exact payload analyze() would send, without sending it. The log tail
 *  contains real addresses and file names, so this exists to let an operator
 *  read what leaves the building first. */
export const fetchAiContext = (prompt = '') =>
  cpFetch<{ context: string; chars: number }>('/api/v2/ai/context', {
    method: 'POST', body: JSON.stringify({ prompt }),
  })

export const runAiAnalysis = (prompt = '') =>
  cpFetch<AiAnalysis>('/api/v2/ai/analyze', {
    method: 'POST', body: JSON.stringify({ prompt }),
  })

// -- coverage audit ----------------------------------------------------------
export interface CoverageRow {
  service: string; item: string; status: string; verdict: string
  count: number | null; note: string
}
export interface CoverageResult {
  rows: CoverageRow[]
  counts: { covered: number; absent: number; unprobed: number }
  errors: Record<string, string>
  externalSharedWithMe: number
  migrateExternalShares: boolean
}
export interface CoverageStatus {
  running: boolean; file?: string; result: CoverageResult | null
}

export const startCoverage = (reason: string) =>
  cpFetch<ActionResult>('/api/v2/coverage/start', {
    method: 'POST', body: JSON.stringify({ reason }),
  })

export const fetchCoverageStatus = () =>
  cpFetch<CoverageStatus>('/api/v2/coverage/status')

// -- Cloud provisioning -------------------------------------------------------
export interface GcpStep { name: string; status: string; detail: string }
export interface GcpSide {
  side: string; project: string; saEmail?: string; keyPath?: string
  clientId: string; ok: boolean; steps: GcpStep[]
}
export interface GcpResult {
  ok: boolean; error?: string; account?: string; org?: string
  sides: GcpSide[]
}
export interface GcpStatus { running: boolean; result: GcpResult | null }

export const startGcpProvision = (
  reason: string, sourceDomain: string, targetDomain: string,
  orgId = '', dryRun = true, force = false,
) =>
  cpFetch<ActionResult>('/api/v2/gcp/provision', {
    method: 'POST',
    body: JSON.stringify({
      reason, source_domain: sourceDomain, target_domain: targetDomain,
      org_id: orgId, dry_run: dryRun, force,
    }),
  })

export const fetchGcpStatus = () => cpFetch<GcpStatus>('/api/v2/gcp/status')

export const enableApis = (reason: string) =>
  cpFetch<ActionResult>('/api/v2/apis/enable', {
    method: 'POST', body: JSON.stringify({ reason }),
  })

// -- Full setup: one tenant, one call ------------------------------------------
export interface FullSetupPhase { name: string; status: string; detail: string }
export interface SetupBillingNotice {
  kind: 'billing_grace'; daysRemaining: number | null; suspensionDate: string | null
  message: string; observedAt: string; continued: boolean
}
export interface FullSetupResult {
  side: string; ok: boolean; phases: FullSetupPhase[]
  dryRun?: boolean
  clientId?: string; missingScopes?: string[]
  actionRequired?: { kind: string; title: string; detail: string; url: string }
  notices?: SetupBillingNotice[]
  /** Set when the run never got to report phases -- e.g. a restart killed it
   *  (interrupted). Without it the result rendered as a bare "failed". */
  error?: string; interrupted?: boolean
  /** The domain the run was started for; absent on a result from before it was recorded. */
  domain?: string | null
}
export interface FullSetupStatus {
  running: boolean; result: FullSetupResult | null
  notices?: SetupBillingNotice[]
  /** Live progress while running -- null before the first checkpoint, and
   * whenever nothing is currently running (see api_server.py's
   * full_setup_status: a finished/crashed run's last checkpoint would
   * otherwise read as this run's own progress). */
  progressPct?: number | null; progressLabel?: string | null
  /** The running process's pid, found by the same ps scan that sets
   * `running` -- null whenever nothing is running. Nothing else records
   * this anywhere queryable later, so it's what makes Stop possible via
   * the generic /api/v2/jobs/{pid}/stop (SIGINT-by-pid). */
  pid?: number | null
  /** Epoch seconds the result on disk was written. A failure from an
   *  earlier day looked exactly like one from a minute ago without it. */
  resultAt?: number | null
  /** A 2-Step prompt currently on the sign-in this run is blocked on --
   *  "Check your phone / tap 47 / Pixel 7". The browser doing the signing
   *  in is headless on the server, so this is the only place that prompt
   *  can be seen; without it the phase just sits there until it times out
   *  and reports "likely 2FA" as a guess. Null when nothing is asking. */
  challenge?: string | null
  /** Google kept challenging the server's browser, so this sign-in is finished on the
   *  operator's own device: open `url` there (and, for `signin`, paste back the code
   *  Google shows). Null when the server is doing it itself. */
  handoff?: { kind: 'signin' | 'dwd' | 'review'; url?: string; clientId?: string; scopes?: string
    requestId?: string; noticeHash?: string; adminEmail?: string; expiresAt?: number
    category?: string; title?: string; text?: string; buttonLabel?: string } | null
  /** The running setup's own transcript, newest last -- empty when nothing runs. */
  lines?: string[]
}

/**
 * Project -> APIs -> service account -> key -> delegation -> verified, in
 * one call. Only works wherever the control plane process itself has
 * gcloud and a real browser -- it cannot run on a headless VPS, and fails
 * cleanly there rather than hanging (see full_setup.py's own docstring).
 *
 * `adminPassword` fills dwd_helper's sign-in form. The server then keeps the login, root-only, for the teardown unless
 * `keepLogin` is false (admin_secrets.py; never for a government domain). It is not kept in this client, in localStorage
 * or in the audit log (the API schema excludes it from serialization, so no write endpoint can log it).
 */
/** The code Google showed after a sign-in finished on this device, for the setup waiting on it. */
export const sendFullSetupCode = (side: 'source' | 'target', code: string) =>
  cpFetch<ActionResult>('/api/v2/full-setup/code', {
    method: 'POST',
    body: JSON.stringify({ side, code, reason: 'signed in on own device' }),
  })
export const sendFullSetupNotice = (side: 'source' | 'target', requestId: string,
  noticeHash: string, decision: 'approve' | 'decline') =>
  cpFetch<ActionResult>('/api/v2/full-setup/notice', {
    method: 'POST', body: JSON.stringify({ side, request_id: requestId,
      notice_hash: noticeHash, decision, reason: `Reviewed Google setup notice: ${decision}` }),
  })
/** Kill a side's running setup (and the browser it drives) so it can be started again. */
export const stopFullSetup = (side: 'source' | 'target') =>
  cpFetch<ActionResult>('/api/v2/full-setup/stop', {
    method: 'POST',
    body: JSON.stringify({ side, reason: 'stopped from the setup card' }),
  })
/** Put back the key most recently set aside for this side (never over a key on file). */
export const restoreKey = (side: 'source' | 'target', accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/keys/restore', {
    method: 'POST',
    body: JSON.stringify({ side, account_id: accountId, reason: 'put back the set-aside key' }),
  })
/** Run a side's setup again with the admin login a previous setup kept on the server. */
export const redoFullSetup = (side: 'source' | 'target', accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/full-setup/redo', {
    method: 'POST',
    body: JSON.stringify({ side, reason: 'redo setup from Identities', account_id: accountId }),
  })

export const startFullSetup = (
  reason: string, side: 'source' | 'target', domain: string,
  adminEmail: string, adminPassword: string, opts: {
    orgId?: string; dryRun?: boolean; seed?: boolean; seedScale?: string
    createUsers?: boolean; provisionUsers?: boolean
    /** Build a NEW Cloud project even though a key is on file. Mints a new
     *  service account and client ID, so the delegation in place stops
     *  applying until this run re-grants it. Requires confirmDomain. */
    reprovision?: boolean; confirmDomain?: string
    /** Operator-chosen scope line. Required scopes are unioned back in by
     *  the server regardless -- omitting one does not narrow the migration,
     *  it breaks it. */
    scopes?: string[]
    /** Keep this admin login on the server (root-only file) so the automatic
     *  teardown can sign in unattended. Server default: true. */
    keepLogin?: boolean
  } = {},
) =>
  cpFetch<ActionResult>('/api/v2/full-setup/start', {
    method: 'POST',
    body: JSON.stringify({
      reason, side, domain, admin_email: adminEmail,
      admin_password: adminPassword,
      org_id: opts.orgId ?? '', dry_run: opts.dryRun ?? true,
      seed: opts.seed ?? false, seed_scale: opts.seedScale ?? 'small',
      create_users: opts.createUsers ?? false,
      provision_users: opts.provisionUsers ?? false,
      reprovision: opts.reprovision ?? false,
      confirm_domain: opts.confirmDomain ?? '',
      scopes: opts.scopes ?? [],
      keep_login: opts.keepLogin ?? true,
    }),
  })

// -- Migrations --------------------------------------------------------------
// One row per account: an account owns exactly one source and one target, so
// a tenant pair IS an account here.
export interface MigrationProgress {
  users: number; done: number; running: number; failed: number; pending: number
  /** Waiting on something outside the tool -- a Workspace licence -- not
   *  broken. Apart from `failed` so that count keeps meaning "investigate". */
  blocked?: number
  items: number; itemsFailed: number
  /** Items the tool deliberately did not migrate. A skip is a decision — a
   *  draft it will not insert, a doc past the export ceiling — and folding
   *  these into the failure count is how a clean run teaches people to
   *  ignore red. */
  itemsSkipped?: number
  /** Mail left for Google's Data Migration Service (split mode). NOT a skip:
   *  it is owed, and the target does not have it until the DMS delivers it. */
  itemsDeferred?: number
  /** Split mail: written by the engine because it carries a Drive link / delivered by the DMS since. */
  mailWithLinks?: number
  mailDelivered?: number
  /** Asleep at Google's daily limit: when it carries on by itself. */
  wakeAt?: string | null
}

export interface MigrationRow {
  accountId: number
  accountName: string
  sourceDomain: string
  targetDomain: string
  running: boolean
  jobs: string[]
  progress: MigrationProgress
  /** The login that owns it; null when it is a login's own. */
  ownerId?: number | null
  /** When it was approved as finished; null while it is open. */
  approvedAt?: string | null
  firstRunAt?: string | null
  lastRunAt?: string | null
  /** Until when Bitport keeps its access to both Workspaces; null while the migration is open. */
  accessEndsAt?: string | null
  accessRemovedAt?: string | null
}

export interface MigrationFailure {
  reason: string
  itemType: string
  count: number
  /** Up to five affected mailboxes -- "which users" is the next question
   *  every time, and a per-item list would bury it. */
  users: string[]
  /** How many mailboxes in total. "3 users" and "all 201" are different
   *  problems with the same message, and five sample names cannot tell
   *  them apart. */
  userCount: number
}

export interface MigrationDetail {
  accountId: number
  sourceDomain: string
  targetDomain: string
  running: boolean
  /** A job that writes the ledger is running; a verify or tally alone leaves this false. */
  writing?: boolean
  progress: MigrationProgress
  /** Which pass a live ORDERED run is on. Status is per user, so after the Drive
   *  pass every user reads "done" while mail has not started; this says which
   *  pass the counts belong to. Null when nothing ordered is running. */
  run?: { pass: number; of: number; services: string[] } | null
  items: Array<{ type: string; count: number }>
  /** Jobs occupying this tenant right now. A bare `running` boolean could
   *  not name which job, so a delta looked identical to a migration. */
  activeJobs?: { jobName: string; startedAt: string | null
                 pid: number | null }[]
  /** What THIS run has touched, as opposed to the cumulative totals a
   *  finished migration already left on screen. */
  sinceRun?: { moved: number; failed: number; skipped: number
               since: string } | null
  /** Who is in flight right now. The headline counters go still for hours
   *  on a real run -- a user flips to DONE only when every service
   *  finishes -- so this is what shows the run is moving. */
  runningUsers?: { sourceUser: string; items: number; lastType: string
                   lastAt: string; startedAt: string }[]
  failures: MigrationFailure[]
  /** Items the tool deliberately did not migrate, by reason. Distinct from
   *  failures: a skip is a decision, not an error. */
  skipped?: { status: string; count: number }[]
  /** Files Bitport could not move: no Google API copies them (Sites, My Maps, Google Earth
   *  projects, Jamboards, a native past the export ceiling whose files.copy also failed),
   *  nobody may download them (SKIPPED_NO_DOWNLOAD), or one is bigger than an
   *  account's 750 GB a day and could not go today (OVER_DAILY_CAP). Named, for a person. */
  uncopyable?: { user: string; sourceId: string; name: string; status: string; reason: string }[]
  uncopyableCount?: number
  /** What move runs did: files that left the source, files out of it and not yet in place
   *  (the next run finishes them), files moved back. Absent when no file ever moved. */
  moves?: { moved: number; waiting: number; movedBack: number } | null
  /** From each user's latest source scan: what only a person can move, by type. */
  handWork?: { scanned: number
               totals: { site: number; map: number; earth?: number; jam: number; form: number; oversized: number }
               users: { user: string; site: number; map: number; earth?: number; jam: number; form: number; oversized: number }[] } | null
  /** Each copied Form and the copy of its responses Sheet, to relink by hand. */
  relink?: { user: string; formName: string; formTargetId: string; sheetName: string; sheetTargetId: string }[]
  failedUsers: Array<{
    sourceUser: string; targetUser: string; status?: string; detail: string
    /** When the status was last set. Absent on ledgers written before the
     *  column existed, which is why the UI treats "" as unknown rather than
     *  as old. */
    statusAt?: string
  }>
  /** When the server produced these numbers. The payload is cached for a
   *  few seconds, so this ages with the data rather than with the request —
   *  without it a fast run looks like it freezes and jumps. */
  asOf?: string
  /** The failure survey, computed in the same read as the counters above so
   *  the page cannot display two totals that disagree. */
  repair?: RepairSurvey
  /** Earliest status change among users the current run has touched. A
   *  failure older than this happened in a previous run and is queued to be
   *  retried, which is a completely different thing to show someone. */
  runStartedAt?: string
  /** Every user with its state, ordered failures-first. The report answers
   *  "which mailboxes are finished" without needing a separate page. */
  users: Array<{ sourceUser: string; targetUser: string; status: string; services: string }>
  error: string
}

/** The incremental catch-up pass -- re-asks the source what CHANGED in a
 *  recent window, rather than copying what is not yet in the ledger. Run
 *  repeatedly between a bulk copy and a cutover, and once more after. */
/** The checks after a migration as one resumable workflow (final_checks.py); phases show on the Run phases card. */
export const startFinalChecks = (reason: string, accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/final-checks', {
    method: 'POST',
    body: JSON.stringify({ reason, account_id: accountId ?? null }),
  })

export const startDelta = (
  // days left out: back to the last run that read everything, which the server works out.
  reason: string, days?: number, accountId?: number, services = ['all'],
  // StartDelta has always carried `users`; this sent [] unconditionally, so
  // the only delta reachable from the app was the whole batch -- 200 users
  // here. "Re-check the one user I just changed" was a supported request
  // with no way to make it.
  users: string[] = [],
  // Then Google's import for the mail the Delta left to it; its count check copies a small gap (lesson 83).
  catchUp = false,
  // Start then instead of now: an ISO time.
  runAt?: string) =>
  cpFetch<ActionResult>('/api/v2/migrate/delta', {
    method: 'POST',
    // accountId is the migration on screen. Without it the server fell back
    // to the caller's own account, so a superadmin's press ran a delta
    // against an empty account of their own and reported success.
    body: JSON.stringify({ reason, days, services, users, catch_up: catchUp, run_at: runAt,
                           account_id: accountId ?? null }),
  })

export const fetchMigrationDetail = (accountId: number) =>
  cpFetch<MigrationDetail>(`/api/v2/migrations/${accountId}`)

/** A new, empty migration owned by this login (refused at its provisioned limit). */
export const openMigration = (name: string) =>
  cpFetch<ActionResult & { accountId: number | null }>('/api/v2/migrations', {
    method: 'POST',
    body: JSON.stringify({ name, reason: `new migration: ${name}` }),
  })
export const setPairLimit = (accountId: number, limit: number) =>
  cpFetch<ActionResult>(`/api/v2/admin/accounts/${accountId}/pair-limit`, {
    method: 'POST',
    body: JSON.stringify({ limit, reason: 'provisioned migrations' }),
  })
export const fetchMigrations = () =>
  cpFetch<{ migrations: MigrationRow[]; maxConcurrent: number; activeTotal: number }>(
    '/api/v2/migrations')

// -- Multi-node claims -------------------------------------------------------
// A migration spread across machines needs one atomic answer to "is this
// user mine?" -- see user_claims.py. These read that; nothing here hands out
// work, because nodes claim it themselves.
export interface UserClaim {
  account_id: number | null
  source_user: string
  node_id: string
  status: 'CLAIMED' | 'DONE' | 'FAILED'
  services: string
  claimed_at: string
  renewed_at: string
  lease_expires: string
  forced_from: string
  detail: string
  /** Lease still valid. */
  live: boolean
  /** Claimed, but the lease lapsed -- the node died. NOT free for another
   *  node to take: resume reads the dead node's own local ledger. */
  stale: boolean
}

export interface ClaimSummary {
  nodes: Array<{ node: string; claimed: number; done: number; failed: number; stale: number }>
  total: number; done: number; failed: number; stale: number
}

export const fetchClaims = () =>
  cpFetch<{ claims: UserClaim[]; summary: ClaimSummary }>('/api/v2/claims')

export interface NodeJoinDetails {
  enabled: boolean
  /** Masked unless explicitly revealed. */
  token: string
  revealed: boolean
  coordinatorUrl: string
  leaseSeconds: number
}

export interface JoinCode {
  code: string
  expiresAt: string
  lifetimeSeconds: number
  accountId: number
}

/** A short, single-use code that stands in for copying the node token by
 *  hand. Returned once and never recoverable -- only its hash is stored. */
export const createJoinCode = (accountId?: number) =>
  cpFetch<JoinCode>('/api/v2/nodes/join-code', {
    method: 'POST',
    body: JSON.stringify(accountId === undefined ? {} : { account_id: accountId }),
  })

export interface JoinCodeStatus {
  known: boolean; redeemed: boolean; expired: boolean
  redeemedAt: string; redeemedFrom: string
}

/** Has a machine redeemed this code yet -- polled by the page that minted
 *  it, which otherwise leaves you to guess whether the command worked. */
export const fetchJoinCodeStatus = (code: string) =>
  cpFetch<JoinCodeStatus>(
    `/api/v2/nodes/join-code/status?code=${encodeURIComponent(code)}`)

/** Join THIS machine to another coordinator. Runs where the UI runs, so a
 *  machine with a browser never needs a terminal to become a node. */
export const connectToCoordinator = (body: {
  command?: string; coordinator?: string; code?: string
}) =>
  cpFetch<{ ok: boolean; coordinator: string; accountId: number | null
            nodeId: string; envPath: string }>('/api/v2/nodes/connect', {
    method: 'POST', body: JSON.stringify(body),
  })

/** Forget an offline machine (refused with 409 while it is online). It re-registers if it heartbeats again. */
/** A migration's consent checklist, sent by the operator and decided by a supervisor (api_routes_consent.py). */
export interface ConsentRequest {
  id: number; account_id: number; requested_by: string; requested_at: string
  items: { title: string; detail: string }[]; note: string
  status: 'pending' | 'approved' | 'disapproved'
  decided_by: string | null; decided_at: string | null; decision_note: string | null
  /** The supervisors' list only: the client's name, and whether the reader sent it (another supervisor decides that one). */
  client?: string; mine?: boolean
}
export const fetchConsent = (accountId: number) =>
  cpFetch<{ request: ConsentRequest | null }>(`/api/v2/consent?account_id=${accountId}`)
export const sendConsent = (accountId: number, items: { title: string; detail: string; ticked: boolean }[], note: string) =>
  cpFetch<{ request: ConsentRequest }>('/api/v2/consent', { method: 'POST', body: JSON.stringify({ account_id: accountId, items, note }) })
export const fetchConsentRequests = (status: 'pending' | '' = 'pending') =>
  cpFetch<{ requests: ConsentRequest[] }>(`/api/v2/consent/requests?status=${status}`)
export const decideConsent = (id: number, approve: boolean, note: string) =>
  cpFetch<{ id: number; status: string }>(`/api/v2/consent/${id}/decide`, { method: 'POST', body: JSON.stringify({ approve, note }) })

export const forgetNode = (nodeId: string) =>
  cpFetch<{ nodeId: string; forgotten: boolean }>(`/api/v2/nodes/${encodeURIComponent(nodeId)}`, { method: 'DELETE' })

/** Include or exclude one machine from the work. Read by that node on its
 *  next poll -- nothing is pushed to it. */
export const setNodeTakesWork = (nodeId: string, takesWork: boolean) =>
  cpFetch<{ nodeId: string; takesWork: boolean }>('/api/v2/nodes/takes-work', {
    method: 'POST',
    body: JSON.stringify({ node_id: nodeId, takes_work: takesWork }),
  })

export interface MfaCode {
  accounts: string[]; email: string; code: string
  secondsRemaining: number; period?: number; error?: string
}

/** The current authenticator code for an account whose seed we hold.
 *  Superadmin-only: it is the second factor for an account that can
 *  administer a Google tenant. */
export const fetchMfaCode = (email: string) =>
  cpFetch<MfaCode>(`/api/v2/mfa/code?email=${encodeURIComponent(email)}`)

export interface MfaQr {
  email: string
  secret: string
  uri: string
  setupKey: string
  /** The QR as on/off modules, drawn by <QrCode>. Empty if the encoder is
   *  unavailable -- the setup key still enrols a phone by hand. */
  matrix: boolean[][]
  error?: string
}

/** The QR and setup key to sync a phone with an account's EXISTING seed.
 *  Fetched only on demand: the otpauth URI carries the secret. Never
 *  creates a seed -- an account with none returns { error }. */
export const fetchMfaQr = (email: string) =>
  cpFetch<MfaQr>(`/api/v2/mfa/qr?email=${encodeURIComponent(email)}`)

export const storeMfaSecret = (email: string, secret: string) =>
  cpFetch<{ ok: boolean; email: string; code: string; secondsRemaining: number }>(
    '/api/v2/mfa/secret',
    { method: 'POST', body: JSON.stringify({ email, secret }) })

export interface DeadmanStatus {
  armed: boolean
  state: string
  days: number
  signals: Record<string, number | null>
  newestSignal: string
  secondsSinceSeen: number | null
  secondsRemaining: number | null
  targets: string[]
  emailConfigured: boolean
  /** When set, the 2-Step check-in is the ONLY signal that resets the
   *  clock -- a deploy or an ssh login no longer counts. */
  requireCheckin: boolean
  /** An authenticator has been admitted. No further admissions are
   *  accepted: the seed is never handed out a second time, so no other
   *  phone can hold the machine open. A boolean, never the seed itself. */
  enrolled: boolean
}

export const fetchDeadman = () =>
  cpFetch<DeadmanStatus>('/api/v2/deadman/status')

/** "I am here" -- resets the countdown. Explicit rather than automatic on
 *  page load, so a forgotten open tab cannot hold the switch open. */
export const deadmanTouch = () =>
  cpFetch<{ ok: boolean; newestSignal: string }>('/api/v2/deadman/touch',
                                                 { method: 'POST' })

export interface DeadmanEnrolment {
  email: string
  secret: string
  uri: string
  setupKey: string
  /** The QR as on/off modules. A matrix rather than server-built SVG: the
   *  page draws it with ordinary elements instead of injecting markup, and
   *  the one payload that must never be wrong never passes through
   *  dangerouslySetInnerHTML. Empty if the encoder is unavailable -- the
   *  setup key is typed into the same app and works without it. */
  matrix: boolean[][]
}

/** The QR and setup key for the check-in account. Fetched only when asked
 *  for: it returns the SEED, and a page that loads it automatically leaves
 *  the second factor for the wipe switch on any screen left open. */
export const fetchDeadmanEnrolment = () =>
  cpFetch<DeadmanEnrolment>('/api/v2/deadman/enrol')

/** Prove a PERSON is alive, by typing a current 2-Step code.
 *
 *  Different from a touch in the way that matters: a touch is a button, and
 *  anything holding a superadmin session can press it -- including
 *  automation that outlives its owner. This needs the second factor, which
 *  is what makes a 12-hour deadline evidence about a person rather than
 *  about the machine still being in use. */
export const deadmanCheckin = (code: string, email = '') =>
  cpFetch<{ ok: boolean; error?: string; account?: string }>(
    '/api/v2/deadman/checkin',
    { method: 'POST', body: JSON.stringify({ code, email }) })

/** Destroy the credentials and tenant data now. Irreversible. */
export const deadmanWipeNow = (reason: string) =>
  cpFetch<{ ok: boolean; removed: string[] }>('/api/v2/deadman/wipe', {
    method: 'POST',
    body: JSON.stringify({ confirm: 'WIPE', reason }),
  })

export interface NodeDirective {
  accountId: number; run: boolean; services: string; updatedAt?: string
}

/** Desired state for a tenant's nodes. Written here, PULLED by each node --
 *  nothing in this app opens a connection to a machine. */
export const setNodeDirective = (accountId: number, run: boolean,
                                 services = '') =>
  cpFetch<NodeDirective>('/api/v2/nodes/directive', {
    method: 'POST',
    body: JSON.stringify({ account_id: accountId, run, services }),
  })

/** Same endpoint, the other kind of work: run a seed on a node instead of
 *  this server. `seed` is the exact body a local `/api/seed` call would
 *  send -- confirm_domain, scale, users, ... -- validated with the SAME
 *  webui.seed_argv() before anything is written, so a bad request fails
 *  here, not silently on a machine with no log access. */
export const startSeedOnNode = (seed: Record<string, unknown>, accountId?: number) =>
  cpFetch<NodeDirective>('/api/v2/nodes/directive', {
    method: 'POST',
    body: JSON.stringify({ account_id: accountId, run: true, kind: 'seed', seed }),
  })

export const stopNodeSeed = () =>
  cpFetch<NodeDirective>('/api/v2/nodes/directive', {
    method: 'POST',
    body: JSON.stringify({ run: false, kind: 'seed' }),
  })

export const fetchNodeJoin = (reveal = false) =>
  cpFetch<NodeJoinDetails>(`/api/v2/nodes/join?reveal=${reveal}`)

export interface ScopeOptions {
  side: 'source' | 'target'
  /** Cannot be deselected: a delegated token request fails WHOLE if any
   *  requested scope is ungranted, so dropping one of these does not make a
   *  narrower migration, it makes a tenant that cannot migrate. */
  required: string[]
  optional: string[]
  default: string[]
}

export const fetchScopeOptions = (side: 'source' | 'target') =>
  cpFetch<ScopeOptions>(`/api/v2/setup/scope-options?side=${side}`)

export const fetchFullSetupStatus = (side: 'source' | 'target', accountId?: number) =>
  cpFetch<FullSetupStatus>(`/api/v2/full-setup/status?side=${side}`
    + (accountId === undefined ? '' : `&account=${accountId}`))

// -- GCP / DWD teardown -- the reverse of full-setup ---------------------------
export interface TeardownResult {
  ok: boolean
  phases: FullSetupPhase[]
}

export interface TeardownStatus {
  running: boolean; result: TeardownResult | null
  progressPct?: number | null; progressLabel?: string | null
  /** Google's account notice (or a sign-in to finish here) the running teardown waits on. */
  handoff?: FullSetupStatus['handoff']
}

/** The running teardown's Google notice, answered once (superadmin). */
export const sendTeardownNotice = (requestId: string, noticeHash: string, decision: 'approve' | 'decline') =>
  cpFetch<ActionResult>('/api/v2/teardown/notice', {
    method: 'POST', body: JSON.stringify({ request_id: requestId, notice_hash: noticeHash, decision,
      reason: `Reviewed Google teardown notice: ${decision}` }),
  })
export const sendTeardownCode = (code: string) =>
  cpFetch<ActionResult>('/api/v2/teardown/code', {
    method: 'POST', body: JSON.stringify({ code, reason: 'teardown sign-in finished on own device' }),
  })

/** Superadmin-only server-side (require_superadmin) -- deletes a real GCP
 *  project (soft-deleted, 30-day recovery) and/or revokes a real,
 *  non-undoable Admin Console delegation entry. Either can be omitted. */
export const startTeardown = (
  reason: string, adminEmail: string, adminPassword: string,
  opts: { project?: string; clientId?: string } = {},
) =>
  cpFetch<ActionResult>('/api/v2/teardown/start', {
    method: 'POST',
    body: JSON.stringify({
      reason, admin_email: adminEmail, admin_password: adminPassword,
      project: opts.project ?? '', client_id: opts.clientId ?? '',
    }),
  })

export const fetchTeardownStatus = () =>
  cpFetch<TeardownStatus>('/api/v2/teardown/status')

/** What is on file to tear down. teardown/start needs a project id or a DWD
 *  client id and can discover neither -- both are fields of the
 *  service-account key, not columns in tenant_configs. */
export interface KnownTenant {
  accountId: number
  accountEmail: string
  accountName?: string
  side: string
  domain: string
  adminEmail: string
  keyPath: string
  projectId: string
  clientId: string
  keyPresent: boolean
}

export const fetchTeardownKnown = () =>
  cpFetch<{ tenants: KnownTenant[] }>('/api/v2/teardown/known')

// -- Client-side Cloud provisioning handoff ----------------------------------
// The Cloud project itself is created on the admin's own machine (their own
// gcloud identity, their own org permissions -- see provision_gcp.py, which
// runs standalone). This browser tab's already-authenticated session is what
// uploads the resulting service-account key; no separate token ever touches
// a terminal.
export interface TenantConfigStatus {
  side: 'source' | 'target'; domain: string; adminEmail: string
  hasKey: boolean; clientId: string; scopes: string[]
}

/** readiness.py: asked of Google as the domain's own admin, per scope and per service.
 *  ok null = could not be checked -- never a pass. */
export interface ReadinessCheck { name: string; ok: boolean | null; detail: string }
export interface Readiness {
  side: 'source' | 'target'; purpose: 'migrate' | 'seed'; domain: string; admin: string
  ready: boolean; checks: ReadinessCheck[]
}
export const fetchReadiness = (side: 'source' | 'target', purpose: 'migrate' | 'seed', accountId?: number) =>
  cpFetch<Readiness>(`/api/v2/setup/readiness?side=${side}&purpose=${purpose}`
    + (accountId === undefined ? '' : `&account_id=${accountId}`))

/** A government source copied server-side (exact copies): off unless the operator says so. */
export interface ExactCopy { government: boolean; domain: string; on: boolean }
export const fetchExactCopy = () => cpFetch<ExactCopy>('/api/v2/setup/exact-copy')
export const setExactCopy = (on: boolean, reason: string) =>
  cpFetch<ActionResult>('/api/v2/setup/exact-copy', {
    method: 'POST', body: JSON.stringify({ on, reason }),
  })

export const fetchTenantConfigStatus = (side: 'source' | 'target', accountId?: number) =>
  cpFetch<TenantConfigStatus>(`/api/v2/setup/tenant-config?side=${side}`
    + (accountId === undefined ? '' : `&account_id=${accountId}`))

// -- Tenant inventory --------------------------------------------------------
// Two live Google calls per account, so this is explicit-trigger only and
// must never go on a poll loop (same rule as every other live-API read).
export interface TenantInventoryUser {
  email: string
  emails: number | null
  threads: number | null
  driveBytes: number | null
  license: string
  error: string
  // Deep-scan only -- absent until a deep scan has run.
  driveKinds?: Record<string, number>
  shared?: number
  external?: number
  anyone?: number
  calendarEvents?: number | null
  calendars?: number | null
  chatSpaces?: number | null
  chatMessages?: number | null
}

export interface TenantInventory {
  side: 'source' | 'target'
  domain: string
  accounts: number
  users: TenantInventoryUser[]
  // `covered` is the number of accounts the totals are actually built from.
  // It can be lower than `accounts` -- a suspended or never-provisioned
  // mailbox answers 400/401 -- and the UI must show the denominator rather
  // than presenting a partial sum as the whole tenant.
  totals: {
    /** null when no account's Drive could be read -- unknown, not 0. */
    emails: number; threads: number; driveBytes: number | null; covered: number
    /** How many accounts the Drive total is out of. */
    driveCovered?: number
    // Deep-scan only; null when no Drive could be read.
    shared?: number | null; external?: number | null; anyone?: number | null
    /** null when the scan could not read it -- distinct from a
     *  measured zero, and rendered as a dash rather than 0. */
    calendarEvents?: number | null
    chatSpaces?: number | null; chatMessages?: number | null
    driveKinds?: Record<string, number>
  }
  truncated: boolean
  error: string
  deep: boolean
  /** How many accounts the deep scan actually walked. Always fewer than
   *  `accounts` -- one account's Drive took 180s to walk on a real tenant,
   *  so the sharing numbers are this sample's, never the tenant's. */
  deepSampled: number
  // Licences come from a scope most tenants have never granted, so "could
  // not read" and "this tenant has none" must stay distinguishable.
  licenseCounts: Record<string, number>
  licenseError: string
}

/** A deep scan runs for minutes to hours -- walking every file every account
 *  owns -- so it is a background job, not a request. Doing it synchronously
 *  502'd: the proxy gave up after 91s with nothing to show for the API calls
 *  already spent. */
export interface TenantScanState extends Partial<TenantInventory> {
  running: boolean
  present: boolean
  elapsed?: number
  error?: string
  /** Accounts walked so far, and how many this scan will walk. Reported per
   *  account because one account's Drive can take ~3 minutes. */
  done?: number
  scanTotal?: number
  /** The scan stopped without finishing -- almost always a server restart
   *  under it. Distinguished from "still running" so the panel can offer to
   *  start it again instead of polling something that will never answer. */
  interrupted?: boolean
  /** Seconds since this scan finished, or null while one has never run.
   *  Computed on read -- a finished scan recorded only how long it took,
   *  never when, so its answer had no age and was rendered as current. */
  ageSeconds?: number | null
}

export const startTenantScan = (side: 'source' | 'target', accounts = 0) =>
  cpFetch<{ started: boolean; detail: string }>(
    `/api/v2/setup/tenant-inventory/scan?side=${side}&accounts=${accounts}`,
    { method: 'POST' })

export const fetchTenantScan = (side: 'source' | 'target') =>
  cpFetch<TenantScanState>(
    `/api/v2/setup/tenant-inventory/scan?side=${side}`)

export const fetchTenantInventory = (
  side: 'source' | 'target', limit = 250, deep = false, accountId?: number,
) =>
  cpFetch<TenantInventory>(
    `/api/v2/setup/tenant-inventory?side=${side}&limit=${limit}&deep=${deep}`
    + (accountId === undefined ? '' : `&account_id=${accountId}`))

export const uploadCredentials = (
  reason: string, side: 'source' | 'target', domain: string,
  serviceAccountKey: Record<string, unknown>,
) =>
  cpFetch<ActionResult>('/api/v2/setup/credentials', {
    method: 'POST',
    body: JSON.stringify({
      reason, side, domain, service_account_key: serviceAccountKey,
    }),
  })

/** Superadmin: give this account's side the key another account already holds here. */
export const reuseKey = (reason: string, side: 'source' | 'target', fromAccountId: number, accountId?: number,
  fromSide?: 'source' | 'target') =>
  cpFetch<ActionResult>('/api/v2/setup/reuse-key', {
    method: 'POST',
    body: JSON.stringify({ reason, side, from_account_id: fromAccountId,
                           ...(fromSide ? { from_side: fromSide } : {}),
                           ...(accountId != null ? { account_id: accountId } : {}) }),
  })

/** tenant_capacity.py: a field that could not be read is null, its reason under errors. */
export interface TenantCapacity {
  side: 'source' | 'target'; users: number | null
  storage: { limit: number | null; usage: number } | null
  errors: Record<string, string>; checkedAt: string
}
export const fetchCapacity = (side: 'source' | 'target', accountId?: number) =>
  cpFetch<TenantCapacity>(`/api/v2/setup/capacity?side=${side}`
    + (accountId === undefined ? '' : `&account_id=${accountId}`))

// -- DWD scope status ---------------------------------------------------------
export interface DwdStatus {
  tenant: string; checked: boolean; clientId?: string
  live?: number; total?: number; missing?: string[]; error?: string
  /** APIs that report ENABLED but still need a manual console step before
   *  they work at all (Chat needs an app configured, or every call 404s). */
  caveats?: { api: string; note: string }[]
}

export const fetchDwdStatus = (tenant: 'source' | 'target', accountId?: number) =>
  cpFetch<DwdStatus>(`/api/v2/dwd/status?tenant=${tenant}`
    + (accountId !== undefined ? `&account_id=${accountId}` : ''))

// -- Verified domains ---------------------------------------------------------
// Which domain(s) this account has actually finished setting up and can use
// right now -- the same functional scope check as DwdStatus above, but
// scoped to whoever is asking (not always the legacy env.sh tenant) and
// covering both sides in one call.
export interface VerifiedDomain {
  side: 'source' | 'target'; domain: string; adminEmail: string
  status: 'verified' | 'pending' | 'not_verified' | 'not_set_up' | 'error'
  live: number; total: number; error?: string
}

export const fetchVerifiedDomains = (accountId?: number) =>
  cpFetch<{ domains: VerifiedDomain[] }>(
    '/api/v2/setup/verified-domains'
    + (accountId === undefined ? '' : `?account_id=${accountId}`))

// -- Every configured domain, across accounts --------------------------------
// verified_domains answers "the current source and target for one account".
// This lists what is CONFIGURED anywhere -- a setup overwrites the role it
// targets, and a tenant can be set up under a different account, so a domain
// that is really there could look missing. No live Google call: config plus
// whether the key file is on disk. Superadmin sees all; anyone else, own only.
export interface ConfiguredDomain {
  accountId: number
  accountEmail: string
  side: 'source' | 'target'
  domain: string
  adminEmail: string
  hasKey: boolean
  clientId: string
  /** A domain a later setup overwrote in its slot. Kept so nothing set up
   *  ever disappears; shown as history, not an active pair. */
  superseded: boolean
  /** Identifies THIS evicted row. (accountId, side) names the slot's current
   *  occupant, so it cannot address a superseded entry on its own. */
  supersededId?: number
  replacedBy?: string
  supersededAt?: string
}

export const fetchAllDomains = () =>
  cpFetch<{ domains: ConfiguredDomain[]; superadmin: boolean }>(
    '/api/v2/setup/all-domains')

/** Form a migration pair from two already-configured domains, reusing their
 *  existing keys -- delegation is tied to the key's client id, not the
 *  account, so no re-setup or re-granting. The pair lands on the caller's
 *  account; any key it overwrites there is backed up first. */
export type LinkEnd = {
  accountId: number
  side: 'source' | 'target'
  /** Re-link a domain evicted from that slot instead of its current holder. */
  supersededId?: number
}

export interface DomainGuardStatus {
  immutable?: boolean
  /** A source not declared a sandbox: destructive actions refused until it is. */
  sourceRefused?: boolean
  reason?: string
  domain: string
  protected: boolean
  revokedBy?: string | null
  revokedReason?: string | null
  revokedAt?: string | null
}

/** Is this domain protected from the seeder/reset tooling, and if not, who
 *  turned that off and why. Every domain a setup wizard has ever configured
 *  is protected the moment it is, so this is what decides whether "declare
 *  a sandbox" is offered at all. */
export const fetchDomainGuardStatus = (domain: string) =>
  cpFetch<DomainGuardStatus>(
    `/api/v2/domain-guard/status?domain=${encodeURIComponent(domain)}`)

/** Turns a protected domain into one the seeder and reset/wipe tooling may
 *  empty or overwrite. Superadmin-only, typed-domain gated like every other
 *  action that can do the same thing to a tenant. */
export const revokeDomainGuard = (domain: string, reason: string) =>
  cpFetch<ActionResult>('/api/v2/domain-guard/revoke', {
    method: 'POST',
    body: JSON.stringify({ domain, confirm_domain: domain, reason }),
  })

/** Puts a domain back under protection -- the safe direction, no typed
 *  confirm needed. */
export const restoreDomainGuard = (domain: string, reason: string) =>
  cpFetch<ActionResult>('/api/v2/domain-guard/restore', {
    method: 'POST',
    body: JSON.stringify({ domain, reason }),
  })

export const linkDomains = (reason: string, source: LinkEnd, target: LinkEnd) =>
  cpFetch<{ ok: boolean; detail: string }>('/api/v2/setup/link-domains', {
    method: 'POST',
    body: JSON.stringify({
      reason,
      source_account_id: source.accountId, source_side: source.side,
      target_account_id: target.accountId, target_side: target.side,
      source_superseded_id: source.supersededId ?? null,
      target_superseded_id: target.supersededId ?? null,
    }),
  })

export const revertPublicShares = (reason: string, tenant = 'target') =>
  cpFetch<ActionResult>('/api/v2/emergency/revert-public', {
    method: 'POST',
    body: JSON.stringify({ reason, tenant, confirm: 'REVERT' }),
  })

// -- websocket -------------------------------------------------------------
export type CPEventType =
  | 'SNAPSHOT' | 'JOB_PROGRESS' | 'NODE_HEARTBEAT'
  | 'CRITICAL_ALERT' | 'ACTION_COMPLETE' | 'TAILER_ERROR'

export interface CPEvent<T = unknown> { type: CPEventType; ts: string; data: T }

/** The union of fields any CPEvent.data has actually carried, across every
 *  event type the hub sends -- SNAPSHOT/JOB_PROGRESS/NODE_HEARTBEAT/
 *  CRITICAL_ALERT/ACTION_COMPLETE. All optional because which fields are
 *  present depends on `type`, and MissionControl (the one consumer) already
 *  branches on that before reading any of them. */
export interface CPEventData {
  users?: UserProgress[]
  nodes?: FleetNode[]
  publicShares?: number
  message?: string
  actor?: string
  action?: string
  outcome?: string
}

/**
 * Auto-reconnecting socket. Returns a close function.
 *
 * Reconnect backoff matters more than it looks: the control plane runs on the
 * same box as the migration, so a restart during a long run is normal, and a
 * tight reconnect loop from several open dashboards is a self-inflicted load
 * spike on a host that is already busy moving terabytes.
 */
export function connectCP(
  onEvent: (e: CPEvent<CPEventData>) => void,
  onStatus?: (connected: boolean) => void,
): () => void {
  let ws: WebSocket | null = null
  let closed = false
  let attempt = 0
  let keepalive: ReturnType<typeof setInterval> | null = null

  const open = () => {
    if (closed) return
    ws = new WebSocket(cpWs())
    ws.onopen = () => {
      attempt = 0
      onStatus?.(true)
      // The server is push-only; this exists so an idle proxy does not reap
      // the connection as dead.
      keepalive = setInterval(() => ws?.readyState === 1 && ws.send('ping'), 25_000)
    }
    ws.onmessage = (ev) => {
      try { onEvent(JSON.parse(ev.data) as CPEvent<CPEventData>) } catch { /* ignore junk */ }
    }
    ws.onclose = () => {
      if (keepalive) clearInterval(keepalive)
      onStatus?.(false)
      if (closed) return
      const delay = Math.min(1000 * 2 ** attempt++, 30_000)
      setTimeout(open, delay)
    }
    ws.onerror = () => ws?.close()
  }
  open()
  return () => { closed = true; if (keepalive) clearInterval(keepalive); ws?.close() }
}

/* ---------------------------------------------------------------------------
 * Metrics and test report.
 *
 * Both read from the server rather than from anything this app measures.
 * Metrics in particular are recorded by the MIGRATING process and persisted
 * to the ledger: webui_spa used to call METRICS.snapshot() inside the API
 * server -- a process that issues no Drive calls -- and rendered the empty
 * reservoir as though it were the run's performance.
 * ------------------------------------------------------------------------- */

export interface OperationMetric {
  label: string
  calls: number
  retries: number
  failures: number
  p50: number
  p95: number
}

export interface LimiterState {
  rate: number
  floor: number
  ceiling: number
  rejections: number
  backoffs: number
}

export interface HostMetrics {
  cores: number
  ramTotalGb: number
  ramUsableGb: number
  swapFraction: number
  underMemoryPressure: boolean
  userWorkers: number
  seedWorkers: number
  mbPerWorker: number
  reason: string
}

/** One point on a limiter's rate over time. "probe" and "backoff" are the
 *  limiter's own changes (a step up; a drop at a quota pushback); "sample" is
 *  its rate at a snapshot, the only kind in history recorded before events. */
export interface LimiterPoint { t: number; rate: number; kind: 'probe' | 'backoff' | 'sample' }

/** source_guard.py: counts of the source before, compared while the migration is open,
 *  plus what Google's own audit log says this tool's addresses changed. */
export interface SourceGuardChange { user?: string; what: string; name?: string; id?: string; from?: unknown; to?: unknown; by?: string; byTool?: boolean }
export interface SourceGuardLogRow { at: string; app: string; event: string; actor?: string; item?: string; id?: string }
export interface SourceGuardReport {
  checkedAt: string; since: string; verdict: 'CLEAN' | 'CHANGED' | 'INCOMPLETE' | 'NO_SNAPSHOT'
  changes: SourceGuardChange[]; changeCount: number; changedByTool?: number; unread: { user: string; errors: Record<string, string> }[]
  auditLog: { bitportAddresses?: string[]; byBitport?: SourceGuardLogRow[]; deletionsByOthers?: SourceGuardLogRow[]; error?: string }
}
export interface SourceGuard { snapshotTakenAt: string | null; snapshotUsers: number; latest: SourceGuardReport | null; firstChangedAt?: string | null }
export const fetchSourceGuard = (accountId?: number) =>
  cpFetch<SourceGuard>(`/api/v2/source-guard${accountId ? `?account_id=${accountId}` : ''}`)
export const runSourceGuard = (action: 'check' | 'baseline', reason: string, accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/source-guard', {
    method: 'POST', body: JSON.stringify({ action, reason, account_id: accountId ?? null }),
  })

/** HOW a migration is moving each service (api_server._movement): the pass it is on,
 *  each service's method as the running process has it, and done against the source. */
export interface Movement {
  stage: { pass: number; of: number; services: string } | null
  driveBaseline?: { done: number; total: number; takenAt: string; scope: string } | null
  drive: { method: string; how: string; filesCopied: number; filesOnSource: number; formsRebuilt: number }
  mail: { method: string; how: string; messagesCopied: number; messagesOnSource: number }
}

export interface MetricsSnapshot {
  accountId: number
  error: string
  metricsScope?: string
  mailCountCheck?: {
    checkedAt: string; scope: string; blocked: number
    users: { source: string; target: string; sourceMessages?: number; targetMessages?: number;
      difference?: number; verdict: string; error?: string }[]
  }
  /** Each user's latest split-mail link scan: what was searched, read and left unread. */
  mailLinkScans?: MailLinkScanReport[]
  movement?: Movement
  volume?: { itemType: string; status: string; count: number }[]
  mappings?: { type: string; count: number }[]
  transfer?: { bytesToday: number; dailyCapBytes: number }
  /** Work the ledger itself records, by day. Distinct from `latest`/`history`,
   *  which the migrating process writes and which therefore freeze the moment
   *  a run ends -- a finished migration reports that snapshot forever. These
   *  come from the audit rows, so an idle day reads as an idle day. */
  throughput?: {
    byDay: { day: string; items: number; bytes: number }[]
    bytesMovedTotal: number
    busiestDayItems: number
    grantsPerFile: number
    grants: number
    files: number
    /** Rate over the last recorded work, not the last hour of wall clock --
     *  a run paused overnight would otherwise report zero. */
    itemsPerMin: number
    expectedItems: number
    remainingItems: number
    /** The tenant's real, measured size from discovery's own per-user Drive walk --
     *  not estimated from item counts (files vary from empty to gigabytes each). 0
     *  with the same meaning as expectedItems==0: discovery has never run. */
    expectedBytes: number
    remainingBytes: number
    /** null whenever it cannot be computed honestly; etaReason says why.
     *  This is the number people plan a cutover around, so a fabricated one
     *  is worse than a blank. */
    etaSeconds: number | null
    etaReason: string
  }
  host?: HostMetrics
  volumeError?: string
  hostError?: string
  latest: {
    recordedAt: string
    elapsedSec: number
    calls: number
    workers: number
    requestsPerSec: number
    requestsPerSecPerWorker: number
    p50: number
    p95: number
    p99: number
    retries: number
    failures: number
  } | null
  operations: OperationMetric[]
  limiters: Record<string, LimiterState>
  history: {
    recordedAt: string; requestsPerSec: number; p95: number; failures: number
    /** Added alongside p95/failures -- optional so a snapshot from before this
     *  existed (or a test fixture that predates it) still type-checks. */
    p50?: number; p99?: number; calls?: number; retries?: number
    /** Attempts Google refused, whether or not a later try got through. */
    refused?: number
  }[]
  /** Each limiter's rate over the same window, oldest first -- the sawtooth. */
  limiterHistory?: Record<string, LimiterPoint[]>
  /** Grouped by cause (server-normalised: file ids and URLs stripped), commonest first --
   *  the same shape and the same query the Migrations detail page's failures table already
   *  uses, so the two never disagree about what a "cause" is. */
  failures?: MigrationFailure[]
}

export interface TestFileRow {
  file: string
  passed: number
  failed: number
  skipped: number
  duration: number
}

export interface TestReport {
  neverRun: boolean
  running?: boolean
  detail?: string
  ok: boolean
  total: number
  passed: number
  failed: number
  skipped: number
  durationSec: number
  wallSec?: number
  ranAt?: string
  commit?: string
  files: TestFileRow[]
  failures: { name: string; file: string; message: string; detail: string }[]
  slowest: { name: string; duration: number }[]
}

export const fetchMetrics = (accountId: number, history = 60) =>
  cpFetch<MetricsSnapshot>(`/api/v2/metrics/${accountId}?history=${history}`)

/** Metrics without an account in context -- what the sidebar entry uses. */
export const fetchMyMetrics = (history = 60, users?: string[], since?: string, accountId?: number) =>
  // accountId: a job's own account. Without it the server picks the one "in context" -- the
  // header's selected migration -- and account 7's run showed account 5's figures and domains.
  cpFetch<MetricsSnapshot>(`/api/v2/metrics${accountId != null ? `/${accountId}` : ''}?history=${history}${
    users?.length ? `&users=${encodeURIComponent(users.join(','))}` : ''}${
    since ? `&since=${encodeURIComponent(since)}` : ''}`)

/* Run reports: one saved, judged document per run (run_report.py). */
export type Verdict = 'PASS' | 'FAIL' | 'UNVERIFIED'
export interface ReportSummary {
  id: string
  /** Whose report. Present for every report; shown when an operator is
   *  looking at several accounts' at once. */
  accountId?: number | null
  kind: string
  generatedAt: string
  verdict: Verdict
  counts: { pass: number; warn: number; fail: number; unknown: number }
  tenants?: { source?: string | null; target?: string | null } | null
  returnCode: number | null
  startedAt: string | null
  finishedAt: string | null
  /** Per-user one-to-one verdicts, rolled up (same source as the One-to-one page) --
   *  null for a seed report, or a migration report from before this existed. */
  oneToOne?: { IDENTICAL?: number; DIFFERENCES?: number; INCOMPLETE?: number; NOT_VERIFIED?: number } | null
  /** Which files exist for this report: json, human.pdf, claude.pdf. */
  files: string[]
}

/** With no account, the caller's own -- or, for a superadmin, every account's. */
export const fetchReports = (accountId?: number) =>
  cpFetch<{ accountId: number; scope?: 'all' | 'account'; reports: ReportSummary[]; error: string }>(
    `/api/v2/reports${accountId ? `?account_id=${accountId}` : ''}`)

export const generateReport = (accountId?: number) =>
  cpFetch<ReportSummary>('/api/v2/reports/generate', {
    method: 'POST', body: JSON.stringify({ kind: 'migration', account_id: accountId }),
  })

/** Where a report file is downloaded from. A plain link, so the browser's own
 *  download handling (and the session cookie) does the work. */
export const reportUrl = (id: string, what: 'human' | 'claude' | 'json', accountId?: number | null) => {
  const acct = accountId ? `account_id=${accountId}` : ''
  return what === 'json'
    ? `${CP_BASE}/api/v2/reports/${id}${acct ? `?${acct}` : ''}`
    : `${CP_BASE}/api/v2/reports/${id}/pdf?audience=${what}${acct ? `&${acct}` : ''}`
}

/** Count both tenants and spot-check a sample, as a job. Read-only on the
 *  tenants; the result is what the NEXT report's fidelity checks read. */
export const startTally = (accountId?: number, opts: { sampleUsers?: number; countsOnly?: boolean } = {}) =>
  cpFetch<ActionResult>('/api/v2/reports/tally', {
    method: 'POST',
    body: JSON.stringify({ reason: 'Tenant tally for the run report', account_id: accountId ?? null,
                           sample_users: opts.sampleUsers ?? 5, counts_only: !!opts.countsOnly }),
  })

/* Finished runs across accounts (a superadmin's), and one run's transcript for the
 * account that ran it. */
export const fetchCompletedJobsAcrossAccounts = () =>
  cpFetch<{ jobs: import('@/api/client').CompletedJob[] }>('/api/v2/jobs/completed').then((r) => r.jobs)

export const fetchJobHistoryFor = (accountId: number, runId: string) =>
  cpFetch<{ result: import('@/api/client').JobResult | null }>(
    `/api/v2/jobs/history?account_id=${accountId}&run=${encodeURIComponent(runId)}`).then((r) => r.result)

/* The one-to-one verification a quick migration saves for itself (verify_sample.py). */
export type QuickVerdict = 'IDENTICAL' | 'DIFFERENCES' | 'INCOMPLETE'
export interface QuickServiceResult {
  checked: number; identical: number
  differences: unknown[]; missing: unknown[]; duplicates: unknown[]
  extras: unknown[]; notCopied: unknown[]; errors: string[]
}
export interface QuickReport {
  generatedAt: string
  verdict: QuickVerdict
  sourceDomain: string; targetDomain: string
  sampleLimit: number | null
  services: string[]
  reasons: string[]
  totals: {
    checked: number; identical: number; differences: number; missing: number
    duplicates: number; extras: number; notCopied: number; errors: number
    filesOpened: number; bytesCompared: number
  }
  users: Record<string, Record<string, QuickServiceResult>>
}
export const fetchQuickLatest = (accountId?: number) =>
  cpFetch<{ report: QuickReport | null }>(`/api/v2/quick/latest${accountId ? `?account_id=${accountId}` : ''}`)
    .then((r) => r.report)
export const quickReportUrl = (accountId?: number) =>
  `${CP_BASE}/api/v2/quick/latest.md${accountId ? `?account_id=${accountId}` : ''}`

/* One-to-one check: each user compared against both tenants as they finish (verify_sample.py). */
export type OneToOneVerdict = 'IDENTICAL' | 'DIFFERENCES' | 'INCOMPLETE' | 'NOT_VERIFIED' | 'EMPTY'
export interface RetainedCopyResolution {
  source: string
  target: string
  state: 'COPY_EXISTS' | 'COPY_MISSING' | 'COPY_NOT_VERIFIED'
  label: string
  name?: string
  targetUrl?: string
  checkedAt: string
  contentState: string
  contentScope: string
  sharingResolved: false
  authorizationResolved: false
  note?: string
}
export interface OneToOneService {
  itemChecksPending?: number
  diagnostics?: Array<{ code: string; summary: string; nextAction: string }>
  service: string
  itemVerdict?: OneToOneVerdict
  scopeVersion?: number
  coverageComplete?: boolean
  coverageNote?: string
  emptySource?: boolean
  sharing?: { filesCompared?: number; matched?: number; notReproduced?: number }
  sourceInventory?: Record<string, number>
  checks?: Array<{key:string; label:string; status:string; checked:number; matched:number; required?:boolean; note?:string|null}>
  verdict: OneToOneVerdict
  /** Whether every requested check for this service returned a usable result. */
  completion?: 'COMPLETE' | 'INCOMPLETE'
  verifiedAt: string
  checked: number
  identical: number
  /** How many items the ledger paired, when only a sample of them was compared. */
  sampledOf: number | null
  counts?: Partial<Record<'differences' | 'missing' | 'duplicates' | 'extras' | 'notCopied' | 'errors', number>>
  differences?: Array<{ item?: string; path?: string; diffs?: string[] }>
  missing?: Array<{ name?: string; why?: string }>
  duplicates?: Array<{ name?: string; messageId?: string; path?: string }>
  notCopied?: Array<{ id?: string; error?: string; type?: string; target?: string; copyResolution?: RetainedCopyResolution }>
  copyResolutions?: RetainedCopyResolution[] | null
  errors?: string[]
  notes?: string[]
}
export interface OneToOneUser {
  fullCoverageConfirmed?: boolean
  /** Migrated services the one-to-one check cannot compare yet (Keep, Gmail settings): named, never a NOT_VERIFIED. */
  uncheckedServices?: string[]
  user: string
  target: string | null
  status: string | null
  verdict: OneToOneVerdict
  verifiedAt: string | null
  services: OneToOneService[]
  automaticRepair?: { state: string; started_at: string; finished_at: string | null; summary: string | null } | null
}
export interface OneToOneView {
  accountId: number | null
  onComplete: boolean
  perService: number
  users: OneToOneUser[]
  totals: Partial<Record<OneToOneVerdict, number>>
}
/** One kind of one-to-one finding (known_issues.py): why it happens, how it is fixed. */
export interface KnownIssueKind {
  id: string
  service: string
  title: string
  cause: string
  fix: string
  auto: boolean
  open: number
  /** Open findings by the check's own category: differences, missing, notCopied, errors. */
  openByCategory?: Record<string, number>
  fixed: number
  lastFixed: string | null
  /** Set when the operator accepted this whole kind for the account's source: why, in their words. */
  accepted?: string
}
export interface KnownIssueUser { user: string; open: number; fixed: number; lastFixed: string | null }
export const fetchKnownIssueUsers = (issueId: string, accountId?: number) =>
  cpFetch<{ issue: string; users: KnownIssueUser[] }>(
    `/api/v2/known-issues/${encodeURIComponent(issueId)}/users${accountId ? `?account_id=${accountId}` : ''}`)
export interface KnownIssues {
  accountId: number | null
  kinds: KnownIssueKind[]
  recent: { fixedAt: string; user: string; service: string; issue: string; item: string | null }[]
}
/** The parity gate (parity_gate.py): one verdict for the migration, computed from the ledger. */
export interface ParityGate {
  accountId: number | null
  verdict: 'PARITY' | 'NOT_PARITY' | 'UNVERIFIED'
  users: number
  usersAtParity?: number
  unverified?: { user: string; service: string; verdict: string }[]
  differenceKinds?: { kind: string; how: 'auto' | 'person'; count: number; users: string[] }[]
  accepted?: { user: string; service: string; kind: string; why: string }[]
  remainder?: { status: string; count: number; why: string }[]
}

export const fetchParityGate = (accountId?: number) =>
  cpFetch<ParityGate>(`/api/v2/parity-gate${accountId ? `?account_id=${accountId}` : ''}`)

/** One migrate run's phases in order (`GET /api/v2/runs/{id}/phases`): a restart resumes at `resumeFrom`. */
export type PhaseState = 'PENDING' | 'RUNNING' | 'DONE' | 'STOPPED' | 'FAILED'
export interface RunPhase {
  seq: number; name: string; kind: 'pass' | 'follow_on'; state: PhaseState; attempts: number
  startedAt: string | null; endedAt: string | null; note: string | null
}
export interface RunPhases {
  accountId: number
  record: { run: string; startedAt: string; pid: number | null; resumes: number; resumedFrom: string | null
            state: PhaseState; phases: RunPhase[]; resumeFrom: string | null } | null  /** Every account in the ledger is DONE: a failed or stopped record is then history, not what is left. */
  allUsersDone?: boolean
}

export const fetchRunPhases = (accountId: number) => cpFetch<RunPhases>(`/api/v2/runs/${accountId}/phases`)

export const fetchKnownIssues = (accountId?: number) =>
  cpFetch<KnownIssues>(`/api/v2/known-issues${accountId ? `?account_id=${accountId}` : ''}`)

export const fetchOneToOne = (accountId?: number) =>
  cpFetch<OneToOneView>(`/api/v2/one-to-one${accountId ? `?account_id=${accountId}` : ''}`)

/** limit: undefined = the account's usual sample, a number = that many, 0 = every item. */
export const runOneToOne = (reason: string, opts: { accountId?: number; users?: string[]; limit?: number; repair?: boolean } = {}) =>
  cpFetch<ActionResult>('/api/v2/one-to-one/run', {
    method: 'POST',
    body: JSON.stringify({ reason, account_id: opts.accountId ?? null, users: opts.users ?? [],
                           ...(opts.limit !== undefined ? { limit: opts.limit } : {}),
                           ...(opts.repair === false ? { repair: false } : {}) }),
  })

// Error-to-fix workflow: separate from tenant mutation controls.
export interface ErrorCase {
  id:number; account_id:number; category:string; service:string; reason:string; title:string; state:string
  occurrences:number; first_seen:string; last_seen:string; version:string; next_action:string
  affected_users:number; affected_items:number; candidate_commit:string|null
}
export interface ErrorCaseDetail extends ErrorCase {
  events:Record<string,unknown>[]; affected:Record<string,unknown>[]
  history:{state:string;detail:string;at:string}[]; attempts:Record<string,unknown>[]
}
export interface ErrorResolutionView {
  cases:ErrorCase[]; policy:{enabled:number;daily_limit:number}
  runners:{id:number;label:string;enabled:number;last_seen:string|null;detail:string}[]
  canManage:boolean;canManageGlobal:boolean;collection:string;resolutionRule:string
}
export const fetchErrorResolution=()=>cpFetch<ErrorResolutionView>(`/api/v2/error-resolution${chosenMigration()?`?account_id=${chosenMigration()}`:''}`)
export const fetchErrorCase=(id:number)=>cpFetch<ErrorCaseDetail>(`/api/v2/error-resolution/cases/${id}`)
export const errorCaseAction=(id:number,action:string,reason:string)=>cpFetch<ActionResult>(`/api/v2/error-resolution/cases/${id}/action`,{method:'POST',body:JSON.stringify({action,reason})})
export const configureErrorResolution=(enabled:boolean,daily_limit:number,reason:string)=>cpFetch<ActionResult>('/api/v2/error-resolution/policy',{method:'POST',body:JSON.stringify({enabled,daily_limit,reason})})
export const connectErrorRunner=(reason:string,all_accounts:boolean)=>cpFetch<{runnerId:number;apiUrl:string;token:string}>('/api/v2/error-resolution/runners',{method:'POST',body:JSON.stringify({reason,all_accounts,account_id:chosenMigration()||null})})
export const revokeErrorRunner=(id:number,reason:string)=>cpFetch<ActionResult>(`/api/v2/error-resolution/runners/${id}/revoke`,{method:'POST',body:JSON.stringify({reason})})

/** Whether this account's findings are repaired on their own when it is idle. */
export const fetchRepairPolicy = (accountId?: number) =>
  cpFetch<{ accountId: number | null; enabled: boolean }>(`/api/v2/repair-policy${accountId ? `?account_id=${accountId}` : ''}`)
export const setRepairPolicy = (enabled: boolean, reason: string, accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/repair-policy', {
    method: 'POST', body: JSON.stringify({ enabled, reason, account_id: accountId ?? null }),
  })

/** The tenant's own one-to-one check (tenant_verify.py): what belongs to the tenant, not a user. */
export interface TenantSection {
  status: 'IDENTICAL' | 'DIFFERENCES' | 'INCOMPLETE'; compared: number; matched: number
  differenceCount: number; differences: { item: string; diffs: string[] }[]
  notes: string[]; error: string | null
}
export interface TenantReport {
  source: string; target: string; checkedAt: string
  verdict: TenantSection['status']
  sections: Record<'users' | 'groups' | 'sharedDrives' | 'rooms' | 'perUser', TenantSection>
}
export const fetchTenantOneToOne = (accountId?: number) =>
  cpFetch<{ report: TenantReport | null }>(`/api/v2/one-to-one/tenant${accountId ? `?account_id=${accountId}` : ''}`)
export const runTenantOneToOne = (reason: string, accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/one-to-one/tenant/run', {
    method: 'POST', body: JSON.stringify({ reason, account_id: accountId ?? null }),
  })

/** An exhaustive per-user count on both tenants (tally.py), not a sample -- distinct from
 *  one-to-one above. COMPLETE/SHORT read off count_parity against the same bar
 *  benchmarks.py's own count_parity check uses; UNKNOWN is a tally that measured nothing. */
export type TallyVerdict = 'COMPLETE' | 'DIFFERS' | 'SHORT' | 'OWED_TO_DMS' | 'UNKNOWN' | 'NOT_TALLIED'
export interface TallyServiceCount {
  source: number
  target: number
  skipped: number
  expected: number
  parity: number | null
  surplus: number
}
export interface TallyWorst {
  user: string
  service: string
  source: number
  skipped: number
  expected: number
  target: number
  missing: number
}
export interface TallyUser {
  user: string
  target: string | null
  status: string | null
  verdict: TallyVerdict
  countParity: number | null
  recordedAt: string | null
  services: Record<string, TallyServiceCount>
  worst: TallyWorst[]
  /** Every mapped Drive item compared with its copy (tally.compare_drive). */
  driveItems?: TallyDriveItems | null
  /** Every other service, item by item against the ledger and the target. */
  items?: Record<string, { compared: number; matched: number; notMigrated: number
                           missingOnTarget: number; extraOnTarget: number
                           examples: { id: string; why: string }[] }> | null
}
export interface TallyDriveItems {
  compared: number
  matched: number
  differ: number
  missingOnTarget: number
  examples: { name: string; id: string; why: string }[]
}
export interface TallyView {
  accountId: number | null
  onComplete: boolean
  users: TallyUser[]
  totals: Partial<Record<TallyVerdict, number>>
}
export const fetchTally = (accountId?: number) =>
  cpFetch<TallyView>(`/api/v2/tally${accountId ? `?account_id=${accountId}` : ''}`)

/** The per-user tally, on demand -- distinct from startTally above, which runs the
 *  whole-tenant fidelity number behind the reports panel's "Run tally" button. */
/** One mailbox's DMS progress: its message count on the target against the source (null = unreadable). */
export interface DmsUserProgress {
  source: string
  target: string
  status: string
  sourceCount: number | null
  targetCount: number | null
  share: number | null
}
export interface DmsPerUserView { at: number | null; users: DmsUserProgress[]; note?: string }
export const fetchDmsPerUser = (accountId?: number) =>
  cpFetch<DmsPerUserView>(`/api/v2/dms/per-user${accountId ? `?account_id=${accountId}` : ''}`)

/** Run the DMS pipeline again (a delta on the existing map), then the verify with repair and the parity gate. */
export const startDms = (reason: string, accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/dms/start', {
    method: 'POST',
    body: JSON.stringify({ reason, account_id: accountId ?? null }),
  })

export const runTally = (reason: string, opts: { accountId?: number; users?: string[] } = {}) =>
  cpFetch<ActionResult>('/api/v2/tally/run', {
    method: 'POST',
    body: JSON.stringify({ reason, account_id: opts.accountId ?? null, users: opts.users ?? [] }),
  })

/** The mirror (mirror.py): a target kept as a continuously updated copy of its source. */
export type MirrorDeletionMode = 'mirror' | 'keep'
export interface MirrorSettings {
  enabled: boolean
  intervalMin: number
  deletionMode: MirrorDeletionMode
  capPct: number
  deletionsPaused: boolean
  enabledAt: string | null
  updatedBy: string | null
  updatedAt: string | null
  /** The users this mirror follows -- one migration's -- or null for every migrated user. */
  users?: string[] | null
}
/** One cycle. `counts` is changes by kind (new, edited, renamed, moved, sharing, deleted,
 *  ...) summed over services; `byService` keeps them apart. `unknown` lists the checks the
 *  cycle could not make -- never a pass. */
export interface MirrorCycle {
  id: number
  startedAt: string
  finishedAt: string | null
  status: 'running' | 'ok' | 'partial' | 'failed' | 'stopped' | 'interrupted' | string
  calls: number | null
  counts: Record<string, number>
  byService: Record<string, Record<string, number>>
  errors: string[]
  unknown: string[]
  users: { new?: string[]; suspended?: string[]; gone?: string[]; provision_failed?: string[]; not_followed?: string[] }
  deletionsProposed: number
  deletionsApplied: number
  deletionsHeld: number
  conflicts: number
}
export interface MirrorHeldDeletion {
  id: number
  sourceUser: string
  service: string
  itemType: string
  name: string | null
  targetId: string
  detail: string | null
  createdAt: string
}
export interface MirrorConflict {
  sourceUser: string
  service: string
  itemId: string
  targetId: string | null
  name: string | null
  detail: string | null
  at: string
}
export interface MirrorView {
  accountId: number | null
  sourceDomain?: string
  targetDomain?: string
  settings?: MirrorSettings
  minIntervalMin?: number
  lagIntervals?: number
  running?: boolean
  cycles?: MirrorCycle[]
  lastCycle?: MirrorCycle | null
  lastGoodAt?: string | null
  /** null: no good cycle yet, so the lag is unknown -- never read as fine. */
  lagSeconds?: number | null
  behind?: boolean | null
  waiting?: { retry: number; held: number }
  held?: MirrorHeldDeletion[]
  conflicts?: MirrorConflict[]
  conflictCount?: number
  cannotMirror?: string[]
  backgroundFollowup?: {
    background: boolean
    follow_domains: boolean
    recovery_admins: { source?: string[]; target?: string[] }
    state?: string
    detail?: string | null
    observation?: { sourceDomain: string; targetDomain: string; handover: boolean } | null
  }
}
export const fetchMirror = (accountId?: number) =>
  cpFetch<MirrorView>(`/api/v2/mirror${accountId ? `?account_id=${accountId}` : ''}`)

export const saveMirrorSettings = (
  reason: string,
  s: { enabled: boolean; intervalMin: number; deletionMode: MirrorDeletionMode; capPct: number;
       users?: string[] | null; background?: boolean; followDomains?: boolean;
       sourceRecoveryAdmins?: string[]; targetRecoveryAdmins?: string[] },
  accountId?: number,
) => cpFetch<ActionResult>('/api/v2/mirror/settings', {
  method: 'PUT',
  body: JSON.stringify({ reason, account_id: accountId ?? null, enabled: s.enabled,
    interval_min: s.intervalMin, deletion_mode: s.deletionMode, cap_pct: s.capPct,
    users: s.users ?? null, background: s.background, follow_domains: s.followDomains,
    source_recovery_admins: s.sourceRecoveryAdmins, target_recovery_admins: s.targetRecoveryAdmins }),
})

/** A migration a mirror can follow: a launch that started, with the users it chose. */
export interface MirrorMigration { id: number; startedAt: string; reason: string; users: string[] }
export const fetchMirrorMigrations = (accountId?: number) =>
  cpFetch<{ accountId: number; migrations: MirrorMigration[] }>(
    `/api/v2/mirror/migrations${accountId ? `?account_id=${accountId}` : ''}`)

export const runMirrorCycle = (reason: string, accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/mirror/run', {
    method: 'POST', body: JSON.stringify({ reason, account_id: accountId ?? null }),
  })

/** Held deletions: "apply" moves each to the target's bin, "keep" leaves the target alone. */
export const decideMirrorDeletions = (reason: string, decision: 'apply' | 'keep', accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/mirror/deletions', {
    method: 'POST', body: JSON.stringify({ reason, account_id: accountId ?? null, decision }),
  })

/** One past run of any kind -- migrate, delta, seed, reset, wipe, full-setup, verify,
 *  tally, dms, trim-filler, repair. `rc` is the real exit code where one was observed
 *  (a negative number is a signal death, judged `!= 0`, never `> 0`) and null where it
 *  was not -- an unobserved exit must never read as a clean one. */
export interface HistoryRun {
  jobName: string
  pid: number | null
  startedAt: string | null
  finishedAt: string | null
  rc: number | null
  detail: string
  running: boolean
  /** Whose run it is, when every client's are listed. */
  accountId?: number
  /** Folded: how many clean ones in a row this one stands for, and when the first of them began. */
  times?: number
  since?: string | null
}
export interface HistoryView {
  accountId: number | null; runs: HistoryRun[]; more?: boolean
  clients?: Record<string, { name: string; source: string; target: string }>
}
/** One client's runs, or every client's. `checks`: also the runs that only compare or count. `fold`: catch-ups that ended
 *  clean one after another are one row. */
export const fetchHistory = (accountId?: number, { checks = true, limit = 200, fold = false } = {}) =>
  cpFetch<HistoryView>(`/api/v2/history?${accountId ? `account_id=${accountId}` : 'everyone=true'}&checks=${checks}&limit=${limit}&fold=${fold}`)

/* Status: where a migration stands, in plain words (status_view.py). `internal` -- running jobs, the daily-limit schedule,
 * open incidents -- comes only to a superadmin: it says how the work is done, which a client is never told. */
export interface StatusStage {
  key: string; title: string; done: number; total: number; state: 'done' | 'active' | 'next'; detail: string
}
export interface StatusBatch {
  id: number; name: string; status: string; users: number; estGb: number; tries: number; note: string; startedAt: string | null
}
export interface StatusInternal {
  jobs: { name: string | null; pid: number | null; startedAt: string | null }[]
  capSchedule: {
    paused: boolean; wakeAt: string | null; completeAt: string | null; dailyGb: number; copiedGb24h: number
    batches: StatusBatch[]
  }
  incidents: { id: number; kind: string; title: string; severity: string; status: string }[]
}
export interface StatusView {
  generatedAt: string
  source: string
  target: string
  headline: { state: 'approved' | 'all_moved' | 'attention' | 'on_track' | 'empty'; text: string }
  accounts: { total: number; moved: number; running: number; secondPass: number; waiting: number }
  counts: { files: number; folders: number; emails: number }
  stages: StatusStage[]
  /** `who`: "Needs you" when only a person can clear it, "Bitport" when the next run tries again. */
  attention: { user: string; note: string; who?: string; tab?: string }[]      // user: whom or what it is about, a few words
  activity: { at: string | null; text: string }[]
  progress: { at: string; done: number }[]
  accountList: { user: string; status: string; note: string; check?: string; checkNote?: string }[]
  /** The newest parity gate, in plain words; null until the account has been gated. */
  check?: StatusCheck | null
  internal?: StatusInternal
  /** A job of this migration runs, or is about to. Older servers do not say. */
  running?: boolean
  /** Only while it pauses at Google's daily limit: when it carries on. */
  wakeAt?: string | null
  /** While it runs, from the source scan at this server's measured rates (estimate.py); null when there is no rate. */
  hoursLeft?: number | null
  /** The account's name: typed for the client, or made from its two domains (utils/accountLabel.ownName). */
  client?: string
}
export interface StatusCheck {
  verdict: 'PARITY' | 'NOT_PARITY' | 'UNVERIFIED'
  asOf: string
  users: number
  atParity: number
  accepted: number
  /** What people changed themselves in their new accounts since it was migrated: no fault, left as it is. */
  theirs?: number
  notChecked: string[]
  /** `todo`: what a person does about it, in plain words; only when `who` is "Needs you". */
  left: { kind: string; title: string; items: number; accounts: string[]; who: string; todo?: string }[]
}
export const fetchStatus = (accountId?: number) =>
  cpFetch<StatusView>(`/api/v2/status${accountId ? `?account_id=${accountId}` : ''}`)

/* Trim filler: the reverse of a fill (seed_sandbox.py --trim-filler). */
export interface TrimStatus {
  hasRun: boolean
  running: boolean
  mode: 'preview' | 'apply' | null
  /** Accounts finished of accounts in the run -- read from the job's own log. */
  done: number
  total: number
  /** Only the accounts that had filler to remove. */
  affected: string[]
  summary: string | null
  lines: string[]
}

/** A preview unless `apply`. Nothing is deleted without it. */
export const trimFiller = (confirmDomain: string, opts: { apply?: boolean; accountId?: number } = {}) =>
  cpFetch<ActionResult>('/api/v2/seed/trim-filler', {
    method: 'POST',
    body: JSON.stringify({
      reason: opts.apply ? 'Delete filler above each account\'s share' : 'Preview filler above each account\'s share',
      confirm_domain: confirmDomain, account_id: opts.accountId ?? null, apply: !!opts.apply,
    }),
  })

export const fetchTrimStatus = (accountId?: number) =>
  cpFetch<TrimStatus>(`/api/v2/seed/trim-filler/status${accountId ? `?account_id=${accountId}` : ''}`)

/* Incidents: what the run watcher found wrong (run_watch.py). */
export type IncidentStatus = 'open' | 'acknowledged' | 'resolved'
export interface Incident {
  id: number
  account_id: number | null
  job_name: string | null
  /** crashed | verdict_fail | failing | stalled | traceback */
  kind: string
  severity: 'info' | 'warn' | 'error'
  title: string
  summary: string
  run_id: string | null
  occurrences: number
  status: IncidentStatus
  note: string | null
  opened_at: string
  last_seen_at: string
  resolved_at: string | null
}

export const fetchIncidents = (status?: IncidentStatus) =>
  cpFetch<{ incidents: Incident[] }>(`/api/v2/incidents${status ? `?status=${status}` : ''}`)

export const setIncidentStatus = (id: number, status: IncidentStatus, note = '') =>
  cpFetch<{ ok: boolean }>(`/api/v2/incidents/${id}/status`, {
    method: 'POST', body: JSON.stringify({ status, note }),
  })

/** The hand-off as plain text, ready to paste into Claude Code. Not JSON, so
 *  it does not go through cpFetch. */
export const fetchIncidentBrief = async (id: number): Promise<string> => {
  const res = await fetch(`${CP_BASE}/api/v2/incidents/${id}/brief`, {
    credentials: 'include', headers: { 'X-Operator': OPERATOR },
  })
  if (!res.ok) throw new Error(res.status === 404 ? 'this incident has no brief' : `HTTP ${res.status}`)
  return res.text()
}

export const fetchTestReport = () => cpFetch<TestReport>('/api/v2/tests')

export const runTests = (reason: string) =>
  cpFetch<ActionResult>('/api/v2/tests/run', {
    method: 'POST',
    body: JSON.stringify({ reason }),
  })

/* Repair: what the failure count is made of, and fixing the fixable. */
export interface RepairFamily {
  key: string
  count: number
  label: string
  fix: string
  /** known_issues.RUN_KINDS: how many of this kind a later run or repair has fixed, and
   *  whether Bitport fixes it on its own. Absent on the legacy families. */
  fixed?: number
  auto?: boolean
  cause?: string
}

export interface RepairSurvey {
  accountId: number
  total: number
  /** Folder shares that failed. Sharing is folder-derived, so each of these
   *  gates every file inside that folder — categorically worse than a single
   *  file's own failed grant, and invisible in the raw total. */
  brokenFolders?: { folders: number; grants: number; files_behind: number }
  /** What the last press of Repair did. Absent on a ledger that predates it. */
  lastRun?: {
    id: number
    startedAt: string
    finishedAt: string | null
    summary: string
    error: string
    running: boolean
  } | null
  families: RepairFamily[]
  unclassified: number
  error: string
}

export const fetchRepairSurvey = (accountId: number) =>
  cpFetch<RepairSurvey>(`/api/v2/repair/${accountId}`)

export const runRepair = (accountId: number, reason: string) =>
  cpFetch<ActionResult>(`/api/v2/repair/${accountId}`, {
    method: 'POST',
    body: JSON.stringify({ reason }),
  })

export interface UserProfileCheck {
  checkedAt?: string
  source: string
  target: string
  status: string
  changedFields: string[]
  remainingFields: string[]
  separateReview: string[]
  error: string | null
  sourceName?: { givenName?: string; familyName?: string; displayName?: string }
  targetName?: { givenName?: string; familyName?: string; displayName?: string }
}
export const fetchUserProfiles = (accountId: number) =>
  cpFetch<{ profiles: UserProfileCheck[]; adminless?: boolean }>(`/api/v2/user-profiles?account_id=${accountId}`)
export const startUserProfileSync = (reason: string, accountId: number, dryRun = true) =>
  cpFetch<ActionResult>('/api/v2/user-profiles/start', {
    method: 'POST', body: JSON.stringify({ reason, account_id: accountId, dry_run: dryRun }),
  })

/** copy_safety.py: does a server-side copy change anything on the source? One report per run. */
export interface CopySafetyRow { type: string; name: string; copied: boolean; verdict: string; evidence: unknown }
export interface CopySafetyReport {
  user: string; started: string; finished: string; overall: string; file: string
  verdicts: Record<string, string>; rows: CopySafetyRow[]
  unattributed: { id: string; name: string; kind: string; modifiedTime: string }[]
  auditReadable: boolean; cleanup: { ok: boolean; error?: string }
}
// -- Move route probe --------------------------------------------------------
export interface MoveProbeResult {
  route: 'direct' | 'source-drive'; ok: boolean | null; step: string; detail: string
  status: number | null; testedAt: string
}
export interface MoveProbe {
  accountId: number | null; pair: string; results: MoveProbeResult[]
  /** A direct pass: the one route a move run moves by. */
  moveAvailable: boolean
  /** The shared-drive route worked but the direct one did not: the engine cannot use it yet. */
  otherRouteOnly: boolean
}
export const fetchMoveProbe = (accountId?: number) =>
  cpFetch<MoveProbe>(`/api/v2/move-probe${accountId ? `?account_id=${accountId}` : ''}`)
export const startMoveProbe = (reason: string, accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/move-probe/run', {
    method: 'POST', body: JSON.stringify({ reason, account_id: accountId ?? null }),
  })

export const fetchCopySafety = (accountId?: number) =>
  cpFetch<CopySafetyReport | null>(`/api/v2/copy-safety/latest${accountId ? `?account_id=${accountId}` : ''}`)
export const startCopySafety = (reason: string, user: string, perType: number, settleMin: number, accountId?: number) =>
  cpFetch<ActionResult>('/api/v2/copy-safety/start', {
    method: 'POST',
    body: JSON.stringify({ reason, user, per_type: perType, settle_min: settleMin, account_id: accountId ?? null }),
  })

// ---- Sharing: every grant the migration made, inside / outside / public (api_server /api/v2/sharing)
export type SharingKind = 'external' | 'public' | 'internal' | 'domain'
export interface SharingGrant {
  kind: SharingKind; grantee: string; owner: string; file: string; role: string | null
  sourceId: string; targetId: string | null; sourceUrl: string; targetUrl: string | null
}
export interface SharingView {
  accountId: number; domains: string[]
  totals: Record<SharingKind, { label: string; grants: number; files: number }>
  roles: Record<string, number>; notGranted: Record<string, number>
  externalPeople: { name: string; files: number }[]; externalDomains: { name: string; files: number }[]
  matched: number; offset: number; limit: number; grants: SharingGrant[]
}
const sharingQuery = (accountId: number, kind?: SharingKind | null, q = '') =>
  `account_id=${accountId}${kind ? `&kind=${kind}` : ''}${q ? `&q=${encodeURIComponent(q)}` : ''}`
export const fetchSharing = (accountId: number, kind?: SharingKind | null, q = '', offset = 0, limit = 100) =>
  cpFetch<SharingView>(`/api/v2/sharing?${sharingQuery(accountId, kind, q)}&offset=${offset}&limit=${limit}`)
export const sharingCsvUrl = (accountId: number, kind?: SharingKind | null, q = '') =>
  `${getCpBase()}/api/v2/sharing?${sharingQuery(accountId, kind, q)}&format=csv`

// ---- Mail links that cannot be repointed: what the source answers for each file (api_server /api/v2/mail-links)
export type DeadLinkStatus = 'NOT_FOUND' | 'NO_ACCESS' | 'OUTSIDE' | 'NOT_MIGRATED' | 'OTHER'
export interface DeadLink {
  user: string; fileId: string; status: DeadLinkStatus; detail: string; emails: number
  exampleMessage: string; checkedAt: string; sourceUrl: string
}
export interface DeadLinksView {
  accountId: number; totals: Record<DeadLinkStatus, { label: string; links: number; emails: number }> | Record<string, never>
  matched: number; offset: number; limit: number; links: DeadLink[]
}
const deadLinksQuery = (accountId: number, status?: DeadLinkStatus | null, q = '') =>
  `account_id=${accountId}${status ? `&status=${status}` : ''}${q ? `&q=${encodeURIComponent(q)}` : ''}`
export const fetchDeadLinks = (accountId: number, status?: DeadLinkStatus | null, q = '', limit = 100) =>
  cpFetch<DeadLinksView>(`/api/v2/mail-links?${deadLinksQuery(accountId, status, q)}&limit=${limit}`)
export const deadLinksCsvUrl = (accountId: number, status?: DeadLinkStatus | null, q = '') =>
  `${getCpBase()}/api/v2/mail-links?${deadLinksQuery(accountId, status, q)}&format=csv`
