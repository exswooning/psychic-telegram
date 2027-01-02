/**
 * client.ts
 * =========
 * The one place this app talks to the backend. Before this file existed,
 * nothing in `src/` called `fetch` at all -- every page read
 * `useMigrationStore`'s hardcoded seed data, and `useMigration.ts` mutated it
 * with `Math.random()` on a timer to look alive.
 *
 * Every endpoint here is served by webui.py / webui_spa.py, which read
 * migration.db (read-only) and process-local state (metrics.py,
 * resources.py) -- never a live call to Drive/Gmail/Calendar on a poll path.
 * See webui_spa.py's module docstring for why that boundary matters.
 */

import {
  User,
  MigrationStage,
  SystemMetrics,
  ActivityEvent,
  VerificationResult,
  FinalReport,
} from '@/types'
import { coalesce } from './inflight'

/** A read gives up after this long. Without it a request a tunnel or a loaded host never answers
 *  (Cloudflare holds one for ~100 s) leaves its page on a loading bar, and everything that awaits
 *  it with it. Reads only: a write can legitimately take longer, and aborting one is not safe. */
export const READ_TIMEOUT_MS = 20_000

async function getJSON<T>(path: string): Promise<T> {
  return coalesce(path, async () => {
    let res: Response
    try {
      res = await fetch(path, { signal: AbortSignal.timeout(READ_TIMEOUT_MS) })
    } catch (e) {
      if (e instanceof Error && e.name === 'TimeoutError') throw new Error(`${path}: no answer after ${READ_TIMEOUT_MS / 1000}s`)
      throw e
    }
    if (!res.ok) throw new Error(`${path}: HTTP ${res.status}`)
    return res.json() as Promise<T>
  })
}

/** "No database yet" is a client nothing has been migrated for: an empty page, not a server that can't be reached (lesson 191). */
const refuse = (error: string) => { if (error && !error.startsWith('no database yet')) throw new Error(error) }

export async function fetchUsers(): Promise<User[]> {
  const data = await getJSON<{ error: string; users: User[] }>('/api/spa/users')
  refuse(data.error)
  return data.users
}

export async function fetchStages(): Promise<MigrationStage[]> {
  const data = await getJSON<{ error: string; stages: MigrationStage[] }>(
    '/api/spa/stages'
  )
  refuse(data.error)
  return data.stages
}

export async function fetchActivity(): Promise<ActivityEvent[]> {
  const data = await getJSON<{ error: string; activity: ActivityEvent[] }>(
    '/api/spa/activity'
  )
  refuse(data.error)
  return data.activity
}

export async function fetchMetrics(): Promise<SystemMetrics> {
  // No error envelope: metrics_payload() never touches the ledger in a way
  // that can be "not there yet" -- resources.py and metrics.py always answer.
  return getJSON<SystemMetrics>('/api/spa/metrics')
}

export async function fetchVerification(): Promise<VerificationResult[]> {
  const data = await getJSON<{ error: string; verification: VerificationResult[] }>(
    '/api/spa/verification'
  )
  refuse(data.error)
  return data.verification
}

export async function fetchReport(): Promise<FinalReport | null> {
  const data = await getJSON<{ error: string; report: FinalReport | null }>(
    '/api/spa/report'
  )
  refuse(data.error)
  return data.report
}

// -- actions: the same whitelist-only surface webui.py's own inline JS uses.
// The server maps a name to a fixed argv list; nothing typed here is ever
// concatenated into a shell string. See webui.py's module docstring.
export interface ActionSpec {
  label: string
  blurb: string
  destructive: boolean
  confirm: string
}

export async function fetchActions(): Promise<Record<string, ActionSpec>> {
  return getJSON<Record<string, ActionSpec>>('/api/actions')
}

export async function runAction(
  name: string,
  confirm?: string,
  /** Which tenant to act on. /api/run has always resolved this through
   *  resolve_target_account -- an operator cleaning up somebody else's
   *  tenant is the normal case for these -- but no caller ever sent it, so
   *  every action ran against whichever account the session happened to
   *  resolve to, with nothing on screen naming it. */
  accountId?: number | string,
  /** Per-run settings the server honours for this action only -- today just
   *  `workers` for `discover`. */
  extra?: Record<string, unknown>,
): Promise<{ ok: boolean; error: string | null; queued?: boolean; msg?: string }> {
  const res = await fetch('/api/run', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: name, confirm,
                           account_id: accountId ?? null, ...(extra ?? {}) }),
  })
  return res.json()
}

export async function stopJob(
  accountId?: string, force = false, pid?: number
): Promise<{ ok: boolean; msg: string }> {
  // force is SIGKILL, for a child that took the interrupt and hung anyway
  // -- see Job.stop. Never the first thing to try: the cooperative SIGINT
  // commits state so a re-run resumes cleanly.
  // `pid`: the process the card describes. Without it the server used to
  // signal EVERY external process it could see -- one account's tally Stop
  // would have stopped another account's migration too.
  const res = await fetch('/api/stop', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ account_id: accountId, force, pid }),
  })
  return res.json()
}

