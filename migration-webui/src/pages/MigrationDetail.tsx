import React, { useCallback, useEffect, useRef, useState } from 'react'
import { useParams, useNavigate, useSearchParams } from 'react-router-dom'
import {
  Alert, Autocomplete, Box, Button, Chip, CircularProgress, IconButton, Paper, Stack,
  Table, TableBody, TableCell, TableHead, TableRow, TextField, Typography, type TextFieldProps,
  RadioGroup,
  Radio,
  Checkbox,
  FormControlLabel,
  Collapse,
  Tab,
  Tabs,
} from '@mui/material'
import {
  Refresh as RefreshIcon, ArrowBack as BackIcon,
  ArrowForward as ArrowIcon, Update as DeltaIcon,
  Speed as MetricsIcon, HealthAndSafety as RepairIcon,
} from '@mui/icons-material'
import {
  fetchMigrationDetail, startDelta, startFinalChecks, startMigration, runRepair,
  MigrationDetail as Detail, RepairSurvey,
} from '@/api/controlPlane'
import MoveRouteProbe from '@/components/MoveRouteProbe'
import type { MailLinkScan, MailMode, TransferMode } from '@/api/controlPlane'
import SourceGuardPanel from '@/components/SourceGuardPanel'
import SigninsPanel from '@/components/SigninsPanel'
import MigrationMapPanel from '@/components/MigrationMapPanel'
import UserProfilesPanel from '@/components/UserProfilesPanel'
import ReasonCodeDialog from '@/components/ReasonCodeDialog'
import ScheduledRuns from '@/components/ScheduledRuns'
import CatchUpSchedule from '@/components/CatchUpSchedule'
import CutoverChecklist from '@/components/CutoverChecklist'
import MigrationSummary, { StopMigration, WhatIsLeft } from '@/components/MigrationSummary'
import { useMigrationView } from '@/hooks/useMigrationView'
import { SERVICE_WORDS, spokenTime } from '@/utils/formatters'
import { ownName } from '@/utils/accountLabel'
import ClientLink from '@/components/ClientLink'
import AccessPanel from '@/components/AccessPanel'
import RunsTable from '@/components/RunsTable'
import ExperimentPanel from '@/components/ExperimentPanel'
import RunReports from '@/components/RunReports'
import QuickVerification from '@/components/QuickVerification'
import OneToOneSummary from '@/components/OneToOneSummary'
import ParityGateCard from '@/components/ParityGateCard'
import RunPhasesCard from '@/components/RunPhasesCard'
import SharingPanel from '@/components/SharingPanel'
import CopySafetyCard from '@/components/CopySafetyCard'
import { itemTypeLabel } from '@/utils/itemTypeLabel'
import DmsMetrics from '@/components/DmsMetrics'
import DmsUserProgress from '@/components/DmsUserProgress'
import { workspaceUI } from '@/workspace'
import { setFullView, useFullView } from '@/components/WorkspaceContext'

/**
 * One migration in full: what moved, what failed, and why.
 *
 * Failures are grouped by cause, not listed per item. A run that fails 50
 * contacts fails them for ONE reason, and fifty identical HTTP 400s scrolled
 * down a page hides that completely -- the count and one example are what
 * anybody acts on. Affected mailboxes are named per cause because "which
 * users" is the next question every single time.
 */

/** Chat is left out of a quick run: it writes messages into spaces other people
 *  can see, which is not something to do for a sample. */
// Chat too: it honours the sample limit (one item per message), like the rest.
// Statuses whose own name misleads: these items are not lost.
const SKIP_LABEL: Record<string, string> = {
  SKIPPED_IS_DRAFT: 'drafts (copied by the drafts pass)',
  SKIPPED_NO_PERMISSION: "sharing on others' files (owner's to read)",
}

const serviceWords = (done?: string) => (done ?? '').split(',').filter(Boolean).map((k) => SERVICE_WORDS[k] ?? k).join(', ')

const QUICK_SERVICES = ['drive', 'gmail', 'calendar', 'contacts', 'tasks', 'chat']

const Stat: React.FC<{ id: string; label: string; value: number; tone?: 'error' }> =
  ({ id, label, value, tone }) => (
    <Box data-testid={`stat-${id}`}>
      <Typography sx={{ fontWeight: 700, fontSize: 22, lineHeight: 1.2,
                        fontVariantNumeric: 'tabular-nums',
                        color: tone === 'error' && value > 0
                          ? 'error.main' : 'text.primary' }}>
        {value.toLocaleString()}
      </Typography>
      <Typography variant="caption" color="text.secondary">{label}</Typography>
    </Box>
  )

const TABS = [['overview', 'Overview'], ['migrate', 'Migrate'], ['people', 'People'], ['checks', 'Checks and problems'],
  ['history', 'History and access']] as const
type TabKey = typeof TABS[number][0]
/** One tab's share of the page. Hidden, not unmounted: a half-typed choice or a running fetch survives a tab change. The
 *  current interface shows everything on one page, as before. */
const Part: React.FC<{ on: boolean; inline?: boolean; children: React.ReactNode }> = ({ on, inline, children }) =>
  workspaceUI ? <Box sx={{ display: on ? (inline ? 'contents' : 'block') : 'none' }}>{children}</Box> : <>{children}</>

