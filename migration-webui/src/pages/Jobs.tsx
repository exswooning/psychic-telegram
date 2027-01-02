import { useViewedAccount } from '@/hooks/useViewedAccount'
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Box, Typography, Card, CardContent, Stack, Chip, IconButton, Tooltip,
  Collapse, LinearProgress, Divider, CircularProgress, Button, TextField,
  MenuItem, FormControlLabel, FormGroup, Switch, Checkbox, Alert,
} from '@mui/material'
import {
  Refresh as RefreshIcon, ExpandMore as ExpandIcon, Language as DomainIcon,
  DeleteSweep as WipeIcon, PersonRemove as UsersIcon,
  Grass as SeedIcon, Key as KeyIcon, VpnKey as ScopeIcon,
  RocketLaunch as MigrateIcon, Science as DryRunIcon, Stop as StopIcon,
  Replay as RetryIcon,
} from '@mui/icons-material'
import {
  fetchTenantConfigStatus, TenantConfigStatus,
  fetchVerifiedDomains, VerifiedDomain,
  fetchFullSetupStatus, FullSetupStatus,
  fetchDwdStatus, fetchFleet, FleetNode, fetchActiveJobs,
  fetchMe, startMigration, stopJob as stopFleetJob,
  fetchCompletedJobsAcrossAccounts, fetchJobHistoryFor,
} from '@/api/controlPlane'
import {
  fetchJob, fetchJobHistory, fetchCompletedJobs, runSeed, fetchSeedScopes,
  JobStatus, JobResult,
  stopJob as stopSeedJob, retryJob,
} from '@/api/client'
import type { CompletedJob } from '@/api/client'
import ReasonCodeDialog from '@/components/ReasonCodeDialog'
import RunningJobCard from '@/components/RunningJobCard'
import QueuePanel from '@/components/QueuePanel'
import RunningJobDetail from '@/components/RunningJobDetail'
import { useRunningJobs, jobKind } from '@/hooks/useRunningJobs'
import type { RunningJob } from '@/hooks/useRunningJobs'
import SeedRunDashboard from '@/components/SeedRunDashboard'
import { groupRunsByDomain, needsAttention } from '@/utils/groupRuns'
import TenantActionDialog from '@/components/TenantActionDialog'
import SeedOneService from '@/components/SeedOneService'
import { removeTenantSetup } from '@/api/client'
import { formatPct } from '@/utils/formatPct'
import DomainSandboxToggle from '@/components/DomainSandboxToggle'
import RunTools from '@/components/RunTools'

const SEED_SCALES = ['tiny', 'small', 'medium', 'large', 'huge']
const SEEDABLE_SERVICES = ['drive', 'gmail', 'calendar', 'chat', 'contacts',
                          'tasks', 'gmail_settings']
// Cosmetic only -- the value sent to --only is always the raw name above.
const SERVICE_LABELS: Record<string, string> = { gmail_settings: 'gmail settings' }
// main.py migrate --services help text is the source of truth: "drive,
// gmail,calendar,chat,contacts,tasks -- or 'all' for every per-user
// service." Its default is 'all', which leaves Chat out: it is migrated only when asked for, so it starts unticked.
const MIGRATE_SERVICES = ['drive', 'gmail', 'calendar', 'chat', 'contacts', 'tasks']
const DEFAULT_MIGRATE_SERVICES = MIGRATE_SERVICES.filter((s) => s !== 'chat')

type Health = 'running' | 'healthy' | 'propagating' | 'attention' | 'not_set_up' | 'unknown'

const HEALTH_LABEL: Record<Health, string> = {
  running: 'Running', healthy: 'Healthy', propagating: 'Propagating',
  attention: 'Needs attention', not_set_up: 'Not set up', unknown: 'Unknown',
}
const HEALTH_COLOR: Record<Health, 'success' | 'warning' | 'error' | 'info' | 'default'> = {
  running: 'info', healthy: 'success', propagating: 'warning',
  attention: 'error', not_set_up: 'default', unknown: 'default',
}

// The cheap poll: job state, tenant config, full-setup progress. Every
// endpoint behind it answers in well under a second.
const POLL_MS = 5000
// The expensive one -- see refreshScopes for why it cannot share the above.
const SCOPE_POLL_MS = 60000

type Caveat = { api: string; note: string }

/** Delegation state, which the fast poll deliberately does not carry. */
interface ScopeState {
  domains: VerifiedDomain[]
  srcCaveats: Caveat[]
  tgtCaveats: Caveat[]
}

/** What the fast poll alone can establish. */
interface RawSide {
  side: 'source' | 'target'
  cfg: TenantConfigStatus | null
  setup: FullSetupStatus | null
}

interface SideJob extends RawSide {
  dwd: VerifiedDomain | null
  health: Health
  caveats: Caveat[]
}

function deriveHealth(cfg: TenantConfigStatus | null, dwd: VerifiedDomain | null,
                      setup: FullSetupStatus | null): Health {
  if (setup?.running) return 'running'
  if (!cfg?.domain) return 'not_set_up'
  if (!cfg?.hasKey) return 'attention'
  if (!dwd) return 'unknown'
  if (dwd.status === 'verified') return 'healthy'
  if (dwd.status === 'pending') return 'propagating'
  if (dwd.status === 'not_set_up') return 'attention'
  return 'attention'
}

/**
 * One glance at every active tenant setup, seed, and delegation job --
 * this tool runs a migration across (at least) two tenants at once, and
 * before this page each one's health lived on a different page (Setup
 * Wizard's own Result box, Verification's Verified Domains, the seed
 * job's own transcript) with nothing tying them together. Reuses the
 * exact same endpoints those already call -- no new backend surface,
 * just one place that composes them.
 */