export interface JobStatus {
  running: boolean
  name: string
  rc: number | null
  // Frozen at completion by Job.snapshot() -- computing it live would make a
  // finished job's duration keep climbing with the clock.
  elapsed: number
  lines: string[]
  total: number
  // Only ever set for seed/verify jobs (their own printed lines) or a migrate/
  // delta/discover job (the ledger's completion fraction) -- see webui.py's
  // _job_progress(). null everywhere else, including when nothing is
  // running at all.
  progressPct: number | null
  /** A detached run's users (from its command line) and when it started -- what
   *  its detail scopes its figures to. */
  users?: string[]
  startedAt?: string
  // Linear extrapolation from elapsed time and progressPct -- only set
  // while the job is actually running (see webui.py's Job.snapshot()); a
  // stopped job's "time left" is meaningless.
  etaSeconds: number | null
  // true when this is NOT the caller's own account's job -- a system-wide
  // ps-scan fallback for when nothing is running under this account, with
  // no concept of which account actually started it. A caller that already
  // shows a properly account-attributed entry for the same job elsewhere
  // (job_admission.py's active_jobs, via fetchActiveJobs()) must not also
  // render this one -- confirmed live, both rendered for the same real
  // seed job simultaneously before this flag existed.
  external: boolean
  /** Set with `external`: the process the machine-wide scan found, and every
   *  process it found. What lets a caller tell that the scan and an admission
   *  row are describing the SAME process rather than two of them. */
  pid?: number
  pids?: number[]
  /** What this snapshot is an answer ABOUT, echoed back when the caller
   *  asked for a specific job by name. */
  requested?: string
  /** True when no job of the requested name has ever run for this account.
   *  Distinct from "it ran and produced nothing". */
  unknown?: boolean
  /** The job actually holding this account's single Job slot right now, when
   *  it is not the one asked for. This is what turns "the button does
   *  nothing" into "the seed is running". */
  now_running?: string | null
}

export async function fetchJob(since = 0, accountId?: string,
                              name?: string): Promise<JobStatus> {
  // account is for an operator watching a job they started on somebody
  // else's tenant -- the wipe and reset cards can target one, and a job
  // you can start but not watch is worse than one you cannot start.
  //
  // `name` is which job the caller means. There is ONE Job per account and
  // it is reused, so a panel that asks for "whatever is running" gets
  // whichever job happens to hold it -- and _job_snapshot has carried a
  // guard against exactly that since it reported a 298,185-item deletion
  // as a job that had been destroyed. The guard only works if the caller
  // says what it asked for, which is what this is.
  const acct = accountId ? `&account=${encodeURIComponent(accountId)}` : ''
  const want = name ? `&name=${encodeURIComponent(name)}` : ''
  return getJSON<JobStatus>(`/api/job?since=${since}${acct}${want}`)
}

// The DMS mail import runs on its own Job, parallel to the migration, so it
// has a separate status feed -- /api/job stays pointed at the migration.
export async function fetchDmsStatus(since = 0, accountId?: number | string): Promise<JobStatus> {
  const account = accountId !== undefined && accountId !== null ? `&account=${encodeURIComponent(String(accountId))}` : ''
  return getJSON<JobStatus>(`/api/dms_status?since=${since}${account}`)
}

export interface DmsMetrics {
  status: string
  metrics: Record<string, number>
  read_at: number
  lastCounters?: { status: string; metrics: Record<string, number>; read_at: number }
}
export interface DmsEta {
  done: boolean
  /** The larger of the console's own count and the source scan's mail count. */
  total?: number
  remaining?: number
  perHour?: number
  etaSeconds?: number
  basedOnMinutes?: number
  asOf?: number
}

export interface DmsMetricsResponse {
  data: DmsMetrics | null
  ageSeconds: number | null
  /** From the import's own pace across its console readings; null when there is too little to go on. */
  eta?: DmsEta | null
}

// The DMS counters live only in Google's console; the server scrapes them
// into a cache (dms_migrate --status) and serves the last read here.
export async function fetchDmsMetrics(accountId?: number | string): Promise<DmsMetricsResponse> {
  const account = accountId !== undefined && accountId !== null ? `?account=${encodeURIComponent(String(accountId))}` : ''
  return getJSON<DmsMetricsResponse>(`/api/dms_metrics${account}`)
}

export interface JobResult {
  name: string
  rc: number | null
  started: number
  finished: number
  elapsed: number
  lines: string[]
  /** How this run was started: the request to send again to redo it. */
  retry?: { path: string; body: Record<string, unknown> } | null
}

// The last COMPLETED run of `name`, read back from disk -- covers what
// /api/job can't: a tab opened (or refreshed) after the server itself
// restarted, where nothing is running and nothing is left in memory.
// null when that job has never completed at all (or never run).
/** One past run. `runId` names a specific run; `name` only ever means "the
 *  newest run called this", which is all that existed before the server
 *  archived each run separately -- so history rows older than that still
 *  come back by name. */
export async function fetchJobHistory(
  name: string, runId?: string | null,
): Promise<JobResult | null> {
  const q = runId ? `run=${encodeURIComponent(runId)}`
    : `name=${encodeURIComponent(name)}`
  const { result } = await getJSON<{ result: JobResult | null }>(
    `/api/job_history?${q}`)
  return result
}

/** Start a finished run again by replaying the request it came from, so every
 *  check the original went through (confirmation, domain guard, admission,
 *  which account) runs again. Seeds only: they are additive, so doing one
 *  twice is safe, and nothing else has recorded a request. */
