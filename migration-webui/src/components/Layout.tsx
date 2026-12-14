import BenchmarkPill from './BenchmarkPill'
import { appLink, workspaceUI } from '@/workspace'
import React, { useEffect, useRef, useState } from 'react'
import { useNavigate, useLocation } from 'react-router-dom'
import {
  Box,
  Drawer,
  AppBar,
  Toolbar,
  Typography,
  IconButton,
  Badge,
  Avatar,
  Tooltip,
  LinearProgress,
  useMediaQuery,
  useTheme,
  CssBaseline,
  Divider,
  ListSubheader,
  List,
  ListItemButton,
  ListItemIcon,
  ListItemText,
} from '@mui/material'
import {
  Settings as SettingsIcon,
  People as PeopleIcon,
  BarChart as BarChartIcon,
  CheckCircle as VerifyIcon,
  CompareArrows as OneToOneIcon,
  Calculate as TallyIcon,
  History as HistoryIconNav,
  Insights as StatusIconNav,
  Assessment as ReportIcon,
  ListAlt as ActivityIcon,
  Menu as MenuIcon,
  Notifications as NotificationsIcon,
  DarkMode as DarkModeIcon,
  LightMode as LightModeIcon,
  RocketLaunch as DeployIcon,
  ErrorOutline as ErrorsIconNav,
  HelpOutline as HelpIconNav,
  School as WizardIconNav,
  Grass as SeedIconNav,
  Dns as HostIcon,
  Hub as MissionIcon,
  AccountTree as PipelineIcon,
  WorkHistory as JobsIconNav,
  Bolt as RunningNowIconNav,
  StopCircle as InterruptIcon,
  AdminPanelSettings as AdminIconNav,
  SwapHoriz as IdentitiesIconNav,
  Build as MaintenanceIconNav,
  Rule as ScopeIconNav,
  Terminal as LogsIconNav,
  DeleteForever as TeardownIconNav,
  Hub as NodesIconNav,
  CompareArrows as MigrationsIconNav,
  SyncAlt as MirrorIconNav,
  Speed as MetricsIconNav,
  FactCheck as TestsIconNav,
} from '@mui/icons-material'
import { useMigrationStore } from '@/store'
import MigrationSwitcher from './MigrationSwitcher'
import { fetchConfig, fetchJob, ConfigPayload, HostInfo, JobStatus, stopJob } from '@/api/client'
import ViewingAccountSelect from '@/components/ViewingAccountSelect'
import { fetchMe, fetchOwedGrants, logout, Account, OwedGrants } from '@/api/controlPlane'
import { formatDuration } from '@/utils/formatters'
import { formatPct } from '@/utils/formatPct'
import { jobProgressPct } from './RunningJobDetail.utils'
import WorkspaceShell from './WorkspaceShell'
import { HomeOutlined, SecurityOutlined } from '@mui/icons-material'
import Menu from '@mui/material/Menu'
import MenuItem from '@mui/material/MenuItem'
import Logout from '@mui/icons-material/Logout'

// Overview (legacy)/Command Center (legacy)/Drive Migration are gone --
// MissionControl is a strict superset of the first two, and the third had
// no distinct real backend of its own (its numbers were 100% fabricated;
// see git history). Seed Wizard shares the Setup Wizard's doorway (it is
// /wizard?mode=seed, not a second page) but is listed again below for
// accounts that may seed -- merging it away made the seeder reachable only
// by knowing to pick a radio button partway through setup.
// Role-aware entries (operator/superadmin-only pages) are appended in
// Layout below, not listed here.
// Grouped by what an operator is doing, not alphabetically or by when the
// page was built. Twenty-two flat entries gave equal weight to "Mission
// Control" and "GCP Teardown", so finding anything meant reading the whole
// list every time. The five groups follow the actual sequence of a
// migration: set it up, run it, check it, keep the box healthy, admin.
//
// Paths, labels and icons are untouched -- this is ordering and headings
// only, so every existing link, bookmark and test still resolves.
const NAV_GROUP_ORDER = ['Set up', 'Migrate', 'Check', 'Operate', 'Admin'] as const