const Jobs: React.FC = () => {
  const viewed = useViewedAccount()
  // Every running job, from every source -- webui's own Job, the fleet,
  // job_admission rows, full-setup and provisioning. One hook, so this page
  // and nothing else has to know where a job can come from.
  const { jobs: running } = useRunningJobs()
  const [stopping, setStopping] = useState<RunningJob | null>(null)
  // Runs already sent a Stop. The engine looks at its stop flag between items,
  // so one slow file can keep a stopped run alive; the second press on the same
  // run kills it instead. Keyed by run, forgotten once the run is gone.
  const [stopAsked, setStopAsked] = useState<Set<string>>(new Set())
  useEffect(() => {
    setStopAsked((prev) => {
      const kept = new Set([...prev].filter((k) => running.some((j) => j.key === k)))
      return kept.size === prev.size ? prev : kept
    })
  }, [running])
  const [detail, setDetail] = useState<RunningJob | null>(null)
  // Completed runs, read off disk. A Job lives in this process's memory
  // only, so every deploy loses it -- the transcripts survive precisely so
  // this page does not have to.
  const [done, setDone] = useState<CompletedJob[]>([])
  useEffect(() => {
    // Across accounts where the caller may see them: running jobs are listed
    // from every account, so a finished one must not drop out of view because
    // it belonged to a different account than the one signed in.
    fetchCompletedJobsAcrossAccounts()
      .catch(() => fetchCompletedJobs())
      .then(setDone).catch(() => setDone([]))
  }, [running.length])
  const [openDone, setOpenDone] = useState<RunningJob | null>(null)
  // Which finished run a retry is in flight for, and what came back.
  const [retrying, setRetrying] = useState<string | null>(null)
  const [retryMsg, setRetryMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const [rawSides, setSides] = useState<RawSide[] | null>(null)
  const [seedJob, setSeedJob] = useState<JobStatus | null>(null)
  const [seedHistory, setSeedHistory] = useState<JobResult | null>(null)
  // The migrate/delta/discover slot -- fleet_agent.py's own ps scan is what
  // finds this (main.py's pid isn't recorded anywhere else queryable), the
  // exact mechanism Mission Control's JobController already stops jobs
  // through. Only ever one node in this deployment, but the shape is a list.
  const [fleetJob, setFleetJob] = useState<FleetNode | null>(null)
  const [expanded, setExpanded] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [seedEnabled, setSeedEnabled] = useState(false)
  // Delegation state, polled on its own much slower clock -- see SCOPE_POLL_MS.
  const [scopes, setScopes] = useState<ScopeState>(
    { domains: [], srcCaveats: [], tgtCaveats: [] })
  // Guards against a slow round overlapping itself. Deliberately a ref, not
  // state: it must be readable and writable inside the same tick without
  // scheduling a render.
  const busy = useRef(false)

  useEffect(() => { fetchMe().then((a) => setSeedEnabled(a.seed_enabled)).catch(() => {}) }, [])

  const refresh = useCallback(async () => {
    // Without this, a round slower than POLL_MS overlaps its own successor
    // and the overlap compounds: the interval keeps firing regardless of
    // whether the last one came back.
    if (busy.current) return
    busy.current = true
    setLoading(true)
    try {
      const [srcCfg, tgtCfg, srcSetup, tgtSetup, job, hist, nodes, activeJobs, me] = await Promise.all([
        fetchTenantConfigStatus('source', viewed).catch(() => null),
        fetchTenantConfigStatus('target', viewed).catch(() => null),
        fetchFullSetupStatus('source').catch(() => null),
        fetchFullSetupStatus('target').catch(() => null),
        fetchJob(0).catch(() => null),
        fetchJobHistory('seed').catch(() => null),
        fetchFleet().catch(() => [] as FleetNode[]),
        fetchActiveJobs().catch(() => []),
        fetchMe().catch(() => null),
      ])
      setSides([
        { side: 'source', cfg: srcCfg, setup: srcSetup },
        { side: 'target', cfg: tgtCfg, setup: tgtSetup },
      ])
      // `external` means "not in this server process's memory", NOT "not
      // mine": every webui restart drops the in-memory Job while the child
      // keeps running (KillMode=process), so an account's own seed reports
      // external within minutes. job_admission is the real ownership
      // record -- without consulting it, the account that started the seed
      // saw no seed card at all.
      const mine = job?.name
        ? (activeJobs as { account_id: number | null; job_name: string }[])
            .some((r) => r.account_id === (me?.id ?? null) && r.job_name === job.name)
        : false
      setSeedJob(job && job.name === 'seed' && (!job.external || mine) ? job : null)
      setSeedHistory(hist)
      // A node reports its own active job, so the report is only worth as
      // much as the node's liveness. This box carried active_job
      // "--account-id" against a dead pid with a 43-HOUR-old heartbeat, and
      // healthy:false on the record itself -- and the card rendered a
      // spinner, an indeterminate progress bar and a working Stop button
      // over the top of it, four hours after everything had finished. The
      // server already computes `healthy` from last_seen for exactly this
      // reason; not consulting it was the whole bug.
      setFleetJob(nodes.find(fleetJobIsLive) ?? null)
    } finally {
      setLoading(false)
      busy.current = false
    }
  }, [viewed])

  // Delegation is verified FUNCTIONALLY -- Google offers no way to read a
  // delegation entry back, so each of these mints a real token per scope.
  // Measured against this deployment: verified-domains 29.2s, dwd/status
  // source 18.2s, target 14.3s. On the old 5s loop that meant roughly six
  // rounds in flight at once, permanently, each holding three live Google
  // round-trips; first paint was 12-30s of blank spinner and `loading`
  // never cleared, so Refresh sat disabled forever. A finished 5.5-hour,
  // 200-user seed read as "nothing here". Delegation changes when somebody
  // edits it in the Admin Console, not second to second -- a minute is far
  // more resolution than it needs.
  const refreshScopes = useCallback(async () => {
    const [dwd, srcDwdStatus, tgtDwdStatus] = await Promise.all([
      fetchVerifiedDomains().catch(() => ({ domains: [] as VerifiedDomain[] })),
      // An API can report ENABLED and still 404 every call -- Chat needs an
      // app configured in the Cloud console, which has no API, so this is
      // the only way to know before a seed/migrate run hits it.
      fetchDwdStatus('source').catch(() => null),
      fetchDwdStatus('target').catch(() => null),
    ])
    setScopes({
      domains: dwd.domains,
      srcCaveats: srcDwdStatus?.caveats ?? [],
      tgtCaveats: tgtDwdStatus?.caveats ?? [],
    })
  }, [])

  useEffect(() => {
    refresh()
    const id = setInterval(refresh, POLL_MS)
    return () => clearInterval(id)
  }, [refresh])

  useEffect(() => {
    refreshScopes()
    const id = setInterval(refreshScopes, SCOPE_POLL_MS)
    return () => clearInterval(id)
  }, [refreshScopes])

  // Composed from both clocks. Until the slow one has answered once, dwd is
  // null and deriveHealth reports 'unknown' -- which is the truth at that
  // moment, and is shown rather than withholding the whole page behind it.
  const sides: SideJob[] | null = useMemo(() => rawSides?.map((r) => {
    const dwd = scopes.domains.find((d) => d.side === r.side) ?? null
    return {
      ...r,
      dwd,
      health: deriveHealth(r.cfg, dwd, r.setup),
      caveats: r.side === 'source' ? scopes.srcCaveats : scopes.tgtCaveats,
    }
  }) ?? null, [rawSides, scopes])

  const toggle = (key: string) => setExpanded((cur) => (cur === key ? null : key))

  const [openDomain, setOpenDomain] = useState<string | null>(null)

  // Grouped by the tenant it happened to. The rule lives in
  // groupRunsByDomain so its test exercises that code rather than a copy.
  // Which tenant a Wipe / Delete users was asked for, or null. Held here
  // rather than per card so only one gate can ever be open.
  //
  // Narrower than the dialog's own Mode on purpose: this page offers the
  // two data actions, not Repair (which needs a console sign-in) or Remove
  // (which ends the tenant). Typing it that way is what makes the compiler
  // refuse a fourth button wired to an endpoint that cannot serve it.
  const [actOn, setActOn] = useState<
    { domain: string; side: 'source' | 'target'
      mode: 'wipe' | 'delete_users' } | null>(null)

  const byDomain = useMemo(() => groupRunsByDomain(
    done,
    sides?.find((x) => x.side === 'source')?.cfg?.domain,
    sides?.find((x) => x.side === 'target')?.cfg?.domain,
  ), [done, sides])

  const retry = async (d: CompletedJob, key: string) => {
    setRetrying(key)
    setRetryMsg(null)
    try {
      const r = await retryJob(d.name, d.runId, d.accountId, fetchJobHistoryFor)
      setRetryMsg({ ok: r.ok, text: r.ok
        ? (r.queued ? (r.msg || 'queued — it will start on its own') : `${d.name} started again`)
        : (r.error || 'could not start') })
      if (r.ok) refresh()
    } catch (e) {
      setRetryMsg({ ok: false, text: e instanceof Error ? e.message : String(e) })
    } finally {
      setRetrying(null)
    }
  }
  const attention = useMemo(() => needsAttention(done).slice(0, 6), [done])

  // One finished run as a card. Extracted because it is rendered from
  // inside a per-domain group now, and inlining it there put the whole
  // thing three levels deep in a map inside a map.
  const renderDoneCard = (d: CompletedJob, where = 'runs') => {
    // The id, when there is one: two wipes of the same tenant are two runs,
    // and keying on the name alone made React render one and silently drop
    // the other.
    const key = d.runId || `name-${d.name}`
    return (
      <RunningJobCard
        key={key}
        job={{
          key: `done-${key}`, kind: jobKind(d.name), label: d.name,
          detail: `${d.lineCount.toLocaleString()} line(s) of output`
            + (d.fromTranscript ? ' — read from the transcript' : ''),
          pct: null, elapsedSec: d.elapsed,
        }}
        finished={{ rc: d.rc, when: d.finished }}
        action={d.rc != null && d.rc !== 0 ? (
          <Tooltip title={d.retryable ? 'Start this run again, exactly as before'
            : 'Started before retries were recorded — start it again from the Seed Wizard'}>
            <span>
              <Button size="small" variant="outlined" startIcon={<RetryIcon />}
                      data-testid={`retry-${where}-${key}`}
                      disabled={!d.retryable || retrying !== null}
                      onClick={() => retry(d, key)}>
                Retry
              </Button>
            </span>
          </Tooltip>
        ) : undefined}
        onOpen={async () => {
          // The lines are fetched only when one is opened: most never are,
          // and a finished seed carries thousands.
          const full = await (d.accountId != null && d.runId
            ? fetchJobHistoryFor(d.accountId, d.runId)
            : fetchJobHistory(d.name, d.runId)).catch(() => null)
          setOpenDone({
            key: `done-${key}`, kind: jobKind(d.name), label: d.name,
            detail: `exit ${d.rc ?? '?'} — ${d.lineCount.toLocaleString()} line(s)`,
            pct: null, elapsedSec: d.elapsed,
            done: true, finishedAt: d.finished, rc: d.rc,
            lines: full?.lines ?? [],
          })
        }}
      />
    )
  }

  return (
    <Box>
      <Stack direction="row" alignItems="center" sx={{ mb: 0.5 }}>
        <Typography variant="h4" sx={{ fontWeight: 700, flexGrow: 1 }}>Jobs</Typography>
        <Tooltip title="Refresh">
          <span>
            <IconButton size="small" onClick={refresh} disabled={loading}
                        aria-label="Refresh jobs">
              <RefreshIcon fontSize="small" />
            </IconButton>
          </span>
        </Tooltip>
      </Stack>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 3 }}>
        Every job in one place — seeds, migrations, setups and resets.
        Anything currently running is at the top; click a row below for the
        full breakdown of a tenant.
      </Typography>

      <RunTools />

      {/* Running Now used to be a separate page, so a job started here was
          watched somewhere else. It is a label on these cards now. */}
      {running.length > 0 && (
        <Box sx={{ mb: 3 }} data-testid="running-jobs">
          <Typography variant="overline" color="text.secondary">
            Running now
          </Typography>
          <Stack direction="row" flexWrap="wrap" gap={1.5} sx={{ mt: 0.5 }}>
            {running.map((j) => (
              <RunningJobCard
                key={j.key} job={j}
                onOpen={() => setDetail(j)}
                action={j.stop ? (
                  <Tooltip title={stopAsked.has(j.key) || j.stopAsked
                    ? 'Force stop -- it took the stop and is still running' : 'Stop this job'}>
                    <span>
                      <IconButton size="small" color="error"
                                  aria-label={stopAsked.has(j.key) || j.stopAsked
                                    ? `Force stop ${j.label}` : `Stop ${j.label}`}
                                  data-testid={`stop-${j.key}`}
                                  onClick={() => setStopping(j)}>
                        <StopIcon fontSize="small" />
                      </IconButton>
                    </span>
                  </Tooltip>
                ) : undefined}
              />
            ))}
          </Stack>
        </Box>
      )}

      {/* Same gate as Mission Control's: typing the domain, not a generic
          word, because the mistake worth catching is aiming at the wrong
          one of two configured tenants. */}
      <TenantActionDialog
        target={actOn ? { domain: actOn.domain, mode: actOn.mode } : null}
        onCancel={() => setActOn(null)}
        onConfirm={async (password) => {
          const r = await removeTenantSetup(actOn!.side, actOn!.domain,
                                            password, actOn!.mode)
          if (!r.ok) throw new Error(r.error || `could not ${actOn!.mode} the tenant`)
          refresh()
        }} />

      {/* Below Running Now on purpose: the queue only matters once the
          box is busy, and that is exactly when Running Now is non-empty. */}
      <Box sx={{ mb: 3 }} data-testid="job-queue">
        <QueuePanel />
      </Box>

      {sides === null && (
        <Box sx={{ display: 'flex', justifyContent: 'center', py: 6 }}>
          <CircularProgress size={28} />
        </Box>
      )}

      {/* Kept fresh while open: the hook repolls every 5s, and a detail
          view frozen at the moment it was opened is worse than none. */}
      <RunningJobDetail
        job={detail ? (running.find((r) => r.key === detail.key) ?? detail) : null}
        onClose={() => setDetail(null)} />

      {/* A finished run's detail is fixed, so it is not re-read from the
          live list the way a running one is. */}
      <RunningJobDetail job={openDone} onClose={() => setOpenDone(null)} />

      <ReasonCodeDialog
        open={!!stopping}
        title={stopping ? `${stopAsked.has(stopping.key) || stopping.stopAsked ? 'Force stop' : 'Stop'} ${stopping.label}` : ''}
        description={stopping && (stopAsked.has(stopping.key) || stopping.stopAsked)
          ? <>Kills the process now. Work already recorded is kept and a re-run
            resumes from it, but a file being copied is left half done.</>
          : <>This ends the running job. Work already done is kept —
            seeds and migrations are resumable — but anything in flight stops
            where it is.</>}
        onCancel={() => setStopping(null)}
        onConfirm={async (reason) => {
          const j = stopping
          setStopping(null)
          if (!j?.stop) return
          const force = stopAsked.has(j.key) || !!j.stopAsked
          await j.stop(reason, force)
          if (!force) setStopAsked((prev) => new Set(prev).add(j.key))
        }}
      />

      {retryMsg && (
        <Alert severity={retryMsg.ok ? 'success' : 'error'} sx={{ mb: 2 }}
               onClose={() => setRetryMsg(null)}>{retryMsg.text}</Alert>
      )}

      {/* Killed and failed runs used to sit inside the collapsed tenant rows
          below, so a stopped job simply was not on the page. */}
      {attention.length > 0 && (
        <Box sx={{ mb: 3 }} data-testid="attention-jobs">
          <Typography variant="overline" color="text.secondary">
            Stopped or failed
          </Typography>
          <Stack direction="row" flexWrap="wrap" gap={1.5} sx={{ mt: 0.5 }}>
            {attention.map((d) => renderDoneCard(d, 'attention'))}
          </Stack>
        </Box>
      )}

      {done.length > 0 && (
        <Box sx={{ mb: 3 }} data-testid="completed-jobs">
          <Stack direction="row" alignItems="baseline" gap={1}>
            <Typography variant="overline" color="text.secondary">
              Finished runs
            </Typography>
            <Typography variant="caption" color="text.disabled">
              {done.length.toLocaleString()} recorded across{' '}
              {byDomain.length} tenant{byDomain.length === 1 ? '' : 's'}
            </Typography>
          </Stack>

          {/* Grouped by the tenant it happened TO, because that is the
              question being asked of this list -- "what has been done to
              this domain" -- and a flat newest-first list answers it only
              by reading every card. One row per tenant, expanded on click. */}
          <Stack spacing={1} sx={{ mt: 0.5 }}>
            {byDomain.map(({ domain, runs, side, configured }) => {
              const open = openDomain === domain
              const newest = runs[0]
              return (
                <Card key={domain} variant="outlined"
                      data-testid={`domain-runs-${domain}`}>
                  <CardContent sx={{ py: 1.25, '&:last-child': { pb: 1.25 } }}>
                    <Stack direction="row" alignItems="center" spacing={1}
                           sx={{ cursor: 'pointer' }}
                           onClick={() => setOpenDomain(open ? null : domain)}>
                      <DomainIcon fontSize="small" color="action" />
                      <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>
                        {domain}
                      </Typography>
                      <Chip size="small" variant="outlined"
                            label={`${runs.length} run${runs.length === 1 ? '' : 's'}`} />
                      <Typography variant="caption" color="text.secondary"
                                  sx={{ flexGrow: 1 }}>
                        {newest?.finished
                          ? `last: ${newest.name} · ${new Date(newest.finished * 1000).toLocaleString()}`
                          : `last: ${newest?.name ?? '--'}`}
                      </Typography>
                      {/* The same two actions Mission Control's Working
                          Domains card carries, on the card an operator is
                          already looking at this tenant's history from.
                          Same component, so the typed-domain gate and the
                          copy explaining what survives cannot drift apart
                          between the two places. stopPropagation because
                          the header row is the expand toggle -- otherwise
                          reaching for Wipe also collapses the runs. */}
                      {configured && (
                        <Stack direction="row" spacing={1}
                               onClick={(e) => e.stopPropagation()}>
                          <Button size="small" color="warning" variant="outlined"
                                  startIcon={<WipeIcon />}
                                  data-testid={`wipe-runs-${domain}`}
                                  onClick={() => setActOn({ domain, side, mode: 'wipe' })}>
                            Wipe data
                          </Button>
                          <Button size="small" color="error" variant="outlined"
                                  startIcon={<UsersIcon />}
                                  data-testid={`delete-users-runs-${domain}`}
                                  onClick={() => setActOn({ domain, side,
                                                            mode: 'delete_users' })}>
                            Delete users
                          </Button>
                          {/* Only for the source: the seeder writes
                              fabricated data, and the target is the tenant a
                              migration writes INTO. */}
                          {side === 'source' && seedEnabled && (
                            <SeedOneService domain={domain} onStarted={refresh} />
                          )}
                        </Stack>
                      )}
                      <ExpandIcon fontSize="small"
                                  sx={{ transform: open ? 'rotate(180deg)' : 'none',
                                        transition: 'transform .15s' }} />
                    </Stack>
                    <Collapse in={open}>
                      <Stack direction="row" flexWrap="wrap" gap={1.5}
                             sx={{ mt: 1.5 }}>
                        {runs.map((d) => renderDoneCard(d))}
                      </Stack>
                    </Collapse>
                  </CardContent>
                </Card>
              )
            })}
          </Stack>
        </Box>
      )}

      <Stack spacing={1.5}>
        {sides?.map((j) => (
          <SideJobCard key={j.side} job={j} open={expanded === j.side}
                      onToggle={() => toggle(j.side)}
                      seedEnabled={seedEnabled}
                      targetReady={sides.find((s) => s.side === 'target')?.cfg?.hasKey ?? false}
                      seedJob={j.side === 'source' ? seedJob : null}
                      fleetJob={j.side === 'source' ? fleetJob : null}
                      onStarted={refresh} />
        ))}

        {(seedJob?.name === 'seed' || seedHistory) && (
          <SeedJobCard job={seedJob} history={seedHistory}
                      open={expanded === 'seed'} onToggle={() => toggle('seed')}
                      onStopped={refresh} />
        )}
      </Stack>
    </Box>
  )
}