export async function retryJob(name: string, runId: string | null, accountId?: number,
                               readHistory: (a: number, run: string) => Promise<JobResult | null> = async () => null):
    Promise<{ ok: boolean; queued?: boolean; msg?: string; error?: string }> {
  // Another account's run is read from ITS archive, and replayed against IT: a
  // stored request that never named an account would otherwise resolve to
  // whoever is signed in, and re-run the seed on the wrong tenant.
  const past = accountId != null && runId
    ? await readHistory(accountId, runId).catch(() => null)
    : await fetchJobHistory(name, runId).catch(() => null)
  const spec = past?.retry
  if (!spec || spec.path !== '/api/seed') {
    return { ok: false, error: 'this run did not record how it was started' }
  }
  const res = await fetch(spec.path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    credentials: 'include',
    body: JSON.stringify(accountId != null ? { ...spec.body, account_id: accountId } : spec.body),
  })
  return res.json()
}

export interface LicencePreflight {
  pairs: number
  sourceLicensed: number
  targetLicensed: number
  /** Pairs whose TARGET address holds no licence -- the ones that will
   *  migrate nothing, with an error that never says "licence". */
  shortfall: number
  unlicensedTargets: string[]
  mergedTargets: { target: string; sources: number }[]
  sourceDomain: string
  targetDomain: string
  sourceError: string
  targetError: string
  error?: string
}

/** Redo the two console steps that have no API: the DWD grant and the Chat
 *  app. full_setup does both once when a tenant is first configured; this
 *  is the way back for one already set up. */
export async function repairConsoleSetup(
  side: 'source' | 'target', adminPassword: string,
  opts: {
    grant?: boolean; chat?: boolean
    /** Narrow the delegation to what this tenant is for.
     *
     *  Setup grants the union so a tenant works either way immediately.
     *  'migrate' then REMOVES the source's write scopes -- the read-only
     *  source is the guarantee the tool rests on, and a grant left wide
     *  makes it untrue with nothing on screen to say so. 'seed' keeps them,
     *  because writing fabricated data into the source is what seeding is. */
    purpose?: 'seed' | 'migrate'
    /** The tenant the password belongs to; the server refuses if it is not the
     *  account's configured tenant on that side. */
    domain?: string
  } = {},
): Promise<SeedResult> {
  const res = await fetch('/api/repair_console_setup', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      side, admin_password: adminPassword,
      grant: opts.grant ?? true, chat: opts.chat ?? true,
      purpose: opts.purpose ?? '', domain: opts.domain ?? '',
    }),
  })
  return res.json()
}

export const fetchLicencePreflight = () =>
  getJSON<LicencePreflight>('/api/licence_preflight')

export type MailTransport = 'engine' | 'dms' | 'split'

export interface RunToggles {
  dry_run: boolean
  services: Record<string, boolean>
  rewrite_drive_links?: boolean
  /** Who actually carries the mail. Modelled here because the server has
   *  always returned it -- GET /api/toggles returns the whole run state --
   *  and only the console had a control for it, so the choice was
   *  effectively invisible to anyone using this app. */
  mail_transport?: MailTransport
  /** Repair pass: redo mail migrated before rewriting was on. Destructive --
   *  the old target copy is trashed and a corrected one inserted, because
   *  Gmail cannot edit a delivered message. */
  redo_unrewritten_links?: boolean
  delta_days?: number
  users?: string
  /** The server's own explanation when it refuses or adjusts a toggle, e.g.
   *  link rewriting under DMS, which has no code path to run in. Rendering
   *  it is the difference between a switch that springs back for no reason
   *  and one that says why. */
  last_note?: string
}

export interface TogglesPayload {
  ok: boolean
  toggles: RunToggles
}

/** The launch toggles the phased actions read. GET, so the switches can be
 *  drawn from the server rather than from what the page assumes. */
export async function fetchToggles(): Promise<TogglesPayload> {
  return getJSON<TogglesPayload>('/api/toggles')
}

/** Send only what changed. The server treats a missing key as "unchanged",
 *  so a partial patch is the honest shape for a single control -- and it
 *  cannot reset a toggle the caller never touched. */
export async function patchToggles(patch: Partial<RunToggles>): Promise<TogglesPayload> {
  const res = await fetch('/api/toggles', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  })
  if (!res.ok) throw new Error(`/api/toggles: HTTP ${res.status}`)
  return res.json() as Promise<TogglesPayload>
}

export async function setToggles(
  services: Record<string, boolean>,
  dryRun?: boolean,
  rewriteDriveLinks?: boolean
): Promise<TogglesPayload> {
  const res = await fetch('/api/toggles', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    // Omitted means unchanged, not off -- the server reads a missing key
    // that way, and a partial body from one switch must not silently
    // reset another.
    body: JSON.stringify({
      services,
      dry_run: dryRun,
      rewrite_drive_links: rewriteDriveLinks,
    }),
  })
  return res.json()
}

// -- setup wizard: the same 9 steps and state machine webui.py's own inline
// wizard already drives (wizard.py's build_steps()), reached here through the
// identical endpoints rather than a second implementation of the logic.

export type StepState = 'done' | 'todo' | 'manual' | 'skip'

export interface WizardStep {
  n: number
  title: string
  state: StepState
  note: string
  help: string[]
  auto: string
  manual: boolean
  skipped: boolean
  actions: string[]
}

export interface StatusPayload {
  error?: string
  env: Record<string, string>
  steps: WizardStep[]
  done: number
  total: number
  migrated: number
  failed: number
  users_done: number
  users_total: number
}