const NAV_ITEMS = [
  { path: '/wizard', label: 'Setup Wizard', icon: <WizardIconNav /> , group: 'Set up' },
  // Every account has a tenant pair, so this is not gated -- a client
  // sees only its own, which the endpoint enforces rather than the nav.
  // Where the migration stands, in plain words: the home page (13 Dec 2026: the one view that is right for the account viewed).
  { path: '/status', label: 'Status', icon: <StatusIconNav /> , group: 'Migrate' },
  { path: '/migrations', label: 'Migrations', icon: <MigrationsIconNav /> , group: 'Migrate' },
  // The target kept as a live copy of the source, after the migration itself -- the
  // same pair, carried on. Next to Migrations because it is what a migration becomes.
  { path: '/mirror', label: 'Mirror', icon: <MirrorIconNav /> , group: 'Migrate' },
  // Not gated, and not nested under a migration: throughput, latency,
  // volume, transfer against the daily cap and host capacity are what
  // people check while a run is in flight, and making them find the run
  // first is a step between them and the answer. The endpoint resolves
  // the account -- a client's own, an operator's running one.
  { path: '/metrics', label: 'Metrics', icon: <MetricsIconNav /> , group: 'Check' },
  { path: '/benchmarks', label: 'Benchmarks', icon: <MetricsIconNav /> , group: 'Check' },
  { path: '/jobs', label: 'Jobs', icon: <JobsIconNav /> , group: 'Migrate' },
  { path: '/mission-control', label: 'Mission Control', icon: <MissionIcon /> , group: 'Migrate' },
  { path: '/pipeline', label: 'Pipeline', icon: <PipelineIcon /> , group: 'Migrate' },
  // Users lives inside a migration's report now -- per-user state only
  // means anything against the tenant pair it belongs to, and a
  // top-level page had to guess which migration you meant.
  { path: '/activity', label: 'Activity', icon: <ActivityIcon /> , group: 'Check' },
  { path: '/system-health', label: 'System Health', icon: <BarChartIcon /> , group: 'Operate' },
  { path: '/verification', label: 'Verification', icon: <VerifyIcon /> , group: 'Check' },
  // Each user compared against both tenants as they finish; not the same page as the
  // domain/reconciliation checks above, which need a run and a person to press them.
  // Where the migration stands, in plain words: progress, what needs a second pass, what is under way.
  { path: '/one-to-one', label: 'One-to-one', icon: <OneToOneIcon /> , group: 'Check' },
  // An exhaustive per-user count on both tenants, not a sample -- distinct from
  // one-to-one just above, which opens and compares a bounded slice of items.
  { path: '/tally', label: 'Tally', icon: <TallyIcon /> , group: 'Check' },
  // Every run this account has ever had, whatever kind -- distinct from Jobs
  // (what is running now) and from any one run's own report (what it did).
  { path: '/history', label: 'History', icon: <HistoryIconNav /> , group: 'Check' },
  { path: '/errors', label: 'Failures', icon: <ErrorsIconNav /> , group: 'Check' },
  { path: '/report', label: 'Final Report', icon: <ReportIcon /> , group: 'Check' },
  { path: '/help', label: 'Help', icon: <HelpIconNav /> , group: 'Admin' },
]

// Operator/superadmin-only -- the deeper ops surface a SaaS client
// self-serving one tenant never needs (deploying the tool itself,
// repairing another tenant's ledger, tearing down someone's throwaway
// GCP project). Appended only for account?.is_superadmin, same gate
// /admin/accounts already uses below.
const OPERATOR_NAV_ITEMS = [
  { path: '/deploy', label: 'Deploy', icon: <DeployIcon /> , group: 'Set up' },
  // The suite is the only evidence the tool behaves as described, and it
  // used to live entirely in whoever's terminal last ran it.
  { path: '/tests', label: 'Test suite', icon: <TestsIconNav /> , group: 'Operate' },
  { path: '/identities', label: 'Identities', icon: <IdentitiesIconNav /> , group: 'Set up' },
  // Under Set up, not Admin: a 2-Step seed is something you store BEFORE a
  // run, and it was previously only reachable once a prompt had already
  // appeared mid-setup -- which is the one moment there is no time to go
  // and fetch a key from Google.
  // Its own icon: it shipped sharing Identities' arrows, so two unrelated
  // items sat adjacent in the same group looking like a pair.
  { path: '/maintenance', label: 'Maintenance', icon: <MaintenanceIconNav /> , group: 'Operate' },
  { path: '/services', label: 'Other services', icon: <ScopeIconNav /> , group: 'Migrate' },
  { path: '/scope', label: 'Scope', icon: <ScopeIconNav /> , group: 'Check' },
  { path: '/logs', label: 'Logs', icon: <LogsIconNav /> , group: 'Operate' },
  { path: '/gcp-teardown', label: 'GCP Teardown', icon: <TeardownIconNav /> , group: 'Operate' },
  // Superadmin, matching the join endpoint it reads: the node token is one
  // shared secret for the whole control plane today, so anything holding it
  // can claim users for any account. Until that token is per-account, the
  // page that shows it belongs behind the role that already spans accounts.
  { path: '/nodes', label: 'Nodes', icon: <NodesIconNav /> , group: 'Operate' },
]