// Whatever's running for this side, regardless of which of the three
// separate job systems owns it (full_setup.py's own progress file,
// webui.py's per-account Job, or main.py found live via fleet_agent.py's ps
// scan) -- so the collapsed header never has to be expanded just to learn
// something is in flight, and Stop always has one consistent place to live.
// fleet_agent.py posts on a 30s interval, so a node that has not been heard
// from in several intervals is not reporting -- whatever it last said about
// a running job is a stale claim, not an observation.
const HEARTBEAT_STALE_AFTER_S = 150

function fleetJobIsLive(n: FleetNode): boolean {
  if (!n.active_job || !n.job_pid) return false
  if (!n.healthy) return false
  // null means the server could not derive an age; treat unknown as stale
  // rather than live -- the failure mode of the opposite default is a Stop
  // button pointed at a process that no longer exists.
  if (n.secondsSinceHeartbeat == null) return false
  return n.secondsSinceHeartbeat <= HEARTBEAT_STALE_AFTER_S
}

type ActiveRun = {
  kind: 'setup' | 'seed' | 'fleet'; label: string; pct: number | null
  stop: (reason: string) => Promise<void>
}

const SideJobCard: React.FC<{
  job: SideJob; open: boolean; onToggle: () => void
  seedEnabled: boolean; targetReady: boolean
  seedJob: JobStatus | null; fleetJob: FleetNode | null
  onStarted: () => void
}> = ({ job, open, onToggle, seedEnabled, targetReady, seedJob, fleetJob, onStarted }) => {
    const { side, cfg, dwd, setup, health } = job
    const label = cfg?.domain || `${side} (not set up)`
    const [stopAsk, setStopAsk] = useState(false)
    const [stopBusy, setStopBusy] = useState(false)
    const [stopError, setStopError] = useState<string | null>(null)

    const active: ActiveRun | null = setup?.running
      ? {
          kind: 'setup', pct: setup.progressPct ?? null,
          label: setup.progressLabel || 'setting up…',
          stop: async (reason) => {
            if (!setup.pid) throw new Error('no pid recorded for this run yet -- try again shortly')
            const r = await stopFleetJob(setup.pid, reason)
            if (!r.ok) throw new Error(r.detail || 'could not stop')
          },
        }
      : seedJob?.running
      ? {
          kind: 'seed', pct: seedJob.progressPct ?? null, label: 'seeding…',
          stop: async () => { await stopSeedJob() },
        }
      : fleetJob
      ? {
          kind: 'fleet', pct: null, label: `${fleetJob.active_job} running…`,
          stop: async (reason) => {
            const r = await stopFleetJob(fleetJob.job_pid!, reason)
            if (!r.ok) throw new Error(r.detail || 'could not stop')
          },
        }
      : null

    const runStop = async (reason: string) => {
      if (!active) return
      setStopBusy(true); setStopError(null)
      try {
        await active.stop(reason)
        setStopAsk(false)
        onStarted()
      } catch (e: unknown) {
        setStopError((e instanceof Error ? e.message : String(e)))
      } finally {
        setStopBusy(false)
      }
    }

    return (
      <Card elevation={0} sx={{ borderRadius: 2, border: '1px solid', borderColor: 'divider' }}>
        <Box onClick={onToggle} data-testid={`tenant-card-${side}`} sx={{
          display: 'flex', alignItems: 'center', gap: 1.5, p: 2, cursor: 'pointer',
          '&:hover': { bgcolor: 'action.hover' },
        }}>
          <DomainIcon color="action" fontSize="small" />
          <Box sx={{ flexGrow: 1, minWidth: 0 }}>
            <Stack direction="row" spacing={1} alignItems="center">
              <Typography variant="body1" sx={{ fontWeight: 600 }} noWrap>{label}</Typography>
              <Chip size="small" label={side} variant="outlined" sx={{ textTransform: 'capitalize' }} />
            </Stack>
            {active ? (
              <Typography variant="caption" color="text.secondary">
                {active.label}{typeof active.pct === 'number' && ` — ${formatPct(active.pct)}`}
              </Typography>
            ) : (
              <Typography variant="caption" color="text.secondary">
                {cfg?.hasKey ? 'SA key on file' : 'no SA key yet'}
                {dwd && ` · ${dwd.live}/${dwd.total} DWD scopes live`}
              </Typography>
            )}
          </Box>
          {active && <CircularProgress size={16} />}
          {active && (
            <Button size="small" color="error" startIcon={<StopIcon />}
                    onClick={(e) => { e.stopPropagation(); setStopAsk(true) }}>
              Stop
            </Button>
          )}
          <Chip size="small" label={HEALTH_LABEL[health]} color={HEALTH_COLOR[health]}
               variant={health === 'healthy' ? 'filled' : 'outlined'} />
          <ExpandIcon sx={{ transform: open ? 'rotate(180deg)' : 'none', transition: 'transform 0.15s' }} />
        </Box>

        {active && (
          <Box sx={{ px: 2, pb: open ? 0 : 2 }}>
            {typeof active.pct === 'number' ? (
              <LinearProgress variant="determinate" value={active.pct} sx={{ height: 6, borderRadius: 3 }} />
            ) : (
              <LinearProgress sx={{ height: 6, borderRadius: 3 }} />
            )}
          </Box>
        )}

        <ReasonCodeDialog
          open={stopAsk} busy={stopBusy} error={stopError} destructive
          title={active ? `Stop ${active.kind === 'setup' ? 'setup' : active.kind === 'seed' ? 'seeding' : active.label.replace(' running…', '')}` : 'Stop'}
          description={
            <>Sends <strong>SIGINT</strong> to the running process for <strong>{label}</strong>.
            It finishes the item in flight and commits, so nothing already done is lost --
            this is a pause, not a rollback.</>
          }
          onCancel={() => { setStopAsk(false); setStopError(null) }}
          onConfirm={runStop}
        />

        <Collapse in={open}>
          <Divider />
          <CardContent sx={{ pt: 2 }}>
            <Stack spacing={2}>
              <Box>
                <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 0.5 }}>
                  <KeyIcon fontSize="small" color="action" />
                  <Typography variant="subtitle2" sx={{ fontWeight: 600 }}>Service account</Typography>
                </Stack>
                {cfg?.hasKey ? (
                  <Typography variant="body2" color="text.secondary" sx={{ fontFamily: 'ui-monospace, monospace' }}>
                    client ID {cfg.clientId}
                  </Typography>
                ) : (
                  <Typography variant="body2" color="text.secondary">
                    No key on file yet -- run Setup Wizard for this side.
                  </Typography>
                )}
              </Box>

              <Box>
                <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 0.5 }}>
                  <ScopeIcon fontSize="small" color="action" />
                  <Typography variant="subtitle2" sx={{ fontWeight: 600 }}>
                    Domain-wide delegation {dwd && `(${dwd.live}/${dwd.total})`}
                  </Typography>
                </Stack>
                <Typography variant="body2" color="text.secondary">
                  {!dwd ? 'Not checked yet.'
                    : dwd.status === 'verified' ? 'All required scopes are live.'
                    : dwd.status === 'pending' ? 'Granted, still propagating on Google\'s side.'
                    : dwd.status === 'not_set_up' ? 'No delegation attempted yet.'
                    : dwd.error || `${dwd.total - dwd.live} scope(s) not live.`}
                </Typography>
                {job.caveats.map((c) => (
                  <Alert key={c.api} severity="warning" sx={{ mt: 1 }}>
                    <strong>{c.api}</strong> is enabled but not yet usable. {c.note}
                  </Alert>
                ))}
              </Box>

              {setup?.result && (
                <Box>
                  <Typography variant="subtitle2" sx={{ fontWeight: 600, mb: 0.5 }}>
                    Last setup run
                    <Chip size="small" sx={{ ml: 1 }} label={setup.result.ok ? 'ok' : 'failed'}
                         color={setup.result.ok ? 'success' : 'error'}
                         variant={setup.result.ok ? 'outlined' : 'filled'} />
                    {/* Undated, a failure from the previous evening reads
                        as one from a minute ago. */}
                    {setup.resultAt && (
                      <Typography component="span" variant="caption"
                                  color="text.secondary" sx={{ ml: 1 }}>
                        {new Date(setup.resultAt * 1000).toLocaleString()}
                      </Typography>
                    )}
                  </Typography>
                  <Box component="pre" sx={{
                    fontSize: 11, p: 1.5, bgcolor: 'action.hover', borderRadius: 1,
                    overflowX: 'auto', maxHeight: 220, whiteSpace: 'pre-wrap', m: 0,
                  }}>
                    {setup.result.phases.map((p) =>
                      `${p.status === 'ok' ? 'ok  ' : p.status === 'failed' ? 'FAIL' : p.status === 'skipped' ? '--  ' : '..  '} `
                      + `${p.name}${p.detail ? '  ' + p.detail : ''}`
                    ).join('\n')}
                  </Box>
                </Box>
              )}

              {side === 'source' && cfg && cfg.hasKey && (
                <>
                  <Divider />
                  {seedEnabled && <SeedPanel domain={cfg.domain} onStarted={onStarted} />}
                  <MigratePanel domain={cfg.domain} targetReady={targetReady} onStarted={onStarted} />
                </>
              )}
            </Stack>
          </CardContent>
        </Collapse>
      </Card>
    )
  }