export async function fetchStatus(): Promise<StatusPayload> {
  return getJSON<StatusPayload>('/api/status')
}

export interface CheckStepResult {
  ok: boolean
  state?: string
  title?: string
  detail?: string
  msg?: string
  error?: string
}

export async function checkStep(n: number): Promise<CheckStepResult> {
  const res = await fetch('/api/checkstep', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ step: n }),
  })
  return res.json()
}

export interface ConfigFields {
  source_domain: string
  target_domain: string
  source_admin: string
  target_admin: string
}

export interface RunModeSpec {
  label: string
  blurb: string
  runs: string[]
  setup: string[]
}

export interface DeployConfig {
  host: string
  user: string
  port: string
  key: string
  ui_port: string
}

export interface HostInfo {
  hostname: string
  ip: string
  location: string
  code_path: string
  commit: string
  pid: number
}

export interface LogsPayload {
  path: string
  lines: string[]
  /** Per-job transcripts on disk. A launched run's own stdout and stderr go
   *  here, so a traceback that kills a migration is in one of these files
   *  and in no other. */
  jobs?: { account: string; job: string; bytes: number; modified: number }[]
  /** With a search term: every matching line in the WHOLE file, not just the tail. */
  search?: {
    q: string
    total: number
    matches: { line: number; before: string[]; text: string; after: string[] }[]
  }
}

export async function fetchLogs(job?: string, account?: string, search?: string):
    Promise<LogsPayload> {
  const params = new URLSearchParams()
  if (job) { params.set('job', job); params.set('account', account || '') }
  if (search) params.set('q', search)
  const q = params.toString() ? `?${params}` : ''
  return getJSON<LogsPayload>(`/api/logs${q}`)
}

// -- the host, for a superadmin: what used to need SSH ------------------------
async function hostJSON<T>(path: string, init?: RequestInit): Promise<T> {
  // These answer refusals (403, 404, 409) as {ok:false,msg}, and the page shows
  // the msg -- getJSON would turn it into a bare HTTP status.
  const res = await fetch(path, init)
  return res.json() as Promise<T>
}

export interface HostUnit {
  unit: string; active: string; sub: string; since: string; restarts: number
  /** Warnings and errors from its journal in the last 24 hours. */
  recent: string[]
}
export interface HostServices {
  ok: boolean; msg?: string
  units: HostUnit[]; oom: string[]; deployed_commit: string
  /** What a restart would kill right now; a restart is refused while non-empty. */
  busy: string[]
  releaseCheck?: {
    backend: { commit: string | null; checked: number; total: number; mismatches: string[]; error: string } | null
    workspace: { commit: string | null; checked: number; total: number; mismatches: string[]; error: string } | null
    originalUiSha256: string | null
  }
}
export const fetchHostServices = () => hostJSON<HostServices>('/api/host/services')
export const restartHostUnit = (unit: string) =>
  hostJSON<{ ok: boolean; msg: string }>('/api/host/restart', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ unit }),
  })

export interface ProcStats {
  ok: boolean; msg?: string
  pid: number; processes: number; cmd: string
  elapsed_s: number; rss_mb: number; threads: number; cpu_pct: number
}
export const fetchProcStats = (pid: number) => hostJSON<ProcStats>(`/api/host/proc?pid=${pid}`)
export const fetchStackDump = (pid: number) =>
  hostJSON<{ ok: boolean; msg?: string; dump?: string }>(`/api/host/stack?pid=${pid}`)

export interface ConfigPayload {
  config: ConfigFields
  env_path: string
  uploads: Record<string, UploadStatus>
  auth_modes: string[]
  auth_mode: string
  run_mode: string
  run_modes: Record<string, RunModeSpec>
  deploy: DeployConfig
  host: HostInfo
}

export async function fetchConfig(): Promise<ConfigPayload> {
  return getJSON<ConfigPayload>('/api/config')
}

export async function saveConfig(
  fields: ConfigFields
): Promise<{ ok: boolean; error?: string; msg?: string }> {
  const res = await fetch('/api/config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(fields),
  })
  return res.json()
}

export async function setRunMode(
  mode: string
): Promise<{ ok: boolean; error?: string; msg?: string }> {
  const res = await fetch('/api/runmode', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ mode }),
  })
  return res.json()
}

export interface UploadStatus {
  present: boolean
  valid: boolean
  detail?: { client_email?: string; [k: string]: unknown }
  error?: string
  warning?: string
}

export interface OAuthTenant {
  connected?: boolean
  email?: string
  scopes?: string[]
  expires?: string
  detail?: string
}

export interface OAuthStatus {
  configured: boolean
  client_secrets_path: string
  auth_mode: string
  source: OAuthTenant | null
  target: OAuthTenant | null
}

/** Connecting a tenant by an administrator's OAuth consent, instead of by
 *  domain-wide delegation. The endpoints existed from the start and no page
 *  ever called them. */
export const fetchOAuthStatus = () => getJSON<OAuthStatus>('/api/oauth/status')

export async function oauthBegin(tenant: 'source' | 'target'):
    Promise<{ ok: boolean; url?: string; error?: string }> {
  const res = await fetch('/api/oauth/begin', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ tenant }),
  })
  return res.json()
}