const formatEta = (seconds: number): string => {
  if (seconds < 60) return `${seconds}s`
  const m = Math.round(seconds / 60)
  if (m < 60) return `${m}m`
  const h = Math.floor(m / 60)
  return `${h}h ${m % 60}m`
}

interface LayoutProps {
  children: React.ReactNode
}

const Layout: React.FC<LayoutProps> = ({ children }) => {
  const theme = useTheme()
  const navigate = useNavigate()
  const location = useLocation()
  const { sidebarOpen, darkMode, toggleSidebar, toggleDarkMode, metrics, users } = useMigrationStore()
  const [mobileOpen, setMobileOpen] = useState(false)
  const [host, setHost] = useState<HostInfo | null>(null)
  const [cfg, setCfg] = useState<ConfigPayload['config'] | null>(null)
  const [job, setJob] = useState<JobStatus | null>(null)
  const isDesktop = useMediaQuery('(min-width:960px)')
  const [account, setAccount] = useState<Account | null>(null)
  // Superadmin-only entries appended, never part of the static list -- a
  // regular client (every account but the one Aryan promotes on the VPS)
  // must not even see these exist. The backend refuses the underlying
  // calls regardless (require_superadmin), but there is no reason to
  // advertise pages that will just 403.
  // Seeding is per-account (accounts_auth.set_seed_enabled), so the entry
  // follows that flag rather than being listed statically: an account that
  // may not seed would otherwise get a nav item leading to a refusal.
  const seedItem = account?.seed_enabled
    ? [{ path: '/seed-wizard', label: 'Seed Wizard',
         icon: <SeedIconNav />, group: 'Set up' }]
    : []
  const navItems = account?.is_superadmin
    ? [...NAV_ITEMS, ...seedItem, ...OPERATOR_NAV_ITEMS,
       { path: '/admin/accounts', label: 'Accounts (admin)',
         icon: <AdminIconNav />, group: 'Admin' }]
    : [...NAV_ITEMS, ...seedItem]
  if (workspaceUI) {
    navItems.unshift({ path: '/overview', label: 'Overview', icon: <HomeOutlined />, group: 'Set up' })
    navItems.push({ path: '/users', label: 'People', icon: <PeopleIcon />, group: 'Check' }, { path: '/settings', label: 'Settings', icon: <SettingsIcon />, group: 'Admin' })
    if (account?.is_superadmin) navItems.push({ path: '/deadman', label: 'Safety monitor', icon: <SecurityOutlined />, group: 'Operate' })
  }
  const [notifAnchor, setNotifAnchor] = useState<null | HTMLElement>(null)
  const [profileAnchor, setProfileAnchor] = useState<null | HTMLElement>(null)

  // Fetched once: App.tsx already proved a session exists before Layout
  // ever mounts (that's the whole point of its own fetchMe() gate), so
  // this call is just for the name/email/plan to show, not a second
  // authorization check.
  useEffect(() => {
    fetchMe().then(setAccount).catch(() => setAccount(null))
  }, [])

  const handleSignOut = () => {
    setProfileAnchor(null)
    // Hard navigation, not react-router's navigate() -- same reason as
    // Login.tsx/Signup.tsx's fix: App.tsx's own `account` state is only
    // fetched once on mount, so a client-side route change here would
    // leave it stale and still truthy, and /login's own route guard
    // (`account ? <Navigate to="/mission-control"/> : <Login/>`) would
    // bounce straight back into the app the session that just ended.
    // /app prefix required -- see Login.tsx's comment: this is a raw
    // browser navigation, not routed through react-router's basename.
    logout().finally(() => { window.location.href = appLink('/login') })
  }

  // Fetched once, not polled: a process's own hostname/code path/pid never
  // change while it is running (see webui.py's host_info(), which caches
  // this server-side for the same reason). This exists because a local
  // seed run and a deployed VPS instance can both bind 127.0.0.1:8080 and
  // look identical in the browser -- nothing on screen said which one a
  // given tab was actually talking to until now.
  useEffect(() => {
    fetchConfig().then((c) => {
      setHost(c.host)
      setCfg(c.config)
    }).catch(() => {})
  }, [])

  // Polled everywhere, not just on the page that started it -- webui.py's
  // Job is one global background process, so a seed (or migrate) kicked
  // off from the Seed/Setup Wizard must still show here while you are
  // looking at Dashboard or Settings.
  const jobLogRef = useRef<{
    name: string; running: boolean; total: number; elapsed: number;
    lines: string[]; external: boolean
  } | null>(null)
  useEffect(() => {
    let cancelled = false
    let polling = false
    const poll = async () => {
      if (polling) return
      polling = true
      try {
        const previous = jobLogRef.current
        // The nav normally asks for metadata only. For verify, carry a line
        // cursor so its own counter can override a stale percentage without
        // downloading the full transcript every three seconds.
        const cursor = previous?.name === 'verify' && !previous.external
          ? previous.total : 1_000_000_000
        let next = await fetchJob(cursor)
        if (cancelled) return
        if (next.name.trim().toLowerCase() === 'verify') {
          const newRun = !previous || previous.name.trim().toLowerCase() !== 'verify'
            || previous.external || (!previous.running && next.running)
            || next.elapsed + 2 < previous.elapsed || next.total < previous.total
          if (next.external || newRun) next = await fetchJob(0)
          if (cancelled) return
          const lines = next.external || newRun
            ? next.lines
            : [...(previous?.lines ?? []), ...next.lines]
          next = { ...next, lines }
          jobLogRef.current = { name: next.name, running: next.running,
            total: next.total, elapsed: next.elapsed, lines, external: next.external }
        } else {
          jobLogRef.current = null
        }
        setJob(next)
      } catch { /* The previous status remains useful through a transient poll error. */ }
      finally { polling = false }
    }
    poll()
    const id = setInterval(poll, 3000)
    return () => { cancelled = true; clearInterval(id) }
  }, [])

  // Shares owed to colleagues with no target account yet. A minute is plenty: they
  // change only as a run records them or a repair grants them.
  const [owed, setOwed] = useState<OwedGrants['migrations']>([])
  useEffect(() => {
    const poll = () => fetchOwedGrants().then((r) => setOwed(r.migrations)).catch(() => {})
    poll()
    const id = setInterval(poll, 60_000)
    return () => clearInterval(id)
  }, [])

  const handleDrawerToggle = () => {
    if (isDesktop) {
      toggleSidebar()
    } else {
      setMobileOpen(!mobileOpen)
    }
  }

  const memoryPct = metrics?.ram?.percentage ?? 0
  // The box's own disk: download-and-upload stages files here, and a full disk once
  // failed every write of a running migration.
  const diskPct = metrics?.disk?.percentage ?? 0
  const ledgerProgress = users.length > 0
    ? Math.round(users.reduce((sum, u) => sum + u.progress, 0) / users.length)
    : 0
  // While a job is actually running, its own real progress is more useful
  // than the ledger average -- a seed run in particular does not touch
  // migration.db at all. progressPct/etaSeconds only ever come from a
  // real source (seed's own printed lines, or the migrate/delta/discover
  // ledger fraction -- see webui.py's _job_progress()); null means no
  // baseline exists yet, shown as an indeterminate bar rather than a
  // fabricated number.
  const jobRunning = job?.running ?? false
  const liveJobPct = job ? jobProgressPct(job.name, job.progressPct, job.lines) : null
  const progressPct = jobRunning && liveJobPct !== null ? liveJobPct : ledgerProgress
  const progressIndeterminate = jobRunning && liveJobPct === null
  // The older verifier has no heartbeat, so its server ETA is only a stale
  // average from the entire run. Until a heartbeat proves the current verifier
  // is reporting activity, show its count and elapsed time without a guess.
  const latestRunStart = job?.lines.map((line) => line.startsWith('=== run started ')).lastIndexOf(true) ?? -1
  const currentRunLines = latestRunStart >= 0 ? job!.lines.slice(latestRunStart) : job?.lines ?? []
  const verifyHasHeartbeat = job?.name.trim().toLowerCase() === 'verify'
    && currentRunLines.some((line) => /^\s*verify: heartbeat\b/.test(line))
  const showJobEta = job?.name.trim().toLowerCase() !== 'verify' || verifyHasHeartbeat

  const handleInterrupt = () => {
    if (!confirm(`Interrupt the running job (${job?.name})?`)) return
    stopJob()
  }

  if (workspaceUI) return <WorkspaceShell account={account} config={cfg} host={host} job={job} owed={owed} navItems={navItems} progress={progressIndeterminate ? null : progressPct} onSignOut={handleSignOut} onInterrupt={handleInterrupt}>{children}</WorkspaceShell>

  const drawerContent = (
    <Box sx={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
      <Box sx={{ px: 2, pb: 2, pt: 1, display: 'flex', alignItems: 'center', gap: 1.5 }}>
        <Box sx={{
          width: 40, height: 40, borderRadius: 2, bgcolor: 'primary.main',
          opacity: 0.1, position: 'absolute',
        }} />
        <Box sx={{
          width: 40, height: 40, borderRadius: 2, bgcolor: 'action.hover',
          display: 'flex', alignItems: 'center', justifyContent: 'center', flexShrink: 0,
        }}>
          <DeployIcon sx={{ color: 'primary.main', fontSize: 22 }} />
        </Box>
        {sidebarOpen && (
          <Box sx={{ minWidth: 0 }}>
            <Typography variant="h5" noWrap sx={{ color: 'primary.main', fontWeight: 700, lineHeight: 1.2 }}>
              Bitport
            </Typography>
            <Typography variant="caption" color="text.secondary" noWrap sx={{ display: 'block' }}>
              Source: {cfg?.source_domain || 'not set'}
            </Typography>
          </Box>
        )}
      </Box>
      <Divider />
      <List sx={{ pt: 1, px: 1, flex: 1, overflowY: 'auto' }}>
        {NAV_GROUP_ORDER.flatMap((group) => {
          const inGroup = navItems.filter((i) => i.group === group)
          if (inGroup.length === 0) return []
          return [
            // Hidden when the rail is collapsed to icons: a heading with no
            // room to read is just a gap between two icons.
            sidebarOpen ? (
              <ListSubheader
                key={`h-${group}`}
                disableSticky
                sx={{
                  bgcolor: 'transparent', lineHeight: '28px', px: 1.5,
                  fontSize: 11, fontWeight: 700, letterSpacing: '0.08em',
                  textTransform: 'uppercase', color: 'text.disabled',
                  mt: group === NAV_GROUP_ORDER[0] ? 0 : 1.5,
                }}
              >
                {group}
              </ListSubheader>
            ) : (
              <Divider key={`h-${group}`} sx={{ my: 1 }} />
            ),
            ...inGroup.map((item) => {
          const isActive = location.pathname === item.path
          return (
            <ListItemButton
              key={item.path}
              onClick={() => {
                navigate(item.path)
                if (!isDesktop) setMobileOpen(false)
              }}
              sx={{
                mb: 0.25,
                // primary (blue), not secondary (green) -- green is
                // Google's success/status color, not its nav-active color;
                // every real Google product (Gmail, Drive, Admin Console)
                // highlights the active nav item in its brand blue.
                bgcolor: isActive ? 'primary.light' : 'transparent',
                color: isActive ? 'primary.dark' : 'text.secondary',
                fontWeight: isActive ? 700 : 400,
                '&:hover': { bgcolor: isActive ? 'primary.light' : 'action.hover' },
              }}
            >
              <ListItemIcon sx={{ color: 'inherit', minWidth: 40 }}>
                {item.icon}
              </ListItemIcon>
              {sidebarOpen && (
                <ListItemText primary={item.label} primaryTypographyProps={{ fontSize: 14, fontWeight: 'inherit' }} />
              )}
            </ListItemButton>
          )
            }),
          ]
        })}
      </List>
      <Box sx={{ p: 1, borderTop: '1px solid', borderColor: 'divider' }}>
        <ListItemButton onClick={toggleDarkMode}>
          <ListItemIcon sx={{ minWidth: 40 }}>{darkMode ? <LightModeIcon /> : <DarkModeIcon />}</ListItemIcon>
          {sidebarOpen && <ListItemText primary={darkMode ? 'Light Mode' : 'Dark Mode'} primaryTypographyProps={{ fontSize: 13 }} />}
        </ListItemButton>
      </Box>
    </Box>
  )

  return (
    <Box sx={{ display: 'flex' }}>
      <CssBaseline />
      <AppBar
        position="fixed"
        elevation={0}
        sx={{
          zIndex: (t) => t.zIndex.drawer + 1,
          bgcolor: 'background.paper',
          borderBottom: '1px solid',
          borderColor: 'divider',
          color: 'text.primary',
        }}
      >
        {/* One row, always: wrapped onto two at 1440 px, the second row covered every page's title and the menu's
            first heading (14 Dec 2026). What does not fit hides, widest first: host, then memory/disk. */}
        <Toolbar sx={{ gap: 1.5, flexWrap: 'nowrap', py: 0.5, overflow: 'hidden', '& > *': { flexShrink: 0 } }}>
          <IconButton edge="start" color="inherit" onClick={handleDrawerToggle} aria-label="Open navigation">
            <MenuIcon />
          </IconButton>
          <Typography variant="h6" noWrap component="div" sx={{ fontWeight: 700, mr: 1 }}>
            Bitport
          </Typography>
          {/* A superadmin chooses the migration with "Viewing account" (it switches both); two boxes naming the same
              pair took half the bar. */}
          {!account?.is_superadmin && <MigrationSwitcher />}

          {/* Live job indicator: same running/name/progress/eta/elapsed the
             inline UI's header dot shows, so both surfaces read the same
             live state at a glance. */}
          {jobRunning && (
            /* Clickable, and it goes to Jobs. This pill is the only thing on
               screen that says work is happening, and it appears on every
               page -- so a reader who notices it has to be able to act on
               it. Before this, finding the run meant knowing which page it
               lived on. */
            <Box
              onClick={() => navigate('/jobs')}
              role="button" tabIndex={0}
              data-testid="running-job-pill"
              aria-label={`${job!.name} running — open Jobs`}
              onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault()
                  navigate('/jobs')
                }
              }}
              sx={{
              display: { xs: 'none', md: 'flex' }, alignItems: 'center', gap: 1.25,
              bgcolor: 'primary.light', border: '1px solid', borderColor: 'primary.main',
              borderRadius: 999, px: 2, py: 0.75,
              cursor: 'pointer',
              '&:hover': { bgcolor: 'primary.main', '& *': { color: 'common.white' } },
              '&:focus-visible': { outline: '2px solid', outlineColor: 'primary.dark',
                                   outlineOffset: 2 },
            }}>
              <Box sx={{ position: 'relative', width: 10, height: 10 }}>
                <Box sx={{
                  position: 'absolute', inset: 0, borderRadius: '50%', bgcolor: 'primary.main',
                  opacity: 0.6, animation: 'ping 1.5s cubic-bezier(0,0,0.2,1) infinite',
                  '@keyframes ping': { '75%,100%': { transform: 'scale(2)', opacity: 0 } },
                }} />
                <Box sx={{ position: 'absolute', inset: 0, borderRadius: '50%', bgcolor: 'primary.main' }} />
              </Box>
              <Typography variant="caption" sx={{ fontWeight: 700, color: 'primary.dark' }} noWrap>
                {job!.name}
              </Typography>
              {!progressIndeterminate && (
                <>
                  <Divider orientation="vertical" flexItem sx={{ borderColor: 'primary.main', opacity: 0.4 }} />
                  <Typography variant="caption" sx={{ fontWeight: 700, color: 'primary.dark' }}>{formatPct(progressPct)}</Typography>
                </>
              )}
              <Divider orientation="vertical" flexItem sx={{ borderColor: 'primary.main', opacity: 0.4 }} />
              <Typography variant="caption" color="text.secondary">
                {formatDuration(job!.elapsed * 1000)} elapsed
              </Typography>
              {job!.etaSeconds != null && showJobEta && (
                <>
                  <Divider orientation="vertical" flexItem sx={{ borderColor: 'primary.main', opacity: 0.4 }} />
                  <Typography variant="caption" color="text.secondary">ETA {formatEta(job!.etaSeconds)}</Typography>
                </>
              )}
            </Box>
          )}

          <BenchmarkPill />

          <Box sx={{ flexGrow: 1 }} />
          <ViewingAccountSelect />

          {/* Where this tab is actually talking to -- a local seed run and
             a deployed VPS instance can both bind 127.0.0.1:8080 and look
             identical in the browser otherwise. */}
          <Tooltip title={host ? (
            <>
              <div>Code: {host.code_path}</div>
              <div>PID: {host.pid}{host.commit ? ` · commit ${host.commit}` : ' · no git history (deployed copy)'}</div>
            </>
          ) : ''}>
            <Box sx={{
              display: { xs: 'none', xl: 'flex' }, alignItems: 'center', gap: 0.5,
              px: 1, py: 0.5, borderRadius: 1, border: '1px solid', borderColor: 'divider',
              bgcolor: 'background.default', cursor: 'default',
            }}>
              <HostIcon sx={{ fontSize: 16, color: 'text.secondary' }} />
              <Typography variant="caption" noWrap sx={{ color: 'text.secondary' }}>
                {host ? host.location : 'locating…'}
              </Typography>
            </Box>
          </Tooltip>

          <Box sx={{ display: { xs: 'none', lg: 'flex' }, alignItems: 'center', gap: 2, mx: 1 }}>
            <Box sx={{ width: 90 }}>
              <Box sx={{ display: 'flex', justifyContent: 'space-between' }}>
                <Typography variant="caption" color="text.secondary">Memory</Typography>
                <Typography variant="caption" color="text.secondary" sx={{ fontVariantNumeric: 'tabular-nums' }}>{memoryPct}%</Typography>
              </Box>
              <LinearProgress
                variant="determinate" value={memoryPct}
                color={memoryPct >= 85 ? 'error' : memoryPct >= 65 ? 'warning' : 'primary'}
                sx={{ height: 4 }}
              />
            </Box>
            <Box sx={{ width: 90 }} data-testid="header-disk">
              <Box sx={{ display: 'flex', justifyContent: 'space-between' }}>
                <Typography variant="caption" color="text.secondary">Disk</Typography>
                <Typography variant="caption" color="text.secondary" sx={{ fontVariantNumeric: 'tabular-nums' }}>{diskPct}%</Typography>
              </Box>
              <LinearProgress
                variant="determinate" value={diskPct}
                color={diskPct >= 90 ? 'error' : diskPct >= 75 ? 'warning' : 'primary'}
                sx={{ height: 4 }}
              />
            </Box>
          </Box>

          {/* !job.external: job.running turning true can mean a DIFFERENT
             account's job (webui.py's /api/job falls back to a system-wide
             ps scan when this account's own slot is idle -- see JobStatus's
             own comment). Progress/notification text above stays visible
             either way (useful, harmless), but the interrupt control itself
             must not offer to stop a job this account never started. */}
          {jobRunning && !job?.external && (
            <Tooltip title="Interrupt the running job">
              <IconButton color="error" onClick={handleInterrupt}>
                <InterruptIcon />
              </IconButton>
            </Tooltip>
          )}
          {(() => {
            const items: { text: string; to?: string }[] = []
            if (jobRunning) items.push({ text: `${job!.name} is running (${progressIndeterminate ? 'in progress' : `${progressPct}%`})` })
            if (memoryPct >= 85) items.push({ text: `Memory at ${memoryPct}% — approaching the limit` })
            for (const o of owed) {
              if (o.uncopyable) {
                const ex = o.uncopyableExamples ?? []
                items.push({
                  to: `/migrations/${o.accountId}`,
                  text: `${o.targetDomain}: ${o.uncopyable.toLocaleString()} file${o.uncopyable === 1 ? '' : 's'} Bitport `
                    + `can't move — do ${o.uncopyable === 1 ? 'it' : 'them'} by hand (${ex.join(', ')}${o.uncopyable > ex.length ? ', …' : ''}).`,
                })
              }
              if (!o.shares) continue
              items.push({
                to: `/migrations/${o.accountId}`,
                // The target domain, not the account's name: two migrations run by one
                // "Administrator" read identically.
                text: `${o.targetDomain}: ${o.shares.toLocaleString()} share${o.shares === 1 ? '' : 's'} waiting for `
                  + `${o.colleagues.toLocaleString()} colleague${o.colleagues === 1 ? '' : 's'} with no target account yet `
                  + `(${o.examples.join(', ')}${o.colleagues > o.examples.length ? ', …' : ''}). `
                  + 'They are granted automatically once those colleagues are migrated.',
              })
            }
            return (
              <>
                <Badge badgeContent={items.length} color="error" invisible={items.length === 0}>
                  <IconButton color="inherit" onClick={(e) => setNotifAnchor(e.currentTarget)} aria-label="Notifications">
                    <NotificationsIcon />
                  </IconButton>
                </Badge>
                <Menu
                  anchorEl={notifAnchor}
                  open={Boolean(notifAnchor)}
                  onClose={() => setNotifAnchor(null)}
                  anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
                  transformOrigin={{ vertical: 'top', horizontal: 'right' }}
                >
                  <Box sx={{ px: 2, py: 1, minWidth: 260 }}>
                    <Typography variant="body2" sx={{ fontWeight: 700 }}>Notifications</Typography>
                  </Box>
                  <Divider />
                  {items.length === 0 ? (
                    <MenuItem disabled>Nothing to report</MenuItem>
                  ) : items.map((it) => (
                    <MenuItem key={it.text} data-testid={it.to ? 'notif-owed' : undefined}
                              onClick={() => { setNotifAnchor(null); if (it.to) navigate(it.to) }}
                              sx={{ whiteSpace: 'normal', maxWidth: 360 }}>
                      {it.text}
                    </MenuItem>
                  ))}
                </Menu>
              </>
            )
          })()}
          <Tooltip title={darkMode ? 'Switch to light mode' : 'Switch to dark mode'}>
            <IconButton onClick={toggleDarkMode} color="inherit">
              {darkMode ? <LightModeIcon /> : <DarkModeIcon />}
            </IconButton>
          </Tooltip>
          <Tooltip title={account ? `${account.name} (${account.email})` : 'Loading…'}>
            <IconButton onClick={(e) => setProfileAnchor(e.currentTarget)} sx={{ p: 0.25 }}>
              <Avatar sx={{ width: 32, height: 32, bgcolor: 'primary.main', fontWeight: 700 }}>
                {(account?.name || '?').charAt(0).toUpperCase()}
              </Avatar>
            </IconButton>
          </Tooltip>
          <Menu
            anchorEl={profileAnchor}
            open={Boolean(profileAnchor)}
            onClose={() => setProfileAnchor(null)}
            anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
            transformOrigin={{ vertical: 'top', horizontal: 'right' }}
          >
            <Box sx={{ px: 2, py: 1.25, minWidth: 200 }}>
              <Typography variant="body2" sx={{ fontWeight: 700 }}>{account?.name || 'Loading…'}</Typography>
              <Typography variant="caption" color="text.secondary">{account?.email}</Typography>
            </Box>
            <Divider />
            <MenuItem onClick={() => { setProfileAnchor(null); navigate('/settings') }}>
              <ListItemIcon><SettingsIcon fontSize="small" /></ListItemIcon>
              Settings
            </MenuItem>
            <MenuItem onClick={() => { setProfileAnchor(null); navigate('/help') }}>
              <ListItemIcon><HelpIconNav fontSize="small" /></ListItemIcon>
              Help &amp; documentation
            </MenuItem>
            <Divider />
            <MenuItem onClick={handleSignOut} sx={{ color: 'error.main' }}>
              <ListItemIcon><Logout fontSize="small" color="error" /></ListItemIcon>
              Sign out
            </MenuItem>
          </Menu>
        </Toolbar>
      </AppBar>
      <Box component="nav" sx={{ width: isDesktop ? (sidebarOpen ? 260 : 72) : 0, flexShrink: { md: 0 } }}>
        {isDesktop ? (
          <Drawer
            variant="permanent"
            open={sidebarOpen}
            sx={{
              width: sidebarOpen ? 260 : 72,
              flexShrink: 0,
              '& .MuiDrawer-paper': {
                width: sidebarOpen ? 260 : 72,
                boxSizing: 'border-box',
                borderRight: '1px solid',
                borderColor: 'divider',
                bgcolor: 'background.paper',
                transition: theme.transitions.create('width', { easing: theme.transitions.easing.sharp, duration: 200 }),
              },
            }}
          >
            {drawerContent}
          </Drawer>
        ) : (
          <Drawer
            variant="temporary"
            open={mobileOpen}
            onClose={handleDrawerToggle}
            ModalProps={{ keepMounted: true }}
            sx={{
              '& .MuiDrawer-paper': { width: 260, boxSizing: 'border-box' },
            }}
          >
            {drawerContent}
          </Drawer>
        )}
      </Box>
      <Box
        component="main"
        sx={{
          flexGrow: 1,
          p: { xs: 1.5, sm: 3 },
          pt: { xs: 9, sm: 10 },
          // Nothing on this page should ever cause the page itself to
          // scroll sideways -- a wide table/log is its own overflow
          // container (TableContainer, or an explicit overflowX box), not
          // this one. Guarding it here catches anything that slips through.
          overflowX: 'hidden',
          maxWidth: '100vw',
          transition: theme.transitions.create('margin', { easing: theme.transitions.easing.sharp, duration: 200 }),
          minHeight: '100vh',
          bgcolor: 'background.default',
        }}
      >
        {children}
      </Box>
    </Box>
  )
}

export default Layout
