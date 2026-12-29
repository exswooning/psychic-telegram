import React, { useCallback, useEffect, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import {
  Alert, Box, Button, Chip, CircularProgress, IconButton, LinearProgress,
  Paper, Stack, Typography,
} from '@mui/material'
import {
  Refresh as RefreshIcon, ArrowForward as ArrowIcon,
  AddCircleOutline as NewIcon, ExpandMore as ExpandIcon,
} from '@mui/icons-material'
import { fetchMigrations, MigrationRow } from '@/api/controlPlane'
import LinkDomainsDialog from '@/components/LinkDomainsDialog'
import { appLink, workspaceUI } from '@/workspace'
import { chooseMigration } from '@/api/migration'
import { ownName } from '@/utils/accountLabel'
import { spokenDay, spokenTime } from '@/utils/formatters'
import { rowState } from './WorkspaceHome.model'

/**
 * Migrations — every tenant pair, and what each one is doing.
 *
 * Counts, never a single percentage. DONE / RUNNING / FAILED / PENDING
 * coexist in every real batch, and averaging them is the one thing tui.py's
 * design notes say never to do: a run that is 60% done and 40% failed is not
 * 60% of a migration. The bar below shows only what finished, with the other
 * states named beside it rather than folded in.
 */

const Counts: React.FC<{ row: MigrationRow }> = ({ row }) => {
  const p = row.progress
  return (
    <Stack direction="row" spacing={1} sx={{ flexWrap: 'wrap', gap: 0.5 }}>
      <Chip size="small" variant="outlined" color="success"
            label={`${p.done.toLocaleString()} migrated`} />
      {p.running > 0 && (
        <Chip size="small" variant="outlined" color="primary"
              label={`${p.running.toLocaleString()} being migrated`} />
      )}
      {p.pending > 0 && (
        <Chip size="small" variant="outlined"
              label={`${p.pending.toLocaleString()} waiting`} />
      )}
      {p.failed > 0 && (
        <Chip size="small" color="error"
              label={`${p.failed.toLocaleString()} not finished`} />
      )}
      {!!p.blocked && <Chip size="small" color="warning" label={`${p.blocked.toLocaleString()} ${p.blocked === 1 ? 'needs' : 'need'} you`} />}
    </Stack>
  )
}

/** The client's own name first, when it has one that says more than its two domains. */
const Names: React.FC<{ row: MigrationRow }> = ({ row }) => {
  const own = ownName(row.accountName, row.sourceDomain, row.targetDomain)
  const sx = { fontWeight: own ? 400 : 700, fontSize: 15, color: own ? 'text.secondary' : undefined }
  return (
    <>
      {own && <Typography sx={{ fontWeight: 700, fontSize: 16 }}>{own}</Typography>}
      <Typography sx={sx}>{row.sourceDomain || 'old Workspace not chosen'}</Typography>
      <ArrowIcon fontSize="small" color="disabled" />
      <Typography sx={sx}>{row.targetDomain || 'new Workspace not chosen'}</Typography>
    </>
  )
}

/** A client whose migration was approved as finished: when it ran, how much, and until when Bitport can still get in. */
const PastClient: React.FC<{ row: MigrationRow }> = ({ row }) => {
  const navigate = useNavigate()
  const p = row.progress, from = spokenDay(row.firstRunAt), to = spokenDay(row.lastRunAt)
  const go = (path: string) => (e: React.MouseEvent) => { e.stopPropagation(); navigate(path) }
  return (
    <Paper variant="outlined" data-testid={`migration-${row.accountId}`} onClick={go(`/migrations/${row.accountId}?tab=history`)}
           sx={{ p: 2, cursor: 'pointer', '&:hover': { borderColor: 'primary.main' } }}>
      <Stack direction="row" alignItems="center" spacing={1} useFlexGap flexWrap="wrap" sx={{ mb: 0.5 }}>
        <Names row={row} />
        <Chip size="small" color="success" variant="outlined" label="Finished" data-testid={`state-${row.accountId}`} />
        <Box sx={{ ml: 'auto', whiteSpace: 'nowrap' }}>
          <Button size="small" onClick={go(`/report?account=${row.accountId}`)}>Report</Button>{' '}
          <Button size="small" variant="outlined" onClick={go(`/migrations/${row.accountId}?tab=history`)}>History and access</Button>
        </Box>
      </Stack>
      <Typography variant="body2" color="text.secondary">
        {from && `${from === to ? `Ran on ${from}` : `Ran ${from} to ${to}`} · `}
        {p.done.toLocaleString()} of {p.users.toLocaleString()} {p.users === 1 ? 'person' : 'people'} · {p.items.toLocaleString()} items migrated
      </Typography>
      <Typography variant="body2" color="text.secondary">
        Approved on {spokenDay(row.approvedAt)}.{' '}
        {row.accessRemovedAt ? `Bitport's access was removed on ${spokenDay(row.accessRemovedAt)}. The records stay here.`
          : row.accessEndsAt ? `Bitport keeps its access until ${spokenDay(row.accessEndsAt)}.` : ''}
      </Typography>
    </Paper>
  )
}

export const Migrations: React.FC = () => {
  const navigate = useNavigate()
  const [rows, setRows] = useState<MigrationRow[]>([])
  const [maxConcurrent, setMaxConcurrent] = useState(1)
  const [activeTotal, setActiveTotal] = useState(0)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  // The pair lands on the migration this browser is on, so New migration (NewMigrationDialog) opens an empty one first and
  // comes back here with ?link=1. From this button it replaced the pair of whichever client was being viewed.
  const [params, setParams] = useSearchParams()
  const [linkOpen, setLinkOpen] = useState(params.get('link') === '1')

  const refresh = useCallback(() => {
    setLoading(true)
    fetchMigrations()
      .then((r) => {
        setRows(r.migrations)
        setMaxConcurrent(r.maxConcurrent)
        setActiveTotal(r.activeTotal)
        setError('')
      })
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
      .finally(() => setLoading(false))
  }, [])

  useEffect(() => {
    refresh()
    // Fast enough to feel live on a running migration, slow enough that a
    // page left open overnight is not a load generator.
    const t = window.setInterval(refresh, 5000)
    return () => window.clearInterval(t)
  }, [refresh])

  const atCapacity = activeTotal >= maxConcurrent
  const pairs = rows.filter((r) => r.sourceDomain || r.targetDomain)
    .sort((a, b) => Number(b.running) - Number(a.running) || b.progress.users - a.progress.users)
  // Approved ones are past, unless something runs on them again.
  const past = pairs.filter((r) => r.approvedAt && !r.running)
    .sort((a, b) => (b.approvedAt ?? '').localeCompare(a.approvedAt ?? ''))
  const current = pairs.filter((r) => !past.includes(r))
  // Opened for a client, never set up (an admin's login has no owner). Not a row, but findable: New migration makes one first.
  const unset = rows.filter((r) => r.ownerId && !r.sourceDomain && !r.targetDomain)

  return (
    <Box sx={{ p: 3 }}>
      <Stack direction="row" alignItems="center" spacing={1} useFlexGap flexWrap="wrap" sx={{ mb: 0.5 }}>
        <Typography variant="h5" sx={{ fontWeight: 700 }}>Migrations</Typography>
        {loading && <CircularProgress size={16} />}
        <Box sx={{ flex: 1 }} />
        <Button size="small" variant="contained" startIcon={<NewIcon />}
                data-testid="new-migration"
                onClick={() => (workspaceUI ? setParams((p) => { p.set('new', '1'); return p }) : setLinkOpen(true))}>
          New migration
        </Button>
        <Button size="small" variant="outlined" data-testid="other-services"
                onClick={() => navigate('/services')}>
          Other services
        </Button>
        <Button size="small" variant="outlined" onClick={() => navigate('/history')}>
          History
        </Button>
        <LinkDomainsDialog title="Pair two Workspaces" open={linkOpen}
                           onClose={() => { setLinkOpen(false); setParams((p) => { p.delete('link'); return p }, { replace: true }) }}
                           onLinked={refresh} />
        <IconButton size="small" onClick={refresh} aria-label="refresh">
          <RefreshIcon fontSize="small" />
        </IconButton>
      </Stack>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 3 }}>
        Every client and how far their migration is. Up to {maxConcurrent} can run at once.
      </Typography>

      {error && <Alert severity="error" sx={{ mb: 2 }}>{error}</Alert>}

      {atCapacity && (
        <Alert severity="info" sx={{ mb: 2 }} data-testid="at-capacity">
          {activeTotal} of {maxConcurrent} are running, which is the most at once. Another can start when one finishes.
        </Alert>
      )}

      {pairs.length + unset.length === 0 && !loading && (
        <Paper variant="outlined" sx={{ p: 3 }}>
          <Typography variant="body2" color="text.secondary"
                      data-testid="no-migrations">
            No migrations yet. Press New migration to set up the first one.
          </Typography>
        </Paper>
      )}

      {past.length > 0 && current.length > 0 && <Typography variant="h6" component="h2" sx={{ mb: 1 }}>Current clients</Typography>}
      <Stack spacing={2}>
        {/* Running first, then the biggest; an account with no pair (an admin login, a half-made setup) is not a
            migration and was a "— → —, 0 of 0 users" row (14 Dec 2026). */}
        {current.map((row) => {
          const p = row.progress
          const pct = p.users ? Math.round(100 * p.done / p.users) : 0
          const at = rowState(row)
          return (
            <Paper key={row.accountId} variant="outlined"
                   data-testid={`migration-${row.accountId}`}
                   sx={{ p: 2, cursor: 'pointer',
                         '&:hover': { borderColor: 'primary.main' } }}
                   onClick={() => navigate(`/migrations/${row.accountId}`)}>
              <Stack direction="row" alignItems="center" spacing={1} useFlexGap flexWrap="wrap" sx={{ mb: 1 }}>
                <Names row={row} />
                <Chip size="small" color={at.tone} variant={row.running ? 'filled' : 'outlined'} label={at.word} data-testid={`state-${row.accountId}`} />
                <Box sx={{ ml: 'auto', display: 'flex', alignItems: 'center', gap: 1 }}>
                {/* Straight to "who to migrate": every user, or the ones you choose. Not on one that is finished. */}
                {!row.approvedAt && <Button size="small" variant="outlined" data-testid={`migrate-${row.accountId}`}
                        disabled={row.running}
                        onClick={(e) => { e.stopPropagation(); navigate(`/migrations/${row.accountId}?run=full`) }}>
                  {at.tone === 'warning' ? 'Carry on…' : 'Migrate…'}
                </Button>}
                <ExpandIcon fontSize="small" color="disabled"
                            sx={{ transform: 'rotate(-90deg)' }} />
                </Box>
              </Stack>

              {/* Only what FINISHED drives the bar. Folding failures into it
                  would make a half-failed run look half-done, which is the
                  one reading that stops anyone investigating. */}
              <LinearProgress variant="determinate" value={pct}
                              sx={{ mb: 1, borderRadius: 1, height: 6 }} />

              <Stack direction="row" alignItems="center" spacing={2}
                     sx={{ flexWrap: 'wrap', gap: 1 }}>
                <Typography variant="caption" color="text.secondary"
                            data-testid={`users-${row.accountId}`}>
                  {p.done.toLocaleString()} of {p.users.toLocaleString()} {p.users === 1 ? 'person' : 'people'}
                </Typography>
                <Counts row={row} />
                {row.firstRunAt && <Typography variant="caption" color="text.secondary">
                  Started {spokenDay(row.firstRunAt)} · last run: {spokenTime(row.lastRunAt)}
                </Typography>}
                <Box sx={{ flex: 1 }} />
                {/* Items, given the weight the user counts used to have.
                    Users are the wrong unit to watch here: one takes hours,
                    so those chips sit still for a whole afternoon while
                    hundreds of thousands of items move. Live, this row read
                    17 users done across two days beside 457,385 items
                    migrated -- with the moving number set in muted caption
                    text at the far right and the static one in chips, a
                    working migration was reported as making no progress.
                    Same data, opposite emphasis. */}
                <Stack alignItems="flex-end" data-testid={`items-${row.accountId}`}>
                  <Typography sx={{ fontWeight: 700, fontSize: 18,
                                    lineHeight: 1.2,
                                    fontVariantNumeric: 'tabular-nums' }}>
                    {p.items.toLocaleString()}
                  </Typography>
                  <Typography variant="caption" color="text.secondary">
                    items migrated
                    {p.itemsFailed > 0
                      && ` · ${p.itemsFailed.toLocaleString()} failed`}
                  </Typography>
                </Stack>
              </Stack>
            </Paper>
          )
        })}
      </Stack>

      {past.length > 0 && (
        <Box component="section" aria-labelledby="past-clients" sx={{ mt: current.length ? 4 : 0 }} data-testid="past-clients">
          <Typography variant="h6" component="h2" id="past-clients" sx={{ mb: 1 }}>Past clients</Typography>
          <Stack spacing={1.5}>{past.map((row) => <PastClient key={row.accountId} row={row} />)}</Stack>
        </Box>
      )}

      {unset.length > 0 && (
        <Box sx={{ mt: 3 }} data-testid="not-set-up">
          <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>Not set up yet. Open one to carry on with it.</Typography>
          <Stack direction="row" sx={{ flexWrap: 'wrap', gap: 1 }}>
            {unset.map((r) => (
              <Button key={r.accountId} size="small" variant="outlined"
                      onClick={() => { chooseMigration(r.accountId); window.location.assign(appLink(`/start?account=${r.accountId}`)) }}>
                {r.accountName || `Migration ${r.accountId}`}
              </Button>
            ))}
          </Stack>
        </Box>
      )}
    </Box>
  )
}

export default Migrations