export async function oauthDisconnect(tenant: 'source' | 'target'):
    Promise<{ ok: boolean; error?: string }> {
  const res = await fetch('/api/oauth/disconnect', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ tenant }),
  })
  return res.json()
}

export type UploadKind = 'source_key' | 'target_key' | 'oauth_client'

/** Reads the file as text client-side; the raw JSON is what /api/upload
 * validates (well-formed JSON, the right kind of credential) before writing
 * it to disk at mode 0600. Nothing here parses or trusts the content --
 * that happens once, server-side, in upload_credential(). */
export async function uploadCredential(
  kind: UploadKind,
  file: File
): Promise<{ ok: boolean; error?: string; msg?: string }> {
  const content = await file.text()
  const res = await fetch('/api/upload', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ kind, content }),
  })
  return res.json()
}

export interface DwdTenant {
  side: 'source' | 'target'
  domain: string
  admin: string
  client_id: string
  scopes: string
  scope_list: string[]
}

export interface SeedScopes {
  client_id: string
  shares_source_key: boolean
  scopes: string
  scope_list: string[]
  combined: string
  combined_list: string[]
}

export interface DwdPayload {
  tenants: DwdTenant[]
  target_provision?: { scopes: string; scope_list: string[] }
  seed?: SeedScopes
  // The "paste once, never revisit" scope lines: every scope source/target
  // could ever need across every transfer mode and optional-feature toggle,
  // not just whichever ones are on right now. See webui.py's dwd_payload().
  migrate_source_full?: string[]
  migrate_target_full?: string[]
}

export async function fetchDwd(): Promise<DwdPayload> {
  return getJSON<DwdPayload>('/api/dwd')
}

export async function checkDwdNow(): Promise<{ ok: boolean; status: StatusPayload }> {
  const res = await fetch('/api/check_dwd', { method: 'POST' })
  return res.json()
}

export interface ScopeCheck {
  scope: string
  ok: boolean
  error?: string
}

export interface ScopeDiagnosis {
  tenant: string
  domain?: string
  admin?: string
  combined_ok: boolean
  error: string
  scopes: ScopeCheck[]
}

/**
 * Bisects a tenant's combined OAuth scope request scope-by-scope when it
 * fails -- a single unauthorised (or not-yet-propagated) scope fails the
 * *whole* combined request with the same generic unauthorized_client
 * error, whatever else in it is fine. Mints one token per scope against
 * Google, so this is an explicit button click, never something polled.
 */
export async function diagnoseScopes(
  tenant: 'source' | 'target'
): Promise<{ ok: boolean; diagnosis: ScopeDiagnosis; error?: string }> {
  const res = await fetch('/api/scope_diagnosis', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ tenant }),
  })
  return res.json()
}

export interface SeedResult {
  ok: boolean
  error?: string
  /** True when the box was full and the run was put in line instead. Still
   *  `ok` -- the request was accepted, it just has not begun. The old
   *  behaviour was a 503 with `ok: false`, which told a tenant their work
   *  had been thrown away when in fact nobody's had. */
  queued?: boolean
  /** What to tell the operator, for either outcome. */
  msg?: string
}

/** One heavy job: running now, waiting, or finished waiting. */
export interface QueueEntry {
  id?: number
  jobName: string
  status?: string
  requestedBy?: string
  position?: number
  queuedAt?: string
  startedAt?: string
  finishedAt?: string
  detail?: string
  /** Whether this row belongs to the signed-in account. Other accounts'
   *  rows are shown as names and positions only -- "you are third" is
   *  meaningless if the two ahead of you are invisible. */
  mine?: boolean
}

export interface QueueSnapshot {
  capacity: number
  running: QueueEntry[]
  waiting: QueueEntry[]
  recent: QueueEntry[]
}

/** Polling this also nudges the dispatcher, which is deliberate: a slot
 *  freed by the OTHER server process (api_server.py's migrate) has no
 *  in-process hook to fire, so without a poll the queue would look stuck
 *  until somebody happened to run a webui job. */
export function fetchQueue(accountId?: number): Promise<QueueSnapshot> {
  return getJSON<QueueSnapshot>(`/api/queue${accountId ? `?account=${accountId}` : ''}`)
}

export async function cancelQueued(id: number): Promise<SeedResult> {
  const res = await fetch('/api/queue/cancel', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'include',
    body: JSON.stringify({ id }),
  })
  return res.json()
}

/** Everything optional about a seed run.
 *
 *  Named rather than positional. This was ten positional parameters, and
 *  adding an eleventh meant writing six `undefined`s at the one call site
 *  that needed it -- which is also how `--groups` came to be advertised by
 *  seed_scopes_payload and reachable from nowhere. */