const SeedPanel: React.FC<{ domain: string; onStarted: () => void }> = ({ domain, onStarted }) => {
  const [scale, setScale] = useState('small')
  const [createUsers, setCreateUsers] = useState(false)
  const [groups, setGroups] = useState(false)
  const [ask, setAsk] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [done, setDone] = useState<string | null>(null)
  // Every remaining seeder ability, behind an "Advanced" disclosure so the
  // common case (scale + create users) stays a two-click job.
  const [advanced, setAdvanced] = useState(false)
  const [users, setUsers] = useState('')
  const [allUsers, setAllUsers] = useState(false)
  const [createUntilFull, setCreateUntilFull] = useState(false)
  const [fitToLicenses, setFitToLicenses] = useState(false)
  const [localpartPrefix, setLocalpartPrefix] = useState('')
  const [sharedDrives, setSharedDrives] = useState('')
  const [workers, setWorkers] = useState('')
  const [externalEmail, setExternalEmail] = useState('')
  const [solo, setSolo] = useState(false)
  const [externalOwned, setExternalOwned] = useState('')
  const [mail, setMail] = useState('')
  const [events, setEvents] = useState('')
  const [bigFileMb, setBigFileMb] = useState('')
  const [targetGb, setTargetGb] = useState('')
  const [topUpOnly, setTopUpOnly] = useState(false)
  const [edgeCases, setEdgeCases] = useState('first')
  // All services on by default; unchecking any sends --only for the rest.
  const [services, setServices] = useState<Record<string, boolean>>(
    () => Object.fromEntries(SEEDABLE_SERVICES.map((x) => [x, true])))
  const onlyList = SEEDABLE_SERVICES.filter((x) => services[x])
  const limited = onlyList.length !== SEEDABLE_SERVICES.length
  // Whether the group scope is actually delegated. seed_scopes_payload has
  // advertised this capability all along; the checkbox says plainly when
  // the grant behind it is missing, rather than letting someone tick it and
  // find out from a line in the transcript.
  const [groupScope, setGroupScope] = useState<boolean | null>(null)
  useEffect(() => {
    fetchSeedScopes()
      .then((r) => setGroupScope(
        r.capabilities.find((c) => c.flag === '--groups')?.granted ?? null))
      .catch(() => setGroupScope(null))
  }, [])

  const launch = async () => {
    setBusy(true); setError(null)
    try {
      const r = await runSeed(domain, scale, createUsers, false, {
        groups,
        users: users.trim() || undefined,
        allUsers: allUsers || undefined,
        createUntilFull: createUntilFull || undefined,
        fitToLicenses: fitToLicenses || undefined,
        localpartPrefix: localpartPrefix.trim() || undefined,
        sharedDrives: sharedDrives.trim() || undefined,
        workers: workers.trim() || undefined,
        externalEmail: externalEmail.trim() || undefined,
        solo: solo || undefined,
        externalOwnedPerUser: externalOwned.trim() || undefined,
        mail: mail.trim() || undefined,
        events: events.trim() || undefined,
        bigFileMb: bigFileMb.trim() || undefined,
        targetGbPerUser: targetGb.trim() || undefined,
        topUpOnly: topUpOnly || undefined,
        edgeCases: edgeCases !== 'first' ? edgeCases : undefined,
        only: limited ? onlyList.join(',') : undefined,
      })
      if (!r.ok) throw new Error(r.error || 'seed failed')
      // A queued run is accepted, not started -- saying "started" and then
      // showing no output is the confusing half of the old behaviour.
      setDone(r.queued
        ? (r.msg || 'The box is busy — this seed is queued and will start on its own.')
        : 'Seed started -- see "Seed source tenant" below for live output.')
      setAsk(false)
      onStarted()
    } catch (e: unknown) {
      setError((e instanceof Error ? e.message : String(e)))
    } finally {
      setBusy(false)
    }
  }

  return (
    <Box>
      <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 0.5 }}>
        <SeedIcon fontSize="small" color="action" />
        <Typography variant="subtitle2" sx={{ fontWeight: 600 }}>Seed this tenant</Typography>
      </Stack>
      <DomainSandboxToggle domain={domain} />
      <Stack direction="row" spacing={2} sx={{ flexWrap: 'wrap', gap: 1, alignItems: 'center' }}>
        <TextField select size="small" label="Scale" value={scale}
                   onChange={(e) => setScale(e.target.value)} sx={{ width: 110 }}>
          {SEED_SCALES.map((s) => <MenuItem key={s} value={s}>{s}</MenuItem>)}
        </TextField>
        <FormControlLabel
          control={<Switch checked={createUsers} onChange={(e) => setCreateUsers(e.target.checked)} />}
          label={<Typography variant="body2">Create users</Typography>}
        />
        <Tooltip title={groupScope === false
          ? 'admin.directory.group is not delegated — the seed will say so and '
            + 'carry on without groups'
          : 'Creates Google Groups, their members, one nested group, and the '
            + 'group-typed Drive ACLs that need them to exist first'}>
          <FormControlLabel
            control={<Switch checked={groups} data-testid="seed-groups"
                             onChange={(e) => setGroups(e.target.checked)} />}
            label={
              <Typography variant="body2"
                          color={groupScope === false ? 'text.disabled' : undefined}>
                Groups{groupScope === false ? ' (scope not granted)' : ''}
              </Typography>}
          />
        </Tooltip>
        <Button size="small" variant="contained" startIcon={<SeedIcon />}
                data-testid="seed-now" onClick={() => setAsk(true)}>
          Seed now
        </Button>
        <Button size="small" variant="text" data-testid="seed-advanced-toggle"
                endIcon={<ExpandIcon sx={{ transform: advanced ? 'rotate(180deg)' : 'none',
                                           transition: '0.2s' }} />}
                onClick={() => setAdvanced((v) => !v)}>
          {advanced ? 'Fewer options' : 'Advanced options'}
        </Button>
      </Stack>

      <Collapse in={advanced} unmountOnExit data-testid="seed-advanced">
        <Box sx={{ mt: 1.5, p: 2, border: '1px solid', borderColor: 'divider',
                   borderRadius: 1, bgcolor: 'action.hover' }}>
          {/* Who gets seeded */}
          <Typography variant="overline" color="text.secondary">Who</Typography>
          <Stack direction="row" spacing={2} sx={{ flexWrap: 'wrap', gap: 1.5, mb: 1.5 }}>
            <Tooltip title="Comma-separated localparts (alice,bob). Blank seeds every user the tenant already has.">
              <TextField size="small" label="Users" value={users} sx={{ width: 220 }}
                         placeholder="blank = all existing users"
                         onChange={(e) => setUsers(e.target.value)}
                         inputProps={{ 'data-testid': 'seed-users' }} />
            </Tooltip>
            <Tooltip title="Prefix every generated username. A deleted Workspace address stays taken for 20 days, so reusing names fails until they age out.">
              <TextField size="small" label="Localpart prefix" value={localpartPrefix}
                         sx={{ width: 160 }}
                         onChange={(e) => setLocalpartPrefix(e.target.value)}
                         inputProps={{ 'data-testid': 'seed-prefix' }} />
            </Tooltip>
          </Stack>
          <FormGroup row sx={{ mb: 1.5 }}>
            <Tooltip title="Discover every user via the Directory API, and fail loudly with the scope to grant if it cannot.">
              <FormControlLabel control={<Switch size="small" checked={allUsers}
                onChange={(e) => setAllUsers(e.target.checked)}
                inputProps={{ 'data-testid': 'seed-all-users' } as never} />}
                label={<Typography variant="body2">All users</Typography>} />
            </Tooltip>
            <Tooltip title="Seed up to the tenant's available Workspace seats — the requested set, capped at the licences free.">
              <FormControlLabel control={<Switch size="small" checked={fitToLicenses}
                onChange={(e) => setFitToLicenses(e.target.checked)}
                inputProps={{ 'data-testid': 'seed-fit' } as never} />}
                label={<Typography variant="body2">Fit to licences</Typography>} />
            </Tooltip>
            <Tooltip title="Ignore the user list and create accounts one at a time until the tenant's licences run out.">
              <FormControlLabel control={<Switch size="small" checked={createUntilFull}
                onChange={(e) => setCreateUntilFull(e.target.checked)}
                inputProps={{ 'data-testid': 'seed-until-full' } as never} />}
                label={<Typography variant="body2">Create until full</Typography>} />
            </Tooltip>
          </FormGroup>

          <Divider sx={{ my: 1.5 }} />
          {/* How much */}
          <Typography variant="overline" color="text.secondary">How much</Typography>
          <Stack direction="row" spacing={2} sx={{ flexWrap: 'wrap', gap: 1.5, mb: 1.5 }}>
            <Tooltip title="Emails per user. Blank scales with the chosen size.">
              <TextField size="small" type="number" label="Mail / user" value={mail}
                         sx={{ width: 120 }} onChange={(e) => setMail(e.target.value)}
                         inputProps={{ 'data-testid': 'seed-mail', min: 0 }} />
            </Tooltip>
            <Tooltip title="Events per user. Blank scales with the chosen size.">
              <TextField size="small" type="number" label="Events / user" value={events}
                         sx={{ width: 120 }} onChange={(e) => setEvents(e.target.value)}
                         inputProps={{ 'data-testid': 'seed-events', min: 0 }} />
            </Tooltip>
            <Tooltip title="One oversized file per user (MB) plus the 'sent over Drive' mail linking to it.">
              <TextField size="small" type="number" label="Big file MB" value={bigFileMb}
                         sx={{ width: 120 }} onChange={(e) => setBigFileMb(e.target.value)}
                         inputProps={{ 'data-testid': 'seed-bigfile', min: 0 }} />
            </Tooltip>
            <Tooltip title="Number of Shared Drives (SEEDED-SD-*) to create — nothing else here makes them.">
              <TextField size="small" type="number" label="Shared drives" value={sharedDrives}
                         sx={{ width: 130 }} onChange={(e) => setSharedDrives(e.target.value)}
                         inputProps={{ 'data-testid': 'seed-shared-drives', min: 0 }} />
            </Tooltip>
            <Tooltip title="Parallel users. Blank sizes the pool to this machine.">
              <TextField size="small" type="number" label="Workers" value={workers}
                         sx={{ width: 100 }} onChange={(e) => setWorkers(e.target.value)}
                         inputProps={{ 'data-testid': 'seed-workers', min: 1 }} />
            </Tooltip>
          </Stack>
          <Stack direction="row" spacing={2} sx={{ flexWrap: 'wrap', gap: 1.5, mb: 1.5,
                                                   alignItems: 'center' }}>
            <Tooltip title="After seeding, add filler files until each user's total Workspace storage reaches this many GB.">
              <TextField size="small" type="number" label="Target GB / user" value={targetGb}
                         sx={{ width: 150 }} onChange={(e) => setTargetGb(e.target.value)}
                         inputProps={{ 'data-testid': 'seed-target-gb', min: 0 }} />
            </Tooltip>
            <Tooltip title="Skip all seeding; only top up storage toward the target above. Needs a target.">
              <FormControlLabel control={<Switch size="small" checked={topUpOnly}
                disabled={!targetGb.trim()}
                onChange={(e) => setTopUpOnly(e.target.checked)}
                inputProps={{ 'data-testid': 'seed-topup' } as never} />}
                label={<Typography variant="body2">Top up only</Typography>} />
            </Tooltip>
          </Stack>

          <Divider sx={{ my: 1.5 }} />
          {/* What */}
          <Typography variant="overline" color="text.secondary">What</Typography>
          <Stack direction="row" spacing={2} sx={{ flexWrap: 'wrap', gap: 1.5, mb: 1,
                                                   alignItems: 'center' }}>
            <Tooltip title="The outside address every cross-domain share, invite and mail points at.">
              <TextField size="small" label="External collaborator" value={externalEmail}
                         sx={{ width: 240 }} placeholder="you@gmail.com"
                         onChange={(e) => setExternalEmail(e.target.value)}
                         inputProps={{ 'data-testid': 'seed-external' }} />
            </Tooltip>
            <Tooltip title="Each user as if alone in a tenant of its own, like one client moved in from elsewhere: no colleague and no company-wide share anywhere, no groups, no shared drives. Outside shares stay.">
              <FormControlLabel control={<Switch size="small" checked={solo}
                onChange={(e) => setSolo(e.target.checked)}
                inputProps={{ 'data-testid': 'seed-solo' } as never} />}
                label={<Typography variant="body2">Alone in its tenant</Typography>} />
            </Tooltip>
            <Tooltip title="Files owned OUTSIDE the source org (by the target admin) shared into each user -- the shares a migration drops unless it copies external-owned files. Runs only this, not the corpus; the target must be a declared sandbox too.">
              <TextField size="small" type="number" label="Outside-owned files / user" value={externalOwned}
                         sx={{ width: 190 }} onChange={(e) => setExternalOwned(e.target.value)}
                         inputProps={{ 'data-testid': 'seed-external-owned', min: 0 }} />
            </Tooltip>
            <Tooltip title="Full awkward-corpus set on the first user, everyone, or nobody.">
              <TextField select size="small" label="Edge cases" value={edgeCases}
                         sx={{ width: 130 }} onChange={(e) => setEdgeCases(e.target.value)}
                         inputProps={{ 'data-testid': 'seed-edge' }}>
                {['first', 'all', 'none'].map((v) => <MenuItem key={v} value={v}>{v}</MenuItem>)}
              </TextField>
            </Tooltip>
          </Stack>
          <Box>
            <Typography variant="body2" color="text.secondary" sx={{ mb: 0.5 }}>
              Limit to services {limited ? '' : '(all)'}
            </Typography>
            <FormGroup row>
              {SEEDABLE_SERVICES.map((svc) => (
                <FormControlLabel key={svc}
                  control={<Checkbox size="small" checked={services[svc]}
                    onChange={(e) => setServices((s) => ({ ...s, [svc]: e.target.checked }))}
                    inputProps={{ 'data-testid': `seed-svc-${svc}` } as never} />}
                  label={<Typography variant="body2">{SERVICE_LABELS[svc] ?? svc}</Typography>} />
              ))}
            </FormGroup>
          </Box>
        </Box>
      </Collapse>

      {done && <Alert severity="success" sx={{ mt: 1 }} onClose={() => setDone(null)}>{done}</Alert>}

      <ReasonCodeDialog
        open={ask} busy={busy} error={error} destructive confirmPhrase="SEED"
        title={`Seed ${domain}`}
        description={
          <>Writes test data into <strong>{domain}</strong> at the <strong>{scale}</strong> scale
          {groups ? ', including groups and group-typed Drive shares' : ''}.
          No password needed -- uses the service account key already on file.</>
        }
        onCancel={() => { setAsk(false); setError(null) }}
        onConfirm={launch}
      />
    </Box>
  )
}

