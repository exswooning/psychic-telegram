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

      <Stack spacing={2}>
        {/* Running first, then the biggest; an account with no pair (an admin login, a half-made setup) is not a
            migration and was a "— → —, 0 of 0 users" row (14 Dec 2026). */}
        {pairs.map((row) => {
          const p = row.progress
          const pct = p.users ? Math.round(100 * p.done / p.users) : 0
          const at = rowState(row), own = ownName(row.accountName, row.sourceDomain, row.targetDomain)
          return (
            <Paper key={row.accountId} variant="outlined"
                   data-testid={`migration-${row.accountId}`}
                   sx={{ p: 2, cursor: 'pointer',
                         '&:hover': { borderColor: 'primary.main' } }}
                   onClick={() => navigate(`/migrations/${row.accountId}`)}>
              <Stack direction="row" alignItems="center" spacing={1} useFlexGap flexWrap="wrap" sx={{ mb: 1 }}>
                {/* The client's own name first, when it has one that says more than its two domains. */}
                {own && <Typography sx={{ fontWeight: 700, fontSize: 16 }}>{own}</Typography>}
                <Typography sx={{ fontWeight: own ? 400 : 700, fontSize: 15, color: own ? 'text.secondary' : undefined }}>
                  {row.sourceDomain || 'old Workspace not chosen'}
                </Typography>
                <ArrowIcon fontSize="small" color="disabled" />
                <Typography sx={{ fontWeight: own ? 400 : 700, fontSize: 15, color: own ? 'text.secondary' : undefined }}>
                  {row.targetDomain || 'new Workspace not chosen'}
                </Typography>
                <Chip size="small" color={at.tone} variant={row.running ? 'filled' : 'outlined'} label={at.word} data-testid={`state-${row.accountId}`} />
                <Box sx={{ flex: 1 }} />
                {/* Straight to "who to migrate": every user, or the ones you choose. Not on one that is finished. */}
                {!row.approvedAt && <Button size="small" variant="outlined" data-testid={`migrate-${row.accountId}`}
                        disabled={row.running}
                        onClick={(e) => { e.stopPropagation(); navigate(`/migrations/${row.accountId}?run=full`) }}>
                  {at.tone === 'warning' ? 'Carry on…' : 'Migrate…'}
                </Button>}
                <ExpandIcon fontSize="small" color="disabled"
                            sx={{ transform: 'rotate(-90deg)' }} />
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