export interface SeedOptions {
  allUsers?: boolean
  createUntilFull?: boolean
  /** Blank = size to the machine. The server refuses anything past twice
   *  its own recommendation; a seed the kernel kills hours in costs more
   *  than a slow one. */
  /** Seed only these services (comma-separated). For topping one up on a
   *  corpus that already exists -- chat, once the Chat app stops 404ing --
   *  rather than reseeding everything to recover one of them. */
  only?: string
  workers?: string
  /** A deleted Workspace address stays taken for 20 days, so a
   *  wipe-and-recreate that reuses names fails until they age out. */
  localpartPrefix?: string
  /** Shared drives belong to no user, so the per-user seed never makes one
   *  and shared_drives.py has nothing to migrate. Opt-in: they cost real
   *  tenant objects and most seeds do not need them. */
  sharedDrives?: string
  /** Comma-separated localparts. Blank seeds every user the tenant has,
   *  which on a real tenant is days. */
  users?: string
  /** Google Groups, their members, one nested group, and the group-typed
   *  Drive ACLs that need them to exist first. Needs
   *  admin.directory.group; the seeder says so and carries on without it. */
  groups?: boolean
  /** Seed up to the tenant's available Workspace seats instead of a fixed
   *  user list -- the requested set, capped at the licences free. */
  fitToLicenses?: boolean
  /** Ignore the user list and create accounts one at a time until the
   *  tenant's licences run out. */
  createUntilFullAlso?: boolean
  /** The outside address every cross-domain share, invite and mail points
   *  at -- the case a migration most often gets wrong. */
  externalEmail?: string
  /** Each user as if alone in a tenant of its own: no colleague and no
   *  company-wide share anywhere, only outside ones. */
  solo?: boolean
  /** Files owned OUTSIDE the source org (by the target admin), shared into each
   *  user -- runs seed_external_shares.py instead of the corpus. */
  externalOwnedPerUser?: string
  /** Emails per user. Blank scales with the chosen size. */
  mail?: string
  /** Events per user. Blank scales with the chosen size. */
  events?: string
  /** One oversized file per user (in MB) plus the "sent over Drive" mail
   *  that links to it -- what Gmail does with an attachment too big to send. */
  bigFileMb?: string
  /** After seeding, add filler files until each user's total Workspace
   *  storage reaches this many GB. */
  targetGbPerUser?: string
  /** Skip every seeding step and only top up storage toward
   *  targetGbPerUser (or fillUntilFull). Needs one of the two. */
  topUpOnly?: boolean
  /** Top up storage to each account's OWN Workspace limit instead of a
   *  fixed targetGbPerUser you have to guess -- "reseed until the tenant
   *  is full", read fresh per user rather than assumed from a plan name.
   *  Needs topUpOnly; conflicts with targetGbPerUser. */
  fillUntilFull?: boolean
  /** With fillUntilFull: % of each account's real limit to fill to. */
  fillPercent?: number
  /** The full awkward-corpus set on user 1 (\'first\'), on everyone
   *  (\'all\'), or nobody (\'none\'). */
  edgeCases?: string
  /** Set only when confirmDomain came from a superadmin's cross-account
   *  picker. Omitted, the request resolves against whoever is signed in --
   *  right for a tenant seeding itself, wrong for a superadmin acting on a
   *  domain a DIFFERENT account owns (see resolve_target_account in
   *  webui.py, and /api/seed's own comment on the bug this fixes). */
  accountId?: number
}

export async function runSeed(
  confirmDomain: string,
  scale: string,
  createUsers: boolean,
  reset: boolean,
  opts: SeedOptions = {},
): Promise<SeedResult> {
  const { allUsers, createUntilFull, workers, localpartPrefix,
          sharedDrives, users, groups, only, fitToLicenses,
          externalEmail, solo, externalOwnedPerUser, mail, events, bigFileMb, targetGbPerUser,
          topUpOnly, fillUntilFull, fillPercent, edgeCases, accountId } = opts
  const res = await fetch('/api/seed', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      account_id: accountId,
      confirm_domain: confirmDomain,
      scale,
      create_users: createUsers,
      reset,
      all_users: allUsers,
      create_until_full: createUntilFull,
      workers: workers || undefined,
      localpart_prefix: localpartPrefix || undefined,
      shared_drives: sharedDrives || undefined,
      users: users || undefined,
      groups: groups || undefined,
      only: only || undefined,
      fit_to_licenses: fitToLicenses || undefined,
      external_email: externalEmail || undefined,
      solo: solo || undefined,
      external_owned_per_user: externalOwnedPerUser || undefined,
      mail: mail || undefined,
      events: events || undefined,
      big_file_mb: bigFileMb || undefined,
      target_gb_per_user: targetGbPerUser || undefined,
      top_up_only: topUpOnly || undefined,
      fill_until_full: fillUntilFull || undefined,
      fill_percent: fillUntilFull ? fillPercent : undefined,
      edge_cases: edgeCases || undefined,
    }),
  })
  return res.json()
}

/**
 * Empties the TARGET tenant's seeded data (reset_target.py), typed-domain
 * gated exactly like runSeed -- the browser must type the domain back, the
 * server re-checks it against TARGET_DOMAIN before building the command, and
 * reset_target.py's own assert_sandbox() checks a third time regardless of
 * what this call decides. Nothing here can point at the source: the domain
 * the server compares against comes from Settings(), never from this body.
 */
export interface StorageSku {
  skuId: string; name: string; accounts: number; sampleUser: string
  /** ONE ACCOUNT'S share, from its licence (Starter 30 GB, Standard 2 TB).
   *  null = not known, or an unlimited plan -- never zero. */
  limitBytes: number | null
  /** What Drive itself reports as the limit. For a pooled tenant that is the
   *  whole tenant's storage, identical for every user -- not an account's. */
  poolBytes: number | null
  error: string
}
export const fetchStorageSummary = (accountId?: number) =>
  getJSON<{ error: string; skus: StorageSku[] }>(
    `/api/storage_summary${accountId ? `?account=${accountId}` : ''}`)