export const MigrationDetail: React.FC = () => {
  const { accountId } = useParams()
  const navigate = useNavigate()
  const [d, setD] = useState<Detail | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [askDelta, setAskDelta] = useState(false)
  const [askFinal, setAskFinal] = useState(false)
  const [finalBusy, setFinalBusy] = useState(false)
  const [finalError, setFinalError] = useState<string | null>(null)
  const [deltaBusy, setDeltaBusy] = useState(false)
  /* A full pass over every user, for when the ledger has been reset and a
     delta would not do: delta asks the source what CHANGED in a window, so
     after a reset it re-copies only recent mail and events and leaves the
     rest unmigrated. There was no way to start one from here at all --
     "Start a new migration" on the list page opens the setup wizard for a
     new tenant pair, which is a different thing entirely. */
  const [askFull, setAskFull] = useState(false)
  // Source remains unchanged: link mail first, then Google's mailbox import.
  const [mailBy, setMailBy] = useState<MailMode>('split')
  const [linkScan, setLinkScan] = useState<MailLinkScan>('exhaustive')
  const [moreOpen, setMoreOpen] = useState(false)
  // Start Google's DMS on its own (api_server._start_dms); on unless switched off.
  const [dmsAuto, setDmsAuto] = useState(true)
  // '' = the server's own default (config.TRANSFER_MODES via TRANSFER_MODE) --
  // most runs never need to touch this.
  const [transferMode, setTransferMode] = useState<TransferMode | ''>('')
  const [moveAvailable, setMoveAvailable] = useState(false)
  const [confirmMove, setConfirmMove] = useState('')
  // Who to migrate: every user, or the ones chosen here. Chosen users move their mail
  // through this tool -- the DMS only starts after a whole-tenant run, so Split or DMS
  // for a few users would leave their mail undelivered (the server refuses it too).
  const [who, setWho] = useState<'all' | 'some'>('all')
  const [picked, setPicked] = useState<string[]>([])
  const [redoLinks, setRedoLinks] = useState(false)
  // ?run=full -- the Migrate button on the Migrations list -- opens the dialog here.
  const [params, setParams] = useSearchParams()
  const wantCard = params.get('run') === 'full'
  const full = useFullView()
  const tab: TabKey = TABS.find(([k]) => k === params.get('tab'))?.[0] ?? (wantCard ? 'migrate' : 'overview')
  const loaded = d !== null
  useEffect(() => {
    if (wantCard && loaded) document.getElementById('migrate-card')?.scrollIntoView?.({ behavior: 'smooth', block: 'center' })
  }, [wantCard, loaded])
  // Kept in a ref, typed into by StoredField: as page state, every keystroke re-rendered the whole page (300 user
  // rows) and one field took about a minute on l3novo (7 Dec 2026). Read only when Confirm is pressed.
  const fullOpts = useRef<Record<string, string>>({})
  const [fullBusy, setFullBusy] = useState(false)
  // Quick migrate: a small slice of each user's data, small enough to check one to
  // one. See the dialog.
  const [askQuick, setAskQuick] = useState(false)
  const [quickUsers, setQuickUsers] = useState('')
  const [quickLimit, setQuickLimit] = useState('20')
  const [quickTransfer, setQuickTransfer] = useState<TransferMode | ''>('')
  const [quickServices, setQuickServices] = useState<string[]>(QUICK_SERVICES.filter((s) => s !== 'chat'))   // Chat only when asked for
  const [quickBusy, setQuickBusy] = useState(false)
  const [quickError, setQuickError] = useState<string | null>(null)
  const [fullError, setFullError] = useState<string | null>(null)
  const [deltaError, setDeltaError] = useState<string | null>(null)
  const [deltaDays, setDeltaDays] = useState(2)
  const [deltaUsers, setDeltaUsers] = useState('')
  const [deltaCatchUp, setDeltaCatchUp] = useState(false)
  // The Simple view's one catch-up: everyone, since the last one, Google's import after it. Same question as Run delta.
  const [once, setOnce] = useState(false)
  const deltaOpts = useRef<Record<string, string>>({})
  const [started, setStarted] = useState('')
  const [repair, setRepair] = useState<RepairSurvey | null>(null)
  const [askRepair, setAskRepair] = useState(false)
  const [repairBusy, setRepairBusy] = useState(false)
  const [repairError, setRepairError] = useState<string | null>(null)

  const id = Number(accountId)
  const { view, cutover } = useMigrationView(workspaceUI && id > 0 ? id : undefined)
  const plain = workspaceUI && !full
  // The status answer names people without their domain; the calm words for each come from there.
  const words = Object.fromEntries((view?.accountList ?? []).map((a) => [a.user, a]))
  const said = Object.fromEntries((d?.users ?? []).flatMap((u) => (words[u.sourceUser.split('@')[0]] ? [[u.sourceUser, words[u.sourceUser.split('@')[0]]]] : [])))
  const mapped = d?.users?.length || d?.progress?.users || 0

  const refresh = useCallback(() => {
    if (!Number.isFinite(id)) return
    setLoading(true)
    fetchMigrationDetail(id)
      .then((r) => { setD(r); setRepair(r.repair ?? null); setError('') })
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
      .finally(() => setLoading(false))
    // The survey now rides along in the detail payload, computed in the same
    // read as the headline counters. Fetched separately it drifted -- the
    // header said 382 failures while the panel beside it said 383, because
    // the two requests landed seconds apart on a run producing failures
    // continuously. Both were right; together they read as a bug.
  }, [id])

  useEffect(() => {
    refresh()
    const t = window.setInterval(refresh, 5000)
    return () => window.clearInterval(t)
  }, [refresh])

  /** Human age of a server timestamp. Seconds matter here: the whole point
   *  is distinguishing "a moment ago" from "fifteen seconds of migration
   *  ago", which on a fast run is hundreds of items. */
  const ageOf = (iso: string) => {
    const secs = Math.max(0, Math.round((Date.now() - Date.parse(iso)) / 1000))
    if (secs < 2) return 'just now'
    if (secs < 90) return `${secs}s ago`
    return `${Math.round(secs / 60)}m ago`
  }

  const p = d?.progress

  // A failure predating the current run is a queued retry, not a live
  // problem. Unknown timestamps (ledgers written before the column existed)
  // are deliberately NOT treated as stale: guessing "old" would hide a real
  // failure, and the two errors are not symmetric.
  const isStale = (u: { statusAt?: string }) =>
    !!d?.runStartedAt && !!u.statusAt && u.statusAt < d.runStartedAt
  const staleCount = (d?.failedUsers || []).filter(isStale).length

  return (
    <Box sx={{ p: 3 }}>
      <Stack direction="row" alignItems="center" spacing={1} flexWrap={workspaceUI ? 'wrap' : undefined} useFlexGap={workspaceUI} sx={{ mb: 2 }}>
        <Button size="small" startIcon={<BackIcon />}
                onClick={() => navigate('/migrations')}
                data-testid="back">
          Migrations
        </Button>
        {workspaceUI && d && <Box>
          {ownName(view?.client, d.sourceDomain, d.targetDomain) && <Typography variant="h5" component="h1">{ownName(view?.client, d.sourceDomain, d.targetDomain)}</Typography>}
          <Typography {...(ownName(view?.client, d.sourceDomain, d.targetDomain) ? { variant: 'body2', color: 'text.secondary' } : { variant: 'h5', component: 'h1' })}>
            {d.sourceDomain || 'Old Workspace'} to {d.targetDomain || 'new Workspace'}</Typography>
        </Box>}
        {loading && <CircularProgress size={16} />}
        <Box sx={{ flex: 1 }} />
        <Part inline on={tab === 'migrate' && full}>
        <TextField size="small" type="number" label="days"
                   value={deltaDays} sx={{ width: 90 }}
                   onChange={(e) => setDeltaDays(Math.max(1, Number(e.target.value) || 1))}
                   inputProps={{ 'data-testid': 'delta-days', min: 1, max: 90 }} />
        <TextField size="small" label="only these users"
                   value={deltaUsers} sx={{ width: 260 }}
                   placeholder="blank = every user"
                   onChange={(e) => setDeltaUsers(e.target.value)}
                   inputProps={{ 'data-testid': 'delta-users' }} />
        <FormControlLabel
          control={<Checkbox size="small" checked={deltaCatchUp} onChange={(e) => setDeltaCatchUp(e.target.checked)}
                             inputProps={{ 'aria-label': 'then Google import' }} data-testid="delta-catch-up" />}
          label="then Google's import"
          title="After the delta, start Google's import for the mail it left to it; the import's count check copies a small gap" />
        <Button size="small" startIcon={<MetricsIcon />}
                data-testid="open-metrics"
                onClick={() => navigate(`/migrations/${id}/metrics`)}>
          Performance
        </Button>
        <Button size="small" variant="outlined" startIcon={<DeltaIcon />}
                data-testid="run-delta"
                disabled={d?.running || deltaBusy}
                onClick={() => { setOnce(false); setAskDelta(true) }}>
          {d?.running ? 'migration running' : 'Run delta'}
        </Button>
        <Button size="small" variant="outlined"
                data-testid="run-final-checks"
                disabled={d?.running || finalBusy}
                onClick={() => setAskFinal(true)}>
          Final checks
        </Button>
        <Button size="small" variant="outlined"
                data-testid="run-quick"
                disabled={d?.running || quickBusy}
                onClick={() => {
                  // Offer the first few users, so a click is a small run by default.
                  if (!quickUsers) setQuickUsers((d?.users ?? []).slice(0, 3).map((u) => u.sourceUser).join(', '))
                  setAskQuick(true)
                }}>
          Quick migrate
        </Button>
        <Button size="small" variant="outlined" color="warning"
                data-testid="run-full"
                disabled={(d?.writing ?? d?.running) || fullBusy}
                onClick={() => setAskFull(true)}>
          {(d?.writing ?? d?.running) ? 'migration running' : 'Run full migration'}
        </Button>
        </Part>
        {workspaceUI && d && <StopMigration pids={(d.activeJobs ?? []).flatMap((j) => (j.pid ? [j.pid] : []))} onStopped={refresh} />}
        <IconButton size="small" onClick={refresh} aria-label="refresh">
          <RefreshIcon fontSize="small" />
        </IconButton>
      </Stack>

      {started && (
        <Alert severity="success" sx={{ mb: 2 }} data-testid="delta-started">
          {started}
        </Alert>
      )}
      {error && <Alert severity="error" sx={{ mb: 2 }}>{error}</Alert>}
      {d?.error && <Alert severity="warning" sx={{ mb: 2 }}>{d.error}</Alert>}

      {workspaceUI && (
        <Tabs value={tab} variant="scrollable" aria-label="Migration sections" sx={{ mb: 3, borderBottom: 1, borderColor: 'divider' }}
              onChange={(_, v) => setParams((p) => { p.set('tab', v); p.delete('run'); return p }, { replace: true })}>
          {TABS.map(([k, label]) => <Tab key={k} value={k} label={label} />)}
        </Tabs>
      )}

      {/* Outside the `d &&` block on purpose: the saved reports are the answer
          to "how did it go" and must not depend on the live detail loading. */}
          <Part on={tab === 'checks' && full}>
      {Number.isFinite(id) && id > 0 && <RunReports accountId={id} />}
          </Part>
          {/* Every run this client had and what Bitport still has there. Mounted only when opened: the table keeps asking. */}
          <Part on={tab === 'history'}>
      {tab === 'history' && id > 0 && <><AccessPanel accountId={id} /><RunsTable accountId={id} /></>}
          </Part>

      {d && (
        <>
          <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 2 }}>
            {!workspaceUI && <>
            <Typography variant="h5" sx={{ fontWeight: 700 }}>
              {d.sourceDomain || '—'}
            </Typography>
            <ArrowIcon color="disabled" />
            <Typography variant="h5" sx={{ fontWeight: 700 }}>
              {d.targetDomain || '—'}
            </Typography>
            </>}
            {!plain && <Chip size="small" label={d.running ? 'running' : 'idle'}
                  color={d.running ? 'primary' : 'default'}
                  variant={d.running ? 'filled' : 'outlined'} />}
            {/* These numbers are served from a short server-side cache. On a
                run moving tens of items a second that is a visible gap
                against the ledger, and unlabelled it reads as the counters
                being stuck. */}
            {d.asOf && !plain && (
              <Typography variant="caption" color="text.secondary"
                          data-testid="as-of">
                counted {ageOf(d.asOf)}
              </Typography>
            )}
            {!plain && <Button size="small" onClick={() => navigate(`/one-to-one?account=${accountId}`)}
                    data-testid="open-one-to-one">
              One-to-one check
            </Button>}
          </Stack>

          {/* Who to migrate, on the page rather than inside a dialog: the choice is the
              first thing anyone migrating a few users needs, and ?run=full (the Migrate...
              button on the Migrations list) lands here, highlighted. */}
          <Part on={tab === 'overview'}>
          {workspaceUI && view && <Box sx={{ mb: 4 }}>
            <Typography sx={{ mb: 3, maxWidth: '70ch' }}>{view.headline.text}</Typography>
            <MigrationSummary view={view} cutover={cutover} id={id} />
          </Box>}
          </Part>
          <Part on={tab === 'people'}>
          {id > 0 && <SigninsPanel accountId={id} />}
          </Part>
          <Part on={tab === 'people' && full}>
          {id > 0 && <MigrationMapPanel accountId={id} />}
          </Part>
          <Part on={tab === 'checks' && full}>
          <SourceGuardPanel accountId={Number(accountId) || undefined} sourceDomain={d.sourceDomain} />
          </Part>
          <Part on={tab === 'people' && full}>
          <UserProfilesPanel accountId={id} busy={d.writing ?? d.running} />
          </Part>
          <Part on={tab === 'checks' && !full}>
          {workspaceUI && view && <Box sx={{ mb: 4 }}><WhatIsLeft view={view} id={id} onStarted={refresh} /></Box>}
          </Part>

          <Part on={tab === 'migrate'}>
          <Paper variant="outlined" id="migrate-card" data-testid="migrate-card"
                 data-highlighted={wantCard ? 'true' : 'false'}
                 sx={{ p: 2, mb: 2, borderColor: wantCard ? 'primary.main' : undefined,
                       borderWidth: wantCard ? 2 : 1 }}>
            <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 1 }}>
              <Typography variant="subtitle1" sx={{ fontWeight: 700, flexGrow: 1 }}>Migrate people</Typography>
              <Button variant="contained" size="small" data-testid="migrate-start"
                      disabled={(d.writing ?? d.running) || (who === 'some' && picked.length === 0)
                        || mapped === 0}
                      onClick={() => {
                        // Chosen users get no DMS afterwards, so split would leave their
                        // mail waiting: this tool moves all of it unless changed below.
                        if (who === 'some') setMailBy('engine')
                        setMoreOpen(false); setAskFull(true)
                      }}>
                {(d.writing ?? d.running) ? 'migration running'
                  : who === 'some'
                    ? `Migrate ${picked.length} chosen ${picked.length === 1 ? 'person' : 'people'}…`
                    : `Migrate all ${mapped.toLocaleString()} people…`}
              </Button>
            </Stack>
              {!(d.writing ?? d.running) && mapped === 0 ? (
                <Alert severity="warning" data-testid="no-users-mapped"
                       action={<Button size="small" onClick={() => navigate(`/${full ? 'wizard' : 'start'}?account=${accountId}`)}>Open the setup</Button>}>
                  Bitport does not know yet who to migrate for this client. Finish the setup first: it finds everyone.
                </Alert>
              ) : (
              <Box data-testid="who">
                <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 0.5 }}>
                  Who to migrate?
                </Typography>
                <RadioGroup value={who} onChange={(e) => {
                  const v = e.target.value as 'all' | 'some'
                  setWho(v)
                  if (v === 'some') setMailBy('engine')
                }}>
                  <FormControlLabel value="all" control={<Radio size="small" />} data-testid="who-all"
                    label={<Typography variant="body2"><strong>All {mapped.toLocaleString()} people</strong>. Anyone already finished is skipped.</Typography>} />
                  <FormControlLabel value="some" control={<Radio size="small" />} data-testid="who-some"
                    label={<Typography variant="body2"><strong>Only the people I choose</strong></Typography>} />
                </RadioGroup>
                {who === 'some' && (() => {
                  const all = d?.users ?? []
                  const status = Object.fromEntries(all.map((u) => [u.sourceUser, u.status]))
                  const failed = all.filter((u) => u.status === 'FAILED' || u.status === 'BLOCKED').map((u) => u.sourceUser)
                  const notDone = all.filter((u) => u.status !== 'DONE').map((u) => u.sourceUser)
                  const add = (us: string[]) => setPicked((p) => Array.from(new Set([...p, ...us])))
                  return (
                    <Box sx={{ pl: 4 }}>
                      <Autocomplete multiple size="small" disableCloseOnSelect filterSelectedOptions
                        options={all.map((u) => u.sourceUser)} value={picked}
                        onChange={(_, v) => setPicked(v)}
                        renderOption={(props, option) => (
                          <li {...props} key={option}>
                            <Typography variant="body2" sx={{ flexGrow: 1 }}>{option}</Typography>
                            <Chip size="small" variant="outlined" label={(status[option] || '').toLowerCase()} />
                          </li>
                        )}
                        renderInput={(p) => (
                          <TextField {...p} label={`People: ${picked.length} chosen`} placeholder="Type a name or address"
                                     inputProps={{ ...p.inputProps, 'data-testid': 'run-full-users' }} />
                        )} />
                      <Stack direction="row" spacing={1} sx={{ mt: 0.5 }}>
                        {failed.length > 0 && (
                          <Button size="small" data-testid="pick-failed" onClick={() => add(failed)}>
                            Add the {failed.length} failed
                          </Button>
                        )}
                        {notDone.length > 0 && (
                          <Button size="small" data-testid="pick-not-done" onClick={() => add(notDone)}>
                            Add the {notDone.length} not finished
                          </Button>
                        )}
                        {picked.length > 0 && (
                          <Button size="small" onClick={() => setPicked([])}>Clear</Button>
                        )}
                      </Stack>
                      <Box sx={{ display: plain ? 'none' : undefined }}>
                      <FormControlLabel data-testid="redo-links"
                        control={<Checkbox size="small" checked={redoLinks}
                                           onChange={(e) => setRedoLinks(e.target.checked)} />}
                        label={<Typography variant="body2">
                          Also repair Drive links in their mail and events already copied
                        </Typography>} />
                      <Typography variant="caption" color="text.secondary" sx={{ display: 'block' }}>
                        For mail and events that went in before the user&apos;s Drive did. A
                        email still naming a source file is put back with the link
                        repointed (the old copy goes to the trash); an event is edited in place, its links and any calendar it lists as a guest.
                      </Typography>
                      <Typography variant="caption" color="text.secondary" sx={{ display: 'block' }}>
                        Their mail goes through this tool unless you choose otherwise below:
                        Google&apos;s Data Migration Service only starts on its own after a
                        whole-tenant migration.
                      </Typography>
                      </Box>
                    </Box>
                  )
                })()}
              </Box>
              )}
          </Paper>

          </Part>
          <Part on={tab === 'overview'}>
          {/* Before a domain switch what to prepare, after it what is left (cutover.py). Hides itself until something migrated. */}
          {Number.isFinite(id) && id > 0 && <CutoverChecklist accountId={id} />}

          </Part>
          <Part on={tab === 'checks' && full}>
          {/* What the last quick migration found when it checked its own work. Fetched
              again when a run starts or ends. */}
          <QuickVerification accountId={Number(accountId)} refreshKey={d.running} />

          {/* Every user's own one-to-one verdict, rolled up -- distinct from the quick
              migration's single self-check above: this fills in continuously as each
              user's migration finishes. Hides itself until there is something to say. */}
          </Part>
          <Part on={tab === 'overview' && full}>
          <RunPhasesCard accountId={Number(accountId)} />
          </Part>
          <Part on={tab === 'checks' && full}>
          <ParityGateCard accountId={Number(accountId)} />
          <OneToOneSummary accountId={Number(accountId)} />
          {Number.isFinite(id) && id > 0 && <SharingPanel accountId={id} />}

          <CopySafetyCard accountId={Number(accountId)} users={(d?.users ?? []).map((u) => u.sourceUser)} />

          </Part>
          <Part on={tab === 'migrate'}>
          <ScheduledRuns key={started} accountId={Number(accountId)} />
          {Number.isFinite(id) && id > 0 && <CatchUpSchedule accountId={id} onOnce={() => { setOnce(true); setAskDelta(true) }} />}
          </Part>
          <Part on={tab === 'overview'}>
          {Number.isFinite(id) && id > 0 && <ClientLink accountId={id} />}
          </Part>
          {workspaceUI && tab === 'migrate' && !full && <Button onClick={() => setFullView(true)}>Show more ways to run</Button>}
          <Part on={tab === 'migrate' && full}>
          <ExperimentPanel accountId={Number(accountId)} />
          </Part>
          <Part on={tab === 'overview' && full}>
          {p && (
            <Paper variant="outlined" sx={{ p: 2, mb: 3 }}>
              <Stack direction="row" spacing={4} sx={{ flexWrap: 'wrap', gap: 2 }}>
                <Stat id="users" label="users" value={p.users} />
                <Stat id="done" label="done" value={p.done} />
                <Stat id="running" label="running" value={p.running} />
                <Stat id="pending" label="pending" value={p.pending} />
                <Stat id="failed" label="users failed" value={p.failed} tone="error" />
                <Stat id="blocked" label="blocked" value={p.blocked ?? 0} />
                <Stat id="items" label="items migrated" value={p.items} />
                <Stat id="itemsskipped" label="items skipped"
                      value={p.itemsSkipped ?? 0} />
                {/* Its own figure, never folded into "skipped": a skip is a
                    decision, this is mail the target does not have yet. */}
                {p.mailWithLinks !== undefined && (
                  <Stat id="mailwithlinks" label="mail with Drive links (rewritten)"
                        value={p.mailWithLinks} />
                )}
                {(p.itemsDeferred ?? 0) > 0 && (
                  <Stat id="itemsdeferred" label="mail awaiting DMS"
                        value={p.itemsDeferred ?? 0} tone="error" />
                )}
                {p.mailDelivered !== undefined && (
                  <Stat id="maildelivered" label="mail delivered by DMS" value={p.mailDelivered} />
                )}
                <Stat id="itemsfailed" label="items failed" value={p.itemsFailed}
                      tone="error" />
              </Stack>
            </Paper>
          )}

          {/* Status is per user, not per service: once the Drive pass is over
              every user reads "done" while mail has not started. Say which pass
              the counts above belong to rather than let 300 of 300 mislead. */}
          {d.run && (
            <Alert severity="info" sx={{ mb: 2 }} data-testid="run-pass">
              <strong>Pass {d.run.pass} of {d.run.of}</strong> ({d.run.services.join(', ')}).
              Users shown as done have finished the earlier passes, not this one.
            </Alert>
          )}
          {(p?.itemsDeferred ?? 0) > 0 && (
            <Alert severity="warning" sx={{ mb: 2 }} data-testid="awaiting-dms"
                   action={
                     <Button color="inherit" size="small" data-testid="to-services"
                             onClick={() => navigate('/services')}>
                       Other services
                     </Button>}>
              <strong>{(p?.itemsDeferred ?? 0).toLocaleString()} email(s) are waiting
              for Google&apos;s Data Migration Service</strong> and are not on the target yet.
              Start it <em>after</em> this run has finished — before, and it moves
              link-bearing mail without rewriting its links. A tally counts this mail as
              still owed, so mail parity stays short until the DMS has delivered it.
            </Alert>
          )}
          {(p?.itemsDeferred ?? 0) > 0 && <DmsMetrics accountId={Number(accountId) || undefined} />}
          {(p?.itemsDeferred ?? 0) > 0 && <DmsUserProgress accountId={Number(accountId) || undefined} />}

          {/* Pressing Run delta changed nothing visible: it moves the same
              counters a finished migration already left on screen, and the
              first press finished in one second. Name the job and age it. */}
          {!!d.activeJobs?.length && (
            <Alert severity="info" sx={{ mb: 2 }} data-testid="active-job">
              {d.activeJobs.map(j => (
                <div key={`${j.jobName}-${j.pid ?? 0}`}>
                  <strong>{j.jobName === 'delta' ? 'Delta pass' : j.jobName}</strong>
                  {' '}running
                  {j.startedAt ? ` — started ${ageOf(j.startedAt)}` : ''}
                  {j.pid ? ` (pid ${j.pid})` : ''}
                  {/* This run's own numbers. The cumulative counters move by
                      a rounding error on a delta, so a run that was working
                      read exactly like one that was not. */}
                  {d.sinceRun && (
                    <span data-testid="since-run">
                      {' · '}{d.sinceRun.moved.toLocaleString()} moved
                      {d.sinceRun.skipped > 0 &&
                        ` · ${d.sinceRun.skipped.toLocaleString()} unchanged`}
                      {d.sinceRun.failed > 0 &&
                        ` · ${d.sinceRun.failed.toLocaleString()} failed`}
                      {' this run'}
                    </span>
                  )}
                </div>
              ))}
            </Alert>
          )}

          {/* The headline counters go still for hours: a user flips to DONE
              only when every service finishes, so 24 large mailboxes all
              mid-flight means done/running/pending never move while
              hundreds of thousands of items do. Watching that, the only
              honest conclusion is that the tool is stuck. */}
          {!!d.runningUsers?.length && (
            <Paper variant="outlined" sx={{ p: 2, mb: 3 }}
                   data-testid="running-users">
              <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 1 }}>
                In flight now ({d.runningUsers.length})
              </Typography>
              <Box sx={{ overflowX: 'auto' }}>
                <Table size="small">
                  <TableHead>
                    <TableRow>
                      <TableCell>User</TableCell>
                      <TableCell align="right">Items this run</TableCell>
                      <TableCell>Working on</TableCell>
                      <TableCell align="right">Last wrote</TableCell>
                      <TableCell align="right">Running for</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {d.runningUsers.map(u => (
                      <TableRow key={u.sourceUser}
                                data-testid={`running-${u.sourceUser}`}>
                        <TableCell>{u.sourceUser.split('@')[0]}</TableCell>
                        <TableCell align="right"
                                   sx={{ fontVariantNumeric: 'tabular-nums' }}>
                          {u.items.toLocaleString()}
                        </TableCell>
                        <TableCell>{u.lastType}</TableCell>
                        <TableCell align="right">{ageOf(u.lastAt)}</TableCell>
                        <TableCell align="right">{ageOf(u.startedAt)}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </Box>
            </Paper>
          )}

          </Part>
          <Part on={tab === 'checks' && full}>
          {/* Repair also puts back modified times a copy did not keep -- drift no
              failure row records -- so it stays reachable with nothing failed. */}
          {repair && repair.total === 0 && (
            <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 3 }}
                   data-testid="repair-no-failures">
              <Typography variant="body2" color="text.secondary" sx={{ flex: 1 }}>
                No failures recorded. Repair still checks every copied Drive item and
                puts back any modified time that did not carry across.
              </Typography>
              <Button size="small" variant="outlined" startIcon={<RepairIcon />}
                      data-testid="run-repair" disabled={repairBusy || d.running}
                      onClick={() => setAskRepair(true)}>
                {d.running ? 'runs when the migration finishes' : 'Repair'}
              </Button>
            </Stack>
          )}
          {repair && repair.total > 0 && (
            <Paper variant="outlined" sx={{ p: 2, mb: 3 }}
                   data-testid="repair-panel">
              <Stack direction="row" alignItems="center" spacing={1}
                     sx={{ mb: 1 }}>
                <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>
                  What the {repair.total.toLocaleString()} failures are
                </Typography>
                <Box sx={{ flex: 1 }} />
                <Button size="small" variant="outlined" startIcon={<RepairIcon />}
                        data-testid="run-repair" disabled={repairBusy || d.running}
                        onClick={() => setAskRepair(true)}>
                  {d.running ? 'runs when the migration finishes' : 'Repair'}
                </Button>
              </Stack>
              {/* A total is not a diagnosis. Live, 119,600 failures were one
                  live bug and two families describing states that had since
                  stopped being true -- about six times the number that
                  actually needed anybody. */}
              {/* Repair is backgrounded and used to report nothing at all:
                  the button returned instantly, the totals beside it stayed
                  put because they are counted from the ledger it is still
                  writing, and there was no way to tell a run in progress
                  from a run that did nothing. */}
              {repair.lastRun && (
                <Alert data-testid="repair-last-run" sx={{ mb: 1.5 }}
                       severity={repair.lastRun.error ? 'error'
                                 : repair.lastRun.running ? 'info' : 'success'}>
                  {repair.lastRun.running
                    ? `Repair is running, started ${ageOf(repair.lastRun.startedAt)}. The counts below are from before it finishes.`
                    : repair.lastRun.error
                      ? `The last repair stopped: ${repair.lastRun.error}`
                      : `Last repair ${ageOf(repair.lastRun.finishedAt || repair.lastRun.startedAt)}: ${repair.lastRun.summary || 'nothing needed fixing'}`}
                </Alert>
              )}
              {!!repair.brokenFolders?.folders && (
                <Alert severity="warning" sx={{ mb: 1.5 }}
                       data-testid="broken-folders">
                  {/* "inside it" refers to the FOLDER, so it agrees with the
                      folder count -- keying it off the file count produced
                      "1 folder share failed, and 60 files inside them". */}
                  <strong>{repair.brokenFolders.folders.toLocaleString()} folder
                  share{repair.brokenFolders.folders === 1 ? '' : 's'} failed</strong>,
                  and{' '}
                  {repair.brokenFolders.files_behind.toLocaleString()} file
                  {repair.brokenFolders.files_behind === 1 ? '' : 's'} inside
                  {repair.brokenFolders.folders === 1 ? ' it rely' : ' them rely'}
                  {' '}on that share for access. Repair fixes folders first,
                  because one folder can restore hundreds of files at once.
                </Alert>
              )}
              <Stack spacing={1}>
                {repair.families.map((f) => (
                  <Stack key={f.key} direction="row" spacing={1}
                         alignItems="baseline"
                         data-testid={`repair-${f.key}`}>
                    <Typography sx={{ fontWeight: 700, minWidth: 84,
                                      textAlign: 'right',
                                      fontVariantNumeric: 'tabular-nums' }}>
                      {f.count.toLocaleString()}
                    </Typography>
                    <Typography variant="body2" title={f.cause}>{f.label}</Typography>
                    <Chip size="small" variant="outlined" label={f.fix}
                          color={f.auto === true ? 'success' : f.auto === false ? 'warning' : 'default'} />
                    {!!f.fixed && (
                      <Typography variant="caption" color="success.main" data-testid={`repair-fixed-${f.key}`}>
                        {f.fixed.toLocaleString()} fixed
                      </Typography>
                    )}
                  </Stack>
                ))}
                {repair.unclassified > 0 && (
                  <Stack direction="row" spacing={1} alignItems="baseline"
                         data-testid="repair-unclassified">
                    <Typography sx={{ fontWeight: 700, minWidth: 84,
                                      textAlign: 'right',
                                      fontVariantNumeric: 'tabular-nums' }}>
                      {repair.unclassified.toLocaleString()}
                    </Typography>
                    <Typography variant="body2" color="text.secondary">
                      not a known kind yet — read and given a fix after this run
                    </Typography>
                  </Stack>
                )}
              </Stack>
            </Paper>
          )}

          {d.skipped && d.skipped.length > 0 && (
            <Paper variant="outlined" sx={{ p: 2, mb: 3 }}
                   data-testid="skipped-panel">
              <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 1 }}>
                What was deliberately skipped
              </Typography>
              {/* Separate from failures on purpose. A skip is a decision the
                  tool made -- a draft it will not insert, a doc past the
                  export ceiling, a grant it resolved as no longer failing --
                  and folding them into the failure count is how a clean run
                  teaches people to ignore red. */}
              <Stack direction="row" spacing={1} sx={{ flexWrap: 'wrap', gap: 0.5 }}>
                {d.skipped.map((s) => (
                  <Chip key={s.status} size="small" variant="outlined"
                        data-testid={`skip-${s.status}`}
                        label={`${SKIP_LABEL[s.status] ?? (s.status.replace(/^SKIPPED_?/, '').toLowerCase()
                          .replace(/_/g, ' ') || 'skipped')} · ${s.count.toLocaleString()}`} />
                ))}
              </Stack>
            </Paper>
          )}

          </Part>
          <Part on={tab === 'checks'}>
          {(() => {
            const t = d.handWork?.totals
            const found = !!t && (t.site + t.map + (t.earth ?? 0) + t.jam + t.form + t.oversized) > 0
            if (!found && !d.relink?.length) return null
            const how: [keyof NonNullable<typeof t>, string, string][] = [
              ['site', 'Google Sites', 'no API can copy or export a Site (Drive gives its text only). Rebuild it on the target, or have the source admin share it with the target user so they can use Duplicate site.'],
              ['map', 'My Maps', 'no API at all. On the source: ⋮ → Export to KML/KMZ; on the target: My Maps → Create map → Import.'],
              ['earth', 'Google Earth projects', 'Google offers no way to migrate one. In the old account, on Google Earth\'s home screen: ⋮ → Export as KML file. In the new account: New → Import file.'],
              ['jam', 'Jamboards', 'Jamboard is discontinued: export each to PDF while it still opens.'],
              ['form', 'Forms', 'migrated with their questions; the answers are in the linked Sheet. Bitport links the new form to it when it keeps an admin sign-in for the new Workspace. Otherwise link it by hand: it is listed below once migrated.'],
              ['oversized', 'Docs past the 10 MB export limit', 'migrated as they are. Nothing to do unless one is listed as failed.'],
            ]
            return (
              <Paper variant="outlined" sx={{ p: 2, mb: 3 }} data-testid="hand-work">
                <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>Only a person can do these</Typography>
                {found && t && (
                  <>
                    <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
                      Found by the source scan of {d.handWork!.scanned.toLocaleString()} user(s), before migrating:
                    </Typography>
                    {how.filter(([k]) => (t[k] ?? 0) > 0).map(([k, label, what]) => (
                      <Typography key={k} variant="body2" sx={{ ml: 1, mb: 0.5 }} data-testid={`hand-${k}`}>
                        <strong>{label}: {t[k]!.toLocaleString()}</strong> — {what}
                      </Typography>
                    ))}
                  </>
                )}
                {!!d.relink?.length && (
                  <Box sx={{ mt: 1.5 }} data-testid="relink">
                    <Typography variant="body2" sx={{ fontWeight: 600 }}>
                      Relink each form to its responses Sheet: open the form → Responses → Link to Sheets → Select existing spreadsheet.
                      The next check sees the link and takes the form off this list.
                    </Typography>
                    {d.relink.map((r) => (
                      <Typography key={r.formTargetId || r.formName} variant="body2" sx={{ ml: 1 }}>
                        <a href={`https://docs.google.com/forms/d/${r.formTargetId}/edit`} target="_blank" rel="noreferrer">
                          {r.formName || r.formTargetId}</a>
                        {' → '}
                        {r.sheetTargetId
                          ? <a href={`https://docs.google.com/spreadsheets/d/${r.sheetTargetId}/edit`} target="_blank" rel="noreferrer">
                              {r.sheetName || r.sheetTargetId}</a>
                          : <>its Sheet was not migrated (owned by someone else?)</>}
                        {' '}— {r.user}
                      </Typography>
                    ))}
                  </Box>
                )}
              </Paper>
            )
          })()}

          {!!d.uncopyable?.length && (
            <Paper variant="outlined" sx={{ p: 2, mb: 3, borderColor: 'warning.main' }}
                   data-testid="uncopyable-panel">
              <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>
                A person has to look at these
                ({(d.uncopyableCount ?? d.uncopyable.length).toLocaleString()})
              </Typography>
              <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
                Google offers no way to migrate a Site, a My Map, a Google Earth project or a Jamboard, so someone brings
                it to the new Workspace by hand. Also listed: a file that nobody may download or copy, by its
                owner&apos;s choice or a rule of the old Workspace, which the next catch-up migrates once that is allowed;
                a file too big for Google to hand over today, which the next run tries again;
                a file edited in both Workspaces since it was migrated; and a file with new comments that Google might
                send to somebody outside by email. Each link opens it in the old Workspace.
              </Typography>
              {d.uncopyable.map((u) => (
                <Typography key={`${u.user}-${u.sourceId}`} variant="body2" sx={{ ml: 1 }}>
                  <a href={`https://drive.google.com/open?id=${u.sourceId}`} target="_blank" rel="noreferrer">
                    {u.name || u.sourceId}</a>
                  {' '}— {u.user}{u.reason ? ` — ${u.reason.split('.')[0]}` : ''}
                </Typography>
              ))}
            </Paper>
          )}

          </Part>
          <Part on={tab === 'overview' && full}>
          <Paper variant="outlined" sx={{ p: 2, mb: 3 }}>
            <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 1 }}>
              What was migrated
            </Typography>
            {d.items.length === 0 ? (
              <Typography variant="body2" color="text.secondary"
                          data-testid="nothing-moved">
                Nothing migrated yet for this pair.
              </Typography>
            ) : (
              <Stack direction="row" spacing={1} sx={{ flexWrap: 'wrap', gap: 0.5 }}>
                {d.items.map((it) => (
                  <Chip key={it.type} size="small" variant="outlined"
                        data-testid={`item-${it.type}`}
                        label={`${itemTypeLabel(it.type)} · ${it.count.toLocaleString()}`} />
                ))}
              </Stack>
            )}
            {d.moves && (
              <Typography variant="body2" sx={{ mt: 1 }} data-testid="moves">
                Moved, not copied: <strong>{d.moves.moved.toLocaleString()}</strong>{' '}
                file{d.moves.moved === 1 ? '' : 's'} left {d.sourceDomain || 'the source'} for{' '}
                {d.targetDomain || 'the target'}
                {d.moves.waiting > 0 && (
                  <Box component="span" sx={{ color: 'warning.main' }}>
                    {' '}· {d.moves.waiting.toLocaleString()} out of the source, not yet in place —
                    the next run finishes {d.moves.waiting === 1 ? 'it' : 'them'}
                  </Box>
                )}
                {d.moves.movedBack > 0 && <> · {d.moves.movedBack.toLocaleString()} moved back</>}
              </Typography>
            )}
          </Paper>

          </Part>
          <Part on={tab === 'checks' && full}>
          {d.failedUsers.length > 0 && (
            <Paper variant="outlined" sx={{ p: 2, mb: 3 }}
                   data-testid="failed-users">
              <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 1 }}>
                People not migrated ({d.failedUsers.length})
              </Typography>
              {/* A failure recorded before this run started is not a
                  current failure -- it is a queued retry. Rendering the two
                  identically showed 160 users as broken, with 18-hour-old
                  "invalid_grant" text against target accounts that had since
                  been recreated, while the run retrying them was healthy. */}
              {staleCount > 0 && (
                <Alert severity="info" sx={{ mb: 1.5 }} data-testid="stale-note">
                  {staleCount} of these failed in an earlier run and are
                  queued to be retried by the one in progress. They are
                  marked <strong>earlier run</strong> below.
                </Alert>
              )}
              {/* "blocked" and "failed" need opposite responses -- one is
                  waited on, the other investigated. Labelling them the same
                  trains people to skim a list meant to demand attention. */}
              <Stack spacing={1.5}>
                {d.failedUsers.map((u) => (
                  <Box key={u.sourceUser} data-testid={`faileduser-${u.sourceUser}`}>
                    <Stack direction="row" spacing={1} alignItems="center">
                      <Typography variant="body2" sx={{ fontWeight: 600 }}>
                        {u.sourceUser}
                      </Typography>
                      <Chip size="small"
                            color={u.status === 'BLOCKED' ? 'warning' : 'error'}
                            variant={u.status === 'BLOCKED' || isStale(u)
                              ? 'outlined' : 'filled'}
                            label={u.status === 'BLOCKED'
                              ? 'blocked — waiting on you' : 'failed'} />
                      {isStale(u) && (
                        <Chip size="small" variant="outlined" color="info"
                              data-testid={`stale-${u.sourceUser}`}
                              label="earlier run — queued for retry" />
                      )}
                    </Stack>
                    <Typography variant="caption" color="text.secondary"
                                sx={{ whiteSpace: 'pre-wrap' }}>
                      {u.detail || 'no detail recorded'}
                    </Typography>
                  </Box>
                ))}
              </Stack>
            </Paper>
          )}

          </Part>
          <Part on={tab === 'people'}>
          <Paper variant="outlined" sx={{ p: 2, mb: 3 }} data-testid="users-table">
            <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 1 }}>
              People ({d.users.length.toLocaleString()})
            </Typography>
            <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>Open a person to see their files, email and what is left.</Typography>
            {/* Failures first. A 200-row table sorted alphabetically buries
                the two rows anybody opened this page to find. */}
            <Box sx={{ maxHeight: 420, overflowY: 'auto' }}>
              <Table size="small" stickyHeader>
                <TableHead>
                  <TableRow>
                    <TableCell>Person</TableCell>
                    <TableCell>New address</TableCell>
                    <TableCell>State</TableCell>
                    <TableCell>Migrated so far</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {/* Clickable. UserDetail -- the per-service breakdown with
                      real item counts -- had no entry point at all: /users is
                      deliberately out of the nav (per-user state only means
                      something against a tenant pair, so a top-level page had
                      to guess which migration you meant), and nothing here
                      linked to it. The richest per-user view in the app was
                      reachable only by typing the URL. */}
                  {d.users.map((u) => (
                    <TableRow key={u.sourceUser} hover
                              onClick={() => navigate(`/users/${u.sourceUser}`)}
                              sx={{ cursor: 'pointer' }}
                              data-testid={`user-${u.sourceUser}`}>
                      <TableCell>{u.sourceUser}</TableCell>
                      <TableCell>{u.targetUser}</TableCell>
                      <TableCell>
                        <Chip size="small"
                              variant={u.status === 'DONE' ? 'outlined' : 'filled'}
                              color={u.status === 'DONE' ? 'success'
                                     : u.status === 'FAILED' ? 'error'
                                     : u.status === 'RUNNING' ? 'primary' : 'default'}
                              label={said[u.sourceUser]?.status ?? u.status.toLowerCase()} />
                        {(said[u.sourceUser]?.note || said[u.sourceUser]?.checkNote) && <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5, maxWidth: '48ch' }}>
                          {said[u.sourceUser].note || said[u.sourceUser].checkNote}</Typography>}
                      </TableCell>
                      <TableCell>{serviceWords(u.services) || '—'}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </Box>
          </Paper>

          </Part>
          <Part on={tab === 'checks' && full}>
          <Paper variant="outlined" sx={{ p: 2 }}>
            <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 1 }}>
              Errors, grouped by cause
            </Typography>
            {d.failures.length === 0 ? (
              <Typography variant="body2" color="text.secondary"
                          data-testid="no-failures">
                No failures recorded.
              </Typography>
            ) : (
              <Box sx={{ overflowX: 'auto' }}>
                <Table size="small">
                  <TableHead>
                    <TableRow>
                      <TableCell>count</TableCell>
                      <TableCell>type</TableCell>
                      <TableCell>cause</TableCell>
                      <TableCell>affected users</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {d.failures.map((f, i) => (
                      <TableRow key={`${f.itemType}-${i}`}
                                data-testid={`failure-${i}`}>
                        <TableCell sx={{ fontWeight: 700 }}>
                          {f.count.toLocaleString()}
                        </TableCell>
                        <TableCell sx={{ fontSize: 12 }}>{itemTypeLabel(f.itemType)}</TableCell>
                        <TableCell sx={{ fontSize: 12, maxWidth: 520 }}>
                          {f.reason}
                        </TableCell>
                        <TableCell sx={{ fontSize: 11 }}>
                          {f.users.join(', ')}
                          {f.userCount > f.users.length
                            && ` +${(f.userCount - f.users.length).toLocaleString()} more`}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </Box>
            )}
          </Paper>
          </Part>
          {plain && tab !== 'migrate' && <Button onClick={() => setFullView(true)}>Show the technical details</Button>}
        </>
      )}
      <ReasonCodeDialog
        open={askRepair}
        busy={repairBusy}
        error={repairError}
        title="Repair what can be repaired"
        description={
          <>
            Re-checks each failure against the target and clears the ones that
            describe a state which is no longer true — a share refused because
            the person had no account when it was tried, or a grant the target
            turns out to hold already. Nothing is deleted: the audit row keeps
            its original error. Failures that are still real stay exactly where
            they are. This also runs automatically at the end of every
            migration.
          </>
        }
        onCancel={() => { setAskRepair(false); setRepairError(null) }}
        onConfirm={async (reason: string) => {
          setRepairBusy(true); setRepairError(null)
          try {
            const r = await runRepair(id, reason)
            if (!r.ok) throw new Error(r.detail || 'could not start')
            setAskRepair(false)
            setStarted(r.detail || 'repair started')
            refresh()
          } catch (e: unknown) {
            setRepairError((e instanceof Error ? e.message : String(e)))
          } finally {
            setRepairBusy(false)
          }
        }}
      />
      <ReasonCodeDialog
        open={askFull}
        busy={fullBusy}
        error={fullError}
        title={who === 'some'
          ? `Migrate ${picked.length} chosen ${picked.length === 1 ? 'person' : 'people'} from ${d?.sourceDomain || 'this Workspace'}`
          : `Migrate everything from ${d?.sourceDomain || 'this Workspace'}`}
        description={
          <>
            <Typography variant="body2" sx={{ mb: 2 }} data-testid="who-summary">
              <strong>Who:</strong>{' '}
              {who === 'some'
                ? `${picked.length} chosen ${picked.length === 1 ? 'person' : 'people'}: ${picked.slice(0, 5).join(', ')}${picked.length > 5 ? ` and ${picked.length - 5} more` : ''}`
                : `all ${mapped.toLocaleString()} people`}.
              {' '}Change it under Migrate people, on the page.
            </Typography>
            Migrates what is not migrated yet. Anything already done is skipped, so it is safe
            to run again. The usual settings suit almost every run.
            <Box sx={{ mt: 1.5 }}>
              <Button size="small" onClick={() => setMoreOpen((v) => !v)}
                      data-testid="run-more-options">
                {moreOpen ? 'Fewer options' : 'More options'}
              </Button>
            </Box>
            <Collapse in={moreOpen}>
            {/* DMS imports the mailbox rather than the engine's deferred-ID list.
                Keep the tracked engine default until overlap is qualified. */}
            <Box sx={{ mt: 2 }}>
              <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 0.5 }}>
                Who moves the mail?
              </Typography>
              {who === 'some' && mailBy !== 'engine' && (
                <Alert severity="warning" sx={{ mb: 1 }} data-testid="who-dms-warning">
                  For chosen people the Data Migration Service does not start on its own.
                  {mailBy === 'split' ? ' Their mail without a Drive link' : ' All their mail'} waits,
                  shown as &quot;mail awaiting DMS&quot;, until you start the import from Other
                  services -- right for a migration done in batches, wrong if you forget it.
                </Alert>
              )}
              <RadioGroup value={mailBy}
                          onChange={(e) => setMailBy(e.target.value as MailMode)}>
                <FormControlLabel
                  value="split" control={<Radio size="small" />}
                  data-testid="mail-by-split"
                  label={
                    <Typography variant="body2">
                      <strong>Link scan + Google DMS</strong> — Drive first, then scan every
                      email that mentions Drive before delivery and copy mail whose mapped Drive links change. Google&apos;s
                      Data Migration Service imports the mailbox afterward, including
                      mail the tool already copied. Routine completion compares mailbox counts;
                      equal counts do not prove content, labels or duplicate identity. Full 1:1
                      verification remains available on the Verification page. Unresolved
                      links block a clean handoff. The source admin must authorize
                      the connection before Google imports mail.
                    </Typography>
                  } />
                <FormControlLabel
                  value="engine" control={<Radio size="small" />}
                  data-testid="mail-by-engine"
                  label={
                    <Typography variant="body2">
                      <strong>This tool moves all of it</strong> — Drive for every
                      user first, then mail, so each Drive link resolves to its copy.
                      Full per-item ledger, exact failure accounting, idempotent
                      re-runs. Paced against 3 writes/sec/account, so mail sets the
                      run&apos;s length.
                    </Typography>
                  } />
                <FormControlLabel
                  value="dms" control={<Radio size="small" />}
                  data-testid="mail-by-dms"
                  label={
                    <Typography variant="body2">
                      <strong>Google&apos;s Data Migration Service moves all of
                      it</strong> — spends none of this project&apos;s Gmail quota.
                      This run then migrates everything <em>except</em> mail (Drive
                      first, then the rest), so nothing is copied twice. Links in mail are not rewritten,
                      and you give up the per-item ledger for mail.
                    </Typography>
                  } />
              </RadioGroup>
              {mailBy === 'split' && (
                <RadioGroup value={linkScan} sx={{ pl: 4 }} data-testid="link-scan"
                            onChange={(e) => setLinkScan(e.target.value as MailLinkScan)}>
                  <FormControlLabel value="exhaustive" control={<Radio size="small" />} data-testid="link-scan-exhaustive"
                    label={<Typography variant="body2"><strong>Exhaustive link scan (recommended)</strong> — read
                      every email before delivery, at up to 30 reads a second. Measured on one 758-email
                      mailbox: 33 s at 25 a second, against 257 s at the old 3 a second. Nothing depends on
                      Gmail&apos;s index.</Typography>} />
                  <FormControlLabel value="search" control={<Radio size="small" />} data-testid="link-scan-search"
                    label={<Typography variant="body2"><strong>Search-first</strong> — Gmail&apos;s own search
                      names the mail that mentions Drive; only those emails are read. <em>Not safe by
                      default:</em> Gmail does not index link text. On that mailbox the search found 0 of 9
                      emails known to carry a Drive link (the best sender query, 5 of 9) and missed 3 of 4
                      blocking emails. A link it misses goes to the DMS unrewritten.</Typography>} />
                </RadioGroup>
              )}
              {mailBy !== 'engine' && (
                <FormControlLabel
                  sx={{ mt: 1 }}
                  control={<Checkbox size="small" checked={dmsAuto}
                                     onChange={(e) => setDmsAuto(e.target.checked)}
                                     inputProps={{ 'aria-label': 'start the DMS automatically' }} />}
                  label={<Typography variant="body2">
                    Start the DMS automatically{mailBy === 'split'
                      ? ' when this run finishes without a failed user'
                      : ' alongside this run'}
                  </Typography>} />
              )}
            </Box>
            <Box sx={{ mt: 2 }}>
              <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 0.5 }}>
                How does Drive content move?
              </Typography>
              {/* '' (the default) is left out of the request entirely, so this account
                  keeps getting the server's own configured mode -- same as before this
                  existed. Confirmed live: a run using this box to stream every file's
                  bytes had its rate limiter sitting at its own ceiling (1,200 calls/s
                  allowed) while only 34.5/s were actually achieved -- the box's own
                  CPU/network was the bottleneck, not Google's quota. */}
              <RadioGroup value={transferMode}
                          onChange={(e) => setTransferMode(e.target.value as TransferMode | '')}>
                <FormControlLabel
                  value="" control={<Radio size="small" />}
                  data-testid="transfer-mode-default"
                  label={<Typography variant="body2">
                    <strong>Default (recommended)</strong> — Drive copies it directly; no bytes pass through this server.
                  </Typography>} />
                <FormControlLabel
                  value="download_upload" control={<Radio size="small" />}
                  data-testid="transfer-mode-download-upload"
                  label={
                    <Typography variant="body2">
                      <strong>This tool moves the bytes</strong> — downloads each file
                      from the source and uploads it to the target through this server.
                      Works between any two tenants, but is bounded by this server&apos;s
                      own CPU and network, not Google&apos;s API limits.
                    </Typography>
                  } />
                <FormControlLabel
                  value="server_side" control={<Radio size="small" />}
                  data-testid="transfer-mode-server-side"
                  label={
                    <Typography variant="body2">
                      <strong>Drive copies it directly</strong> — asks Google to copy the
                      file itself; no bytes pass through this server. Needs a per-user
                      staging shared drive on the target that the source-domain user is
                      granted access to, which depends on the target tenant&apos;s
                      external-sharing settings allowing it.
                    </Typography>
                  } />
                <FormControlLabel
                  value="move" control={<Radio size="small" />}
                  disabled={!moveAvailable}
                  data-testid="transfer-mode-move"
                  label={
                    <Typography variant="body2">
                      <strong>Move the files themselves</strong> — Google moves each file
                      out of the source into the target: no copy, no 750 GB a day limit, and
                      each file keeps its id, version history and comments. The files{' '}
                      <strong>leave the source</strong>. Needs the source admin to let content
                      move to other organisations; the run checks first and stops if not.
                      {!moveAvailable && ' Offered once the test below shows a file can move.'}
                    </Typography>
                  } />
              </RadioGroup>
              <MoveRouteProbe accountId={Number(accountId) || undefined} onAvailable={setMoveAvailable} />
              {transferMode === 'move' && (
                <Box sx={{ mt: 1 }} data-testid="move-confirm">
                  <Alert severity="warning" sx={{ mb: 1 }}>
                    Every Drive file of the users in this run leaves {d?.sourceDomain || 'the source'}.
                    Undo will not delete them on the target, because the target then holds the
                    only copy; moving them back is the only way back.
                  </Alert>
                  <TextField size="small" label="Type MOVE to confirm" value={confirmMove}
                             onChange={(e) => setConfirmMove(e.target.value)}
                             inputProps={{ 'data-testid': 'move-confirm-input' }} />
                </Box>
              )}
            </Box>
            <Box sx={{ mt: 2 }}>
              <StoredField store={fullOpts} k="startAt" size="small" type="datetime-local" label="Start at (optional)"
                         InputLabelProps={{ shrink: true }}
                         helperText="Blank starts now. A time starts the run on its own, in your time zone; it is skipped if this server is down then."
                         inputProps={{ 'data-testid': 'run-full-start-at' }} />
            </Box>
            <Box sx={{ mt: 2 }} data-testid="run-full-tuning">
              <Typography variant="subtitle2" sx={{ fontWeight: 600, mb: 0.5 }}>
                For measured runs (leave blank normally)
              </Typography>
              <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mb: 1 }}>
                Each blank means the run sizes itself, exactly as without these.
              </Typography>
              <Stack spacing={1.5}>
                <Stack direction="row" spacing={1.5}>
                  <StoredField store={fullOpts} k="userWorkers" size="small" type="number" label="User workers"
                             inputProps={{ min: 1, max: 64, 'data-testid': 'run-full-user-workers' }} />
                  <StoredField store={fullOpts} k="fileWorkers" size="small" type="number" label="File workers per user"
                             inputProps={{ min: 1, max: 16, 'data-testid': 'run-full-file-workers' }} />
                  <StoredField store={fullOpts} k="cacheCap" size="small" type="number" label="Mapping cache users (0 = no cap)"
                             inputProps={{ min: 0, max: 100000, 'data-testid': 'run-full-cache-cap' }} />
                  <StoredField store={fullOpts} k="processes" size="small" type="number" label="Processes"
                             inputProps={{ min: 1, max: 8, 'data-testid': 'run-full-processes' }} />
                </Stack>
              </Stack>
            </Box>
            </Collapse>
          </>
        }
        onCancel={() => { setAskFull(false); setFullError(null) }}
        onConfirm={async (reason: string) => {
          setFullBusy(true); setFullError(null)
          try {
            // The server decides what each mode means for the service list, the
            // ordering and the rewriting (see _mail_plan in api_server.py). Sending
            // the services here as well is what let "DMS" and "engine" drift apart.
            // dmsAfter goes only when it was switched off; the server's default is on.
            const o = fullOpts.current
            const num = (v: string | undefined) => (!v || v.trim() === '' ? undefined : Number(v))
            if (who === 'some' && picked.length === 0) {
              throw new Error('Choose at least one user, or pick All users.')
            }
            const users = who === 'some' ? picked : []
            if (transferMode === 'move' && confirmMove.trim().toUpperCase() !== 'MOVE') {
              throw new Error('Type MOVE to confirm: the files leave the source.')
            }
            const r = await startMigration(reason, ['all'], users, false,
                                           Number(accountId), mailBy, undefined,
                                           dmsAuto ? undefined : false,
                                           transferMode || undefined,
                                           { userWorkers: num(o.userWorkers),
                                             driveFileWorkers: num(o.fileWorkers),
                                             mappingCacheUserCap: num(o.cacheCap),
                                             processes: num(o.processes) },
                                           who === 'some' && redoLinks,
                                           transferMode === 'move' ? confirmMove : undefined,
                                           mailBy === 'split' ? linkScan : undefined,
                                           o.startAt ? new Date(o.startAt).toISOString() : undefined)
            if (!r.ok) throw new Error(r.detail || 'could not start')
            fullOpts.current = {}
            setAskFull(false)
            setStarted(r.detail || 'migration started')
            refresh()
          } catch (e: unknown) {
            setFullError((e instanceof Error ? e.message : String(e)))
          } finally {
            setFullBusy(false)
          }
        }}
      />
      <ReasonCodeDialog
        open={askQuick}
        busy={quickBusy}
        error={quickError}
        title={`Quick migrate from ${d?.sourceDomain || 'this tenant'}`}
        description={
          <>
            Copies only a small slice: the first {quickLimit || 'N'} items of each
            service you tick, for each user named. It finishes in about a minute and
            is small enough to check one to one, and when it ends it does exactly
            that — compares every copied item with its original, opens the files,
            and saves the evidence. Mail goes through this tool (not the DMS) so it
            can be compared exactly.
            <Box sx={{ mt: 1.5 }}>
              <Alert severity="info" sx={{ mb: 1.5 }}>
                The users are left <strong>unfinished</strong>, so a full migration
                afterwards still copies the rest and nothing is copied twice.
              </Alert>
              <TextField size="small" fullWidth label="Users" value={quickUsers}
                         onChange={(e) => setQuickUsers(e.target.value)}
                         inputProps={{ 'data-testid': 'quick-users' }}
                         helperText="Comma-separated addresses or names. Blank means EVERY user — and creates any missing target accounts, which use licences." />
              <TextField size="small" type="number" label="Items per service, per user"
                         value={quickLimit} sx={{ mt: 1.5, width: 260 }}
                         onChange={(e) => setQuickLimit(e.target.value)}
                         inputProps={{ min: 1, max: 1000, 'data-testid': 'quick-limit' }} />
              <Box sx={{ mt: 1 }}>
                {QUICK_SERVICES.map((svc) => (
                  <FormControlLabel key={svc} label={svc}
                    control={<Checkbox size="small" data-testid={`quick-svc-${svc}`}
                      checked={quickServices.includes(svc)}
                      onChange={(e) => setQuickServices((cur) =>
                        e.target.checked ? [...cur, svc] : cur.filter((x) => x !== svc))} />} />
                ))}
              </Box>
              <Box sx={{ mt: 1 }}>
                <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>How does Drive content move?</Typography>
                {/* The same choice as a full migration's, so a quick check can prove the
                    mode the real run will use -- server-side included. */}
                <RadioGroup row value={quickTransfer}
                            onChange={(e) => setQuickTransfer(e.target.value as TransferMode | '')}>
                  <FormControlLabel value="" control={<Radio size="small" />} data-testid="quick-transfer-default"
                    label={<Typography variant="body2">Default</Typography>} />
                  <FormControlLabel value="download_upload" control={<Radio size="small" />}
                    data-testid="quick-transfer-download-upload"
                    label={<Typography variant="body2">This tool moves the bytes</Typography>} />
                  <FormControlLabel value="server_side" control={<Radio size="small" />}
                    data-testid="quick-transfer-server-side"
                    label={<Typography variant="body2">Drive copies it directly</Typography>} />
                </RadioGroup>
              </Box>
            </Box>
          </>
        }
        onCancel={() => { setAskQuick(false); setQuickError(null) }}
        onConfirm={async (reason: string) => {
          const limit = Number(quickLimit)
          if (!Number.isInteger(limit) || limit < 1 || limit > 1000) {
            setQuickError('Items per service must be a whole number from 1 to 1000.')
            return
          }
          if (quickServices.length === 0) { setQuickError('Tick at least one service.'); return }
          setQuickBusy(true); setQuickError(null)
          try {
            // A bare name is the person's address on the SOURCE tenant.
            const users = quickUsers.split(',').map((u) => u.trim()).filter(Boolean)
              .map((u) => (u.includes('@') ? u : `${u}@${d?.sourceDomain ?? ''}`))
            const r = await startMigration(reason, quickServices, users, false,
                                           Number(accountId), 'engine', limit, undefined,
                                           quickTransfer || undefined)
            if (!r.ok) throw new Error(r.detail || 'could not start')
            setAskQuick(false)
            setStarted(r.detail || 'quick migration started')
            refresh()
          } catch (e: unknown) {
            setQuickError((e instanceof Error ? e.message : String(e)))
          } finally {
            setQuickBusy(false)
          }
        }}
      />
      <ReasonCodeDialog
        open={askFinal}
        busy={finalBusy}
        error={finalError}
        title={`Run the final checks on ${d?.sourceDomain || 'this migration'}`}
        description={
          <>
            One workflow, step by step: a delta, Google&apos;s import catch-up, held link mail cleared, a full
            one-to-one check of every user with its repairs, the duplicate purge (sandbox targets only), the tally,
            the parity gate, a re-check of whoever is not at parity, and the gate again. Each step shows under
            Run phases; if it stops, pressing this again picks up at the step it reached.
          </>
        }
        onCancel={() => { setAskFinal(false); setFinalError(null) }}
        onConfirm={async (reason: string) => {
          setFinalBusy(true); setFinalError(null)
          try {
            const r = await startFinalChecks(reason, Number(accountId))
            if (!r.ok) throw new Error(r.detail || 'could not start')
            setAskFinal(false)
            setStarted(r.detail || 'final checks started')
            refresh()
          } catch (e: unknown) {
            setFinalError(e instanceof Error ? e.message : String(e))
          } finally {
            setFinalBusy(false)
          }
        }}
      />
      <ReasonCodeDialog
        open={askDelta}
        busy={deltaBusy}
        error={deltaError}
        title={once ? 'Catch up once' : `Run a delta pass over ${d?.sourceDomain || 'this tenant'}`}
        description={
          <>
            {once ? 'Migrates what is new or changed in the old Workspace since the last catch-up: files, emails, events and contacts.'
              : `Migrates what changed in the old Workspace in the last ${deltaDays} day(s), not what is already migrated.`}
            {' '}No data in the old Workspace is changed.
            {!once && deltaCatchUp && ' When it finishes cleanly, Google\'s import starts for the mail it left to it, and the import\'s count check migrates any small gap.'}
            <Box sx={{ mt: 2 }}>
              <StoredField store={deltaOpts} k="startAt" size="small" type="datetime-local" label="Start at (empty: now)"
                         InputLabelProps={{ shrink: true }} inputProps={{ 'data-testid': 'delta-start-at' }} />
            </Box>
          </>
        }
        onCancel={() => { setAskDelta(false); setDeltaError(null); deltaOpts.current = {} }}
        onConfirm={async (reason: string) => {
          setDeltaBusy(true); setDeltaError(null)
          try {
            const scope = deltaUsers.split(',').map((u) => u.trim()).filter(Boolean)
            const at = deltaOpts.current.startAt && new Date(deltaOpts.current.startAt).toISOString()
            const r = await startDelta(reason, once ? undefined : deltaDays, Number(accountId),
                                       ['all'], once ? [] : scope, once || deltaCatchUp, at || undefined)
            if (!r.ok) throw new Error(r.detail || 'could not start')
            deltaOpts.current = {}
            setAskDelta(false)
            setStarted(at ? `Set to start by itself: ${spokenTime(at)}.`
              : !once ? r.detail || 'delta pass started'
              : r.detail?.includes('queued') ? 'Bitport is busy with other work. The catch-up starts by itself when that ends.'
              : 'The catch-up has started.')
            refresh()
          } catch (e: unknown) {
            setDeltaError((e instanceof Error ? e.message : String(e)))
          } finally {
            setDeltaBusy(false)
          }
        }}
      />
    </Box>
  )
}

export default MigrationDetail


/** A text field that keeps its own value and writes it to `store.current[k]`, so typing re-renders only the field. */
function StoredField({ store, k, ...props }:
  { store: React.MutableRefObject<Record<string, string>>; k: string } & TextFieldProps) {
  const [v, setV] = useState(() => store.current[k] ?? '')
  return <TextField {...props} value={v} onChange={(e) => { setV(e.target.value); store.current[k] = e.target.value }} />
}