const MigratePanel: React.FC<{ domain: string; targetReady: boolean; onStarted: () => void }> =
  ({ domain, targetReady, onStarted }) => {
    const [services, setServices] = useState<Set<string>>(new Set(DEFAULT_MIGRATE_SERVICES))
    // null = dialog closed; true/false while open carries which mode was asked for.
    const [ask, setAsk] = useState<boolean | null>(null)
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState<string | null>(null)
    const [done, setDone] = useState<string | null>(null)

    const toggleService = (s: string) => setServices((prev) => {
      const next = new Set(prev)
      next.has(s) ? next.delete(s) : next.add(s)
      return next
    })

    const launch = async (reason: string) => {
      setBusy(true); setError(null)
      try {
        const r = await startMigration(reason, Array.from(services), [], ask === true)
        if (!r.ok) throw new Error(r.detail || 'could not start')
        // The server's own words, not a hardcoded "started": a full box
        // queues now and answers "queued at position 2", and claiming it
        // started would send the operator to watch
        // nothing happen.
        setDone(r.detail?.startsWith('the box is busy')
          ? r.detail
          : `${ask ? 'Dry run' : 'Migration'} started -- track its progress in Running now above.`)
        setAsk(null)
        onStarted()
      } catch (e: unknown) {
        setError((e instanceof Error ? e.message : String(e)))
      } finally {
        setBusy(false)
      }
    }

    return (
      <Box>
        <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 0.5 }}>
          <MigrateIcon fontSize="small" color="action" />
          <Typography variant="subtitle2" sx={{ fontWeight: 600 }}>Migrate</Typography>
        </Stack>
        <FormGroup row sx={{ mb: 0.5 }}>
          {MIGRATE_SERVICES.map((s) => (
            <FormControlLabel key={s}
              control={<Checkbox size="small" checked={services.has(s)} onChange={() => toggleService(s)} />}
              label={<Typography variant="body2" sx={{ textTransform: 'capitalize' }}>{s}</Typography>}
            />
          ))}
        </FormGroup>
        <Stack direction="row" spacing={1} alignItems="center" sx={{ flexWrap: 'wrap', gap: 1 }}>
          <Button size="small" startIcon={<DryRunIcon />} disabled={!services.size || !targetReady}
                  onClick={() => setAsk(true)}>
            Dry run
          </Button>
          <Button size="small" variant="contained" startIcon={<MigrateIcon />}
                  disabled={!services.size || !targetReady} onClick={() => setAsk(false)}>
            Start migration
          </Button>
          {!targetReady && (
            <Typography variant="caption" color="text.secondary">
              Target tenant isn't set up yet.
            </Typography>
          )}
        </Stack>
        {done && <Alert severity="success" sx={{ mt: 1 }} onClose={() => setDone(null)}>{done}</Alert>}

        <ReasonCodeDialog
          open={ask !== null} busy={busy} error={error}
          title={ask ? 'Start dry run' : 'Start migration'}
          description={
            <>
              {ask ? 'Logs every intended write and performs none. '
                : <>Copies real data from <strong>{domain}</strong> into the target tenant,
                  resuming any users already in progress. </>}
              Services: <strong>{Array.from(services).join(', ') || 'none selected'}</strong>.
            </>
          }
          onCancel={() => { setAsk(null); setError(null) }}
          onConfirm={launch}
        />
      </Box>
    )
  }