export async function runResetTarget(
  confirmDomain: string,
  accountId?: number,
  // Blank = every mapped user and every service, as before.
  only?: { users?: string; services?: string },
): Promise<SeedResult> {
  const res = await fetch('/api/reset_target', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ confirm_domain: confirmDomain, account_id: accountId,
                           users: only?.users || undefined,
                           services: only?.services || undefined }),
  })
  return res.json()
}

/**
 * Deletes the SOURCE tenant's users -- the corpus being migrated. Only ever
 * right when reseeding under different usernames, where the old accounts
 * must be gone rather than merely emptied. Gated on the SOURCE domain, so
 * muscle memory from the target button cannot fire this one.
 */
export async function runWipeSource(
  confirmDomain: string, accountId?: string
): Promise<SeedResult> {
  const res = await fetch('/api/wipe_source', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ confirm_domain: confirmDomain, account_id: accountId }),
  })
  return res.json()
}

/**
 * Deletes the target tenant's provisioned USERS (wipe_target.py), which
 * runResetTarget leaves behind -- it empties their data, not their
 * accounts. Same typed-domain gate: the server compares against
 * TARGET_DOMAIN from Settings(), never from this body, and wipe_target.py
 * re-runs reset_target.assert_sandbox() itself.
 */
export async function runWipeTarget(
  confirmDomain: string, accountId?: string
): Promise<SeedResult> {
  const res = await fetch('/api/wipe_target', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ confirm_domain: confirmDomain, account_id: accountId }),
  })
  return res.json()
}

/** Mirrors runResetTarget exactly, against reset_drive_ledger.py --
 *  always the SOURCE domain (see reset_drive_ledger_argv's own docstring
 *  in webui.py: it operates on source_email keys regardless of which
 *  tenant's files were actually wiped). */
export async function runResetDriveLedger(
  confirmDomain: string, services?: string, accountId?: string, users?: string
): Promise<SeedResult> {
  const res = await fetch('/api/reset_drive_ledger', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    // account_id is the migration being worked on. Resolved from the
    // session alone, a superadmin could only ever reset their own tenant --
    // which came back "set the source domain in step 2 first" rather than
    // saying the account was wrong.
    body: JSON.stringify({ confirm_domain: confirmDomain, services,
                           account_id: accountId || null,
                           users: users || undefined }),
  })
  return res.json()
}

// -- scope matrix -------------------------------------------------------------
export interface ScopePayload {
  lines: string[]
  totals: Record<string, Record<string, number>>
  volume: Record<string, number>
}

export async function fetchScope(): Promise<ScopePayload> {
  return getJSON<ScopePayload>('/api/scope')
}

// -- identities ----------------------------------------------------------------
export interface IdentityRow {
  source_email: string
  target_email: string
  entity_type: string
  status: string
}

export async function fetchIdentities(): Promise<IdentityRow[]> {
  const data = await getJSON<{ error: string; rows: IdentityRow[] }>('/api/identities')
  if (data.error) throw new Error(data.error)
  return data.rows
}

export async function saveIdentityPair(
  sourceEmail: string, targetEmail: string
): Promise<{ ok: boolean; error?: string; total?: number }> {
  const res = await fetch('/api/identities/save', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ source_email: sourceEmail, target_email: targetEmail }),
  })
  return res.json()
}

export interface DeployFields {
  host: string
  user: string
  port: string
  key: string
  uiPort?: string
}

/**
 * Saves the VPS connection to env.sh (DEPLOY_HOST etc.) without deploying --
 * lets "add my VPS" and "actually deploy to it" be two separate actions.
 * webui.py's own inline UI writes the same env.sh entries; whichever surface
 * saves last is what fetchConfig()'s `deploy` field returns to both.
 */
export async function saveDeployConfig(
  fields: DeployFields
): Promise<{ ok: boolean; error?: string; msg?: string }> {
  const res = await fetch('/api/deploy_config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      host: fields.host, user: fields.user, port: fields.port,
      key: fields.key, ui_port: fields.uiPort,
    }),
  })
  return res.json()
}

/**
 * Copies this tool to the VPS and starts its web UI there (deploy_remote.py).
 * `confirm` must be the literal string "DEPLOY", typed by the operator, and
 * is only checked server-side when includeCredentials is set -- sending
 * service-account keys and OAuth tokens to another host is the one
 * irreversible part of this action.
 */
export interface DeployHistoryEntry {
  id: string
  startedAt: string
  finishedAt: string | null
  host: string
  user: string
  port: string
  uiPort: string
  includeCredentials: boolean
  commit: string
  rc: number | null
}

/**
 * Every past /api/deploy call, most recent first. Previously the only
 * answer to "did the last deploy actually work, and what commit is
 * running on that VPS right now" was SSHing in and checking by hand.
 */
/** One deploy of THIS server, as sync_vps.sh recorded it on the box (logs/deploys.jsonl). */
export interface ServerDeploy {
  at: string; commit: string; subject: string; restarted: boolean; files: string[]; from: string
}
/** What this server runs, every recorded deploy (newest first), and the jobs a deploy
 *  that restarts services would stop right now. */
export interface DeployStatus {
  commit: string; deployedAt: string | null; history: ServerDeploy[]; busy: string[]
}
export const fetchDeployStatus = () => getJSON<DeployStatus>('/api/deploy_status')

export async function fetchDeployHistory(): Promise<DeployHistoryEntry[]> {
  const data = await getJSON<{ history: DeployHistoryEntry[] }>('/api/deploy_history')
  return data.history
}

export async function runDeploy(
  fields: DeployFields,
  includeCredentials: boolean,
  confirm?: string
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch('/api/deploy', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      host: fields.host, user: fields.user, port: fields.port,
      key: fields.key, ui_port: fields.uiPort,
      include_credentials: includeCredentials, confirm,
    }),
  })
  return res.json()
}

export interface SharedDriveStats {
  drives: number
  members: number
  unmappedMembers: number
  unreadable: number
  failed: number
}

export interface ConfigurationRead<T> {
  status: 'read' | 'unreadable' | 'missing'
  value?: T
  error?: string
  checkedAt?: string
}
export interface GroupConfiguration {
  source: string; target: string; exists: boolean
  status: 'matched' | 'different' | 'not_checked'
  differences: { field: string; source: unknown; target: unknown }[]
  blocked: string[]
  operations: { kind: string; body?: Record<string, unknown>; email?: string; role?: string }[]
  settings?: { source: ConfigurationRead<Record<string, unknown>>; target: ConfigurationRead<Record<string, unknown>> }
  members?: { source: ConfigurationRead<{ email?: string; role?: string }[]>; target: ConfigurationRead<{ email?: string; role?: string }[]> }
  metadata?: { source: Record<string, string>; target: Record<string, string> }
  aliases?: { source: string[]; target: string[] }
}
export interface ConfigurationReport {
  sourceDomain: string; targetDomain: string; checkedAt: string; planHash: string
  groups: GroupConfiguration[]
  targetOnlyGroups?: string[]
  groupInventory: { source: ConfigurationRead<unknown[]>; target: ConfigurationRead<unknown[]> }
  storage: { source: string; target: string
    sourceQuota: ConfigurationRead<Record<string, string | null>>
    targetQuota: ConfigurationRead<Record<string, string | null>>
    targetMinusSourceBytes: Record<string, string | null>
  }[]
  storagePolicy: { status: string; items: string[]; reason: string }
  limits: string[]
  applyResults?: { target: string; kind: string; status: string; error?: string }[]
}
export const fetchConfigurationReport = (accountId: number) =>
  getJSON<{ report: ConfigurationReport | null }>(`/api/configuration-report?account=${accountId}`)

export async function fetchSharedDrives(): Promise<SharedDriveStats | null> {
  const data = await getJSON<{ error: string; sharedDrives: SharedDriveStats }>(
    '/api/spa/shared_drives'
  )
  if (data.error) throw new Error(data.error)
  // {} before the shared-drive pass has ever run -- the caller renders
  // nothing rather than a row of confident zeros.
  return data.sharedDrives && Object.keys(data.sharedDrives).length
    ? data.sharedDrives
    : null
}


/** What the seeder will and will not be able to do, by capability.
 *  The seeder builds a separate credential per capability -- one missing
 *  scope disables that feature rather than the whole seed -- so "will this
 *  seed groups?" is a different question from "is delegation working". */
export interface SeedCapability {
  name: string
  flag: string
  scopes: string[]
  granted: boolean
}

export const fetchSeedScopes = () =>
  fetch('/api/seed-scopes', { credentials: 'include' })
    .then((r) => r.json() as Promise<{ domain: string; capabilities: SeedCapability[] }>)


/** A completed run, summarised. Lines are fetched per job by name when one
 *  is opened -- they are the large part and most are never looked at. */
export interface CompletedJob {
  /** null for a run recorded before per-run archives existed -- fetch those
   *  by name and accept that only the newest of that name survives. */
  runId: string | null
  name: string
  rc: number | null
  started?: number
  finished?: number
  elapsed?: number
  lineCount: number
  fromTranscript: boolean
  /** The request that started this run was recorded, so it can be replayed.
   *  False for runs saved before that was recorded. */
  retryable?: boolean
  /** Whose run this is, and which tenants that account has. Present when the
   *  list spans accounts (a superadmin's); the tenant is then the run's own,
   *  not whichever the signed-in account happens to have. */
  accountId?: number
  sourceDomain?: string | null
  targetDomain?: string | null
}

export const fetchCompletedJobs = () =>
  getJSON<{ jobs: CompletedJob[] }>('/api/job_history').then((r) => r.jobs || [])


/** Wipe a configured tenant's data and remove the setup itself.
 *  Destructive and one-way: see remove_tenant_setup.py for the order and
 *  why it is not adjustable. */
export async function removeTenantSetup(
  side: 'source' | 'target', domain: string, password: string,
  // "wipe" empties the tenant and leaves it usable; "remove_setup" undoes
  // ONLY the wizard (project, grant, config, key) and keeps the data;
  // "remove" takes both the setup AND the data. Sent explicitly, so the most
  // destructive one is never the fallback.
  mode: 'wipe' | 'remove' | 'remove_setup' | 'delete_users',
  // Which account's tenant to act on. Omitted = the caller's own; a
  // superadmin may name another (the "all configured domains" cards span
  // accounts). The server gates it the same way every cross-account write is.
  accountId?: number,
): Promise<SeedResult> {
  const res = await fetch('/api/remove_tenant_setup', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ side, mode, confirm_domain: domain,
                           admin_password: password,
                           account_id: accountId }),
  })
  return res.json()
}