const SeedJobCard: React.FC<{
  job: JobStatus | null; history: JobResult | null; open: boolean; onToggle: () => void
  onStopped: () => void
}> = ({ job, history, open, onToggle, onStopped }) => {
  const running = !!job?.running
  const rc = job?.rc ?? history?.rc ?? null
  const label = running ? 'Running' : rc === 0 ? 'ok' : rc === null ? 'Unknown' : `exit ${rc}`
  const color: 'info' | 'success' | 'default' | 'error' =
    running ? 'info' : rc === 0 ? 'success' : rc === null ? 'default' : 'error'
  const lines = (running ? job?.lines : history?.lines) ?? []
  // "exit 2" on its own is a number, not a finding. seed_sandbox.py states
  // its own outcome on the way out ("PARTIAL: 200 of 201 users seeded; 1
  // failed"), and that sentence is the actual answer to why the code is
  // non-zero -- it was sitting in the transcript, below the fold, unread.
  const outcome = !running && rc !== 0
    ? [...lines].reverse().find((l) => /^\s*(PARTIAL|FAILED|ABORTED)\b/.test(l))?.trim()
    : undefined
  const [stopAsk, setStopAsk] = useState(false)
  const [stopBusy, setStopBusy] = useState(false)
  const [stopError, setStopError] = useState<string | null>(null)

  const runStop = async () => {
    setStopBusy(true); setStopError(null)
    try {
      await stopSeedJob()
      setStopAsk(false)
      onStopped()
    } catch (e: unknown) {
      setStopError((e instanceof Error ? e.message : String(e)))
    } finally {
      setStopBusy(false)
    }
  }

  return (
    <Card elevation={0} sx={{ borderRadius: 2, border: '1px solid', borderColor: 'divider' }}>
      <Box onClick={onToggle} sx={{
        display: 'flex', alignItems: 'center', gap: 1.5, p: 2, cursor: 'pointer',
        '&:hover': { bgcolor: 'action.hover' },
      }}>
        <SeedIcon color="action" fontSize="small" />
        <Box sx={{ flexGrow: 1 }}>
          <Typography variant="body1" sx={{ fontWeight: 600 }}>Seed source tenant</Typography>
          <Typography variant="caption" color="text.secondary">
            {running ? `${job?.elapsed ?? 0}s elapsed` : history
              ? `${new Date(history.finished * 1000).toLocaleString()} · ${history.elapsed}s` : 'no run yet'}
          </Typography>
          {outcome && (
            <Typography variant="caption" color="error.main" sx={{ display: 'block', fontWeight: 600 }}>
              {outcome}
            </Typography>
          )}
        </Box>
        {running && <CircularProgress size={16} />}
        {running && (
          <Button size="small" color="error" startIcon={<StopIcon />}
                  onClick={(e) => { e.stopPropagation(); setStopAsk(true) }}>
            Stop
          </Button>
        )}
        <Chip size="small" label={label} color={color}
             variant={label === 'ok' ? 'filled' : 'outlined'} />
        <ExpandIcon sx={{ transform: open ? 'rotate(180deg)' : 'none', transition: 'transform 0.15s' }} />
      </Box>
      {running && (
        <Box sx={{ px: 2, pb: open ? 0 : 2 }}>
          {typeof job?.progressPct === 'number' ? (
            <LinearProgress variant="determinate" value={job.progressPct} sx={{ height: 6, borderRadius: 3 }} />
          ) : (
            <LinearProgress sx={{ height: 6, borderRadius: 3 }} />
          )}
        </Box>
      )}

      <ReasonCodeDialog
        open={stopAsk} busy={stopBusy} error={stopError} destructive
        title="Stop seeding"
        description={
          <>Stops the seed run against the source tenant. Users and data already
          written stay -- this only stops writing more.</>
        }
        onCancel={() => { setStopAsk(false); setStopError(null) }}
        onConfirm={runStop}
      />

      <Collapse in={open}>
        <Divider />
        <CardContent sx={{ pt: 2 }}>
          {lines.length > 0 ? (
            <>
              <SeedRunDashboard lines={lines} running={running}
                                elapsedSec={job?.elapsed ?? history?.elapsed} />
              <Box component="pre" sx={{
                fontSize: 11, p: 1.5, bgcolor: 'action.hover', borderRadius: 1,
                overflowX: 'auto', maxHeight: 260, whiteSpace: 'pre-wrap', m: 0, mt: 1.5,
              }}>
                {lines.join('\n')}
              </Box>
            </>
          ) : (
            <Typography variant="body2" color="text.secondary">No output recorded.</Typography>
          )}
        </CardContent>
      </Collapse>
    </Card>
  )
}

export default Jobs
