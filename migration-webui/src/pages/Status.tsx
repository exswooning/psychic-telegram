/**
 * Status: where this migration stands, in plain words -- progress, what is under way, what needs a second pass. It says
 * what has MOVED, never how (no copy method, no limits, no batches); those, for an operator only, are the collapsed
 * "Operator details" at the bottom, sent by the server to a superadmin alone. Every number is a count of the account's own
 * records, and it gives no dates for what has not happened yet.
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react'
import { Link as RouterLink, useSearchParams } from 'react-router-dom'
import {
  Accordion, AccordionDetails, AccordionSummary, Alert, Box, Button, Chip, IconButton, Paper, Stack, Table, TableBody,
  TableCell, TableHead, TableRow, TextField, Typography,
} from '@mui/material'
import { ExpandMore as ExpandIcon, Refresh as RefreshIcon } from '@mui/icons-material'
import { spokenTime } from '@/utils/formatters'
import { fetchMe, fetchStatus, migrationOf, StatusCheck, StatusStage, StatusView } from '@/api/controlPlane'

const when = (iso: string | null | undefined) => spokenTime(iso)
const n = (v: number) => v.toLocaleString()

const HEADLINE_COLOR = { approved: 'success', all_moved: 'success', attention: 'warning', on_track: 'info', empty: 'default' } as const
const HEADLINE_WORD = { approved: 'Finished', all_moved: 'Everyone is migrated', attention: 'Stopped', on_track: 'Under way', empty: 'Not started' } as const
const STAGE_WORD = { done: 'Done', active: 'In progress', next: 'Up next' } as const

export const Ring: React.FC<{ done: number; total: number }> = ({ done, total }) => {
  const pct = total ? Math.round((done / total) * 100) : 0
  const c = 2 * Math.PI * 54
  return (
    <svg width="132" height="132" viewBox="0 0 132 132" role="img"
         aria-label={`${done} of ${total} people have all their files migrated`}>
      <circle cx="66" cy="66" r="54" fill="none" stroke="#e2e8f0" strokeWidth="12" />
      <circle cx="66" cy="66" r="54" fill="none" stroke="#0f766e" strokeWidth="12" strokeLinecap="round"
              strokeDasharray={`${(c * pct) / 100} ${c}`} transform="rotate(-90 66 66)" />
      <text x="66" y="64" textAnchor="middle" fontSize="28" fontWeight="700" fill="#0f172a">{pct}%</text>
      <text x="66" y="84" textAnchor="middle" fontSize="11" fill="#475569">files migrated</text>
    </svg>
  )
}

const StageCard: React.FC<{ s: StatusStage }> = ({ s }) => (
  <Paper variant="outlined" sx={{ p: 1.5, borderColor: s.state === 'active' ? 'primary.main' : undefined,
                                  borderWidth: s.state === 'active' ? 2 : 1 }} data-testid={`stage-${s.key}`}>
    <Typography variant="caption" color={s.state === 'done' ? 'success.main' : s.state === 'active' ? 'primary' : 'text.secondary'}
                sx={{ fontWeight: 600 }}>{STAGE_WORD[s.state]}</Typography>
    <Typography sx={{ fontWeight: 600 }}>{s.title}</Typography>
    {s.total > 1 && <Typography variant="body2">{n(s.done)} of {n(s.total)}</Typography>}
    {s.detail && <Typography variant="caption" color="text.secondary">{s.detail}</Typography>}
  </Paper>
)

const CHECK_COLOR: Record<string, 'success' | 'warning' | 'default'> = { Matches: 'success', 'Needs a look': 'warning' }
const CHECK_ORDER: Record<string, number> = { 'Needs a look': 0, 'Not checked yet': 1, Matches: 2 }
const PAGE = 50

/** The newest one-to-one comparison: how many accounts match exactly, what you accepted, and what is left, by kind. */
const CheckPanel: React.FC<{ c: StatusCheck; onAccounts: () => void }> = ({ c, onAccounts }) => (
  <Paper variant="outlined" sx={{ p: 2, mb: 2 }} data-testid="check-panel">
    <Stack direction="row" alignItems="baseline" spacing={1} flexWrap="wrap" useFlexGap>
      <Typography variant="subtitle1" sx={{ fontWeight: 600, flexGrow: 1 }}>
        {n(c.atParity)} of {n(c.users)} people match exactly
      </Typography>
      <Typography variant="caption" color="text.secondary">Compared {when(c.asOf)}</Typography>
    </Stack>
    <Typography variant="body2" color="text.secondary" sx={{ mb: c.left.length ? 1.5 : 0 }}>
      Every file, email, event, contact and task was opened on both sides.
      {c.accepted ? ` ${n(c.accepted)} difference${c.accepted === 1 ? '' : 's'} you accepted are counted as matching.` : ''}
      {c.theirs ? ` ${n(c.theirs)} item${c.theirs === 1 ? ' was' : 's were'} changed by people in their new accounts since, and ${c.theirs === 1 ? 'stays as they left it' : 'stay as they left them'}.` : ''}
      {c.notChecked.length ? ` Not checked since their last change: ${c.notChecked.join(', ')}.` : ''}
      {!c.left.length && !c.notChecked.length ? ' Nothing is left.' : ''}
    </Typography>
    {c.left.length > 0 && (
      <Table size="small" aria-label="What is left">
        <TableHead><TableRow><TableCell>What is left</TableCell><TableCell align="right">Items</TableCell>
          <TableCell>People</TableCell><TableCell>Who acts</TableCell></TableRow></TableHead>
        <TableBody>
          {c.left.map((k) => (
            <TableRow key={k.kind}>
              <TableCell>{k.title}</TableCell>
              <TableCell align="right">{n(k.items)}</TableCell>
              <TableCell>{k.accounts.slice(0, 8).join(', ')}{k.accounts.length > 8 ? ` and ${k.accounts.length - 8} more` : ''}</TableCell>
              <TableCell><Chip size="small" label={k.who} color={k.who === 'Needs you' ? 'warning' : 'default'} /></TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    )}
    {c.left.length > 0 && <Chip size="small" clickable label="Show these people" onClick={onAccounts} sx={{ mt: 1 }} />}
  </Paper>
)

const Chart: React.FC<{ points: StatusView['progress']; total: number }> = ({ points, total }) => {
  if (points.length < 2) return <Typography variant="body2" color="text.secondary">Not enough history to draw yet.</Typography>
  const t0 = Date.parse(points[0].at), t1 = Date.parse(points[points.length - 1].at)
  const x = (at: string) => 40 + ((Date.parse(at) - t0) / Math.max(1, t1 - t0)) * 520
  const y = (v: number) => 170 - (v / Math.max(1, total)) * 150
  return (
    <svg viewBox="0 0 580 205" style={{ width: '100%', height: 'auto' }} role="img"
         aria-label={`People with all files migrated rose to ${points[points.length - 1].done} of ${total}`}>
      <g stroke="#e2e8f0"><line x1="40" y1="20" x2="560" y2="20" /><line x1="40" y1="170" x2="560" y2="170" /></g>
      <g fill="#475569" fontSize="11"><text x="6" y="24">{total}</text><text x="6" y="174">0</text>
        <text x="40" y="195">{new Date(t0).toLocaleDateString()}</text>
        <text x="560" y="195" textAnchor="end">{new Date(t1).toLocaleDateString()}</text></g>
      <polyline fill="none" stroke="#0f766e" strokeWidth="2.5" strokeLinejoin="round"
                points={points.map((p) => `${x(p.at)},${y(p.done)}`).join(' ')} />
    </svg>
  )
}

export const Status: React.FC = () => {
  const [params] = useSearchParams()
  const asked = Number(params.get('account')) || undefined
  const [accountId, setAccountId] = useState<number | undefined>(asked)
  const [view, setView] = useState<StatusView | null>(null)
  const [error, setError] = useState('')
  const [q, setQ] = useState('')
  const [only, setOnly] = useState('All')
  const [all, setAll] = useState(false)

  useEffect(() => {
    if (accountId) return
    fetchMe().then((m) => setAccountId(migrationOf(m))).catch((e) => setError(e instanceof Error ? e.message : String(e)))
  }, [accountId])

  const load = useCallback(() => {
    if (!accountId) return
    fetchStatus(accountId).then((v) => { setView(v); setError('') })
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
  }, [accountId])
  useEffect(() => { load(); const t = setInterval(load, 30_000); return () => clearInterval(t) }, [load])

  // One set of filters: by check result when the account has been compared, then by move status.
  const statuses = useMemo(() => ['All', ...Array.from(new Set((view?.accountList ?? []).flatMap(
    (a) => [a.check, a.status]).filter((x): x is string => !!x)))], [view])
  const rows = useMemo(() => (view?.accountList ?? []).filter(
    (a) => (only === 'All' || a.status === only || a.check === only) && (!q.trim() || a.user.toLowerCase().includes(q.trim().toLowerCase())))
    .sort((a, b) => (CHECK_ORDER[a.check ?? ''] ?? 3) - (CHECK_ORDER[b.check ?? ''] ?? 3)),
  [view, only, q])

  if (!view) {
    return error ? <Alert severity="error">{error}</Alert> : <Typography color="text.secondary">Loading…</Typography>
  }
  if (view.headline.state === 'empty') {
    return (
      <Paper variant="outlined" sx={{ p: 3 }} data-testid="status-empty">
        <Typography variant="h6" sx={{ fontWeight: 700 }}>Nothing has been migrated for this client yet</Typography>
        <Typography color="text.secondary" sx={{ mb: 2 }}>
          Pick a client at the top, or open the list of migrations.
        </Typography>
        <Button component={RouterLink} to="/migrations" variant="contained">Open migrations</Button>
      </Paper>
    )
  }
  const files = view.stages.find((s) => s.key === 'files')
  const inner = view.internal
  return (
    <Box>
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 0.5 }}>
        <Typography variant="h5" sx={{ fontWeight: 700, flexGrow: 1 }}>Status</Typography>
        <Button component={RouterLink} to={`/simple?account=${accountId}`} size="small">Simple view</Button>
        <Typography variant="caption" color="text.secondary">Updated {when(view.generatedAt)}</Typography>
        <IconButton size="small" onClick={load} aria-label="refresh"><RefreshIcon fontSize="small" /></IconButton>
      </Stack>
      {error && <Alert severity="error" sx={{ mb: 2 }}>{error}</Alert>}

      <Paper variant="outlined" sx={{ p: 2, mb: 2 }}>
        <Stack direction="row" spacing={3} alignItems="center" flexWrap="wrap" useFlexGap>
          <Ring done={files?.done ?? 0} total={files?.total ?? 0} />
          <Box sx={{ flex: '1 1 320px', minWidth: 0 }}>
            <Chip size="small" color={HEADLINE_COLOR[view.headline.state]} label={HEADLINE_WORD[view.headline.state]} sx={{ mb: 1 }} />
            <Typography variant="h6" sx={{ fontWeight: 700 }}>
              {view.source && view.target ? `${view.source} to ${view.target}` : 'This migration'}
            </Typography>
            <Typography>{view.headline.text}</Typography>
            <Typography variant="body2" color="text.secondary">
              {n(view.accounts.moved)} of {n(view.accounts.total)} people migrated
              {view.accounts.running ? `, ${n(view.accounts.running)} being migrated now` : ''}.
            </Typography>
          </Box>
        </Stack>
      </Paper>

      <Box sx={{ display: 'grid', gap: 1.5, gridTemplateColumns: 'repeat(auto-fit, minmax(170px, 1fr))', mb: 2 }}>
        {view.stages.map((s) => <StageCard key={s.key} s={s} />)}
      </Box>

      <Box sx={{ display: 'grid', gap: 1.5, gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', mb: 2 }}>
        {([['Files migrated', view.counts.files], ['Folders migrated', view.counts.folders],
           ['Emails in the new mailboxes', view.counts.emails]] as const).map(([label, v]) => (
          <Paper key={label} variant="outlined" sx={{ p: 1.5 }}>
            <Typography variant="caption" color="text.secondary">{label}</Typography>
            <Typography variant="h5" sx={{ fontWeight: 700 }}>{n(v)}</Typography>
          </Paper>
        ))}
      </Box>

      {view.check && <CheckPanel c={view.check} onAccounts={() => { setOnly('Needs a look'); setAll(true) }} />}

      {view.attention.length > 0 && view.headline.state !== 'approved' && (
        <Alert severity="warning" sx={{ mb: 2 }} data-testid="attention">
          {view.attention.slice(0, 10).map((a) => <Typography key={a.user} variant="body2"><b>{a.user}</b>: {a.note}</Typography>)}
          {view.attention.length > 10 && <Typography variant="body2">and {n(view.attention.length - 10)} more</Typography>}
        </Alert>
      )}

      <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 2, mb: 2 }}>
        <Paper variant="outlined" sx={{ p: 2, flex: '2 1 420px', minWidth: 0 }}>
          <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>People migrated over time</Typography>
          <Chart points={view.progress} total={view.accounts.total} />
        </Paper>
        <Paper variant="outlined" sx={{ p: 2, flex: '1 1 280px', minWidth: 0 }}>
          <Typography variant="subtitle1" sx={{ fontWeight: 600, mb: 1 }}>Recent activity</Typography>
          {view.activity.length === 0 && <Typography variant="body2" color="text.secondary">Nothing yet.</Typography>}
          <Stack spacing={1}>
            {view.activity.map((a, i) => (
              <Typography key={i} variant="body2"><b>{when(a.at)}</b> &nbsp;{a.text}</Typography>
            ))}
          </Stack>
        </Paper>
      </Box>

      <Paper variant="outlined" sx={{ p: 2, mb: 2 }}>
        <Stack direction="row" alignItems="center" spacing={1} flexWrap="wrap" useFlexGap sx={{ mb: 1 }}>
          <Typography variant="subtitle1" sx={{ fontWeight: 600, flexGrow: 1 }}>People</Typography>
          <TextField size="small" placeholder="Search people" value={q} onChange={(e) => setQ(e.target.value)}
                     inputProps={{ 'aria-label': 'Search people' }} />
        </Stack>
        <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap sx={{ mb: 1 }}>
          {statuses.map((s) => (
            <Chip key={s} label={s} clickable color={only === s ? 'primary' : 'default'}
                  variant={only === s ? 'filled' : 'outlined'} onClick={() => setOnly(s)} />
          ))}
        </Stack>
        <Box sx={{ overflowX: 'auto' }}>
          <Table size="small">
            <TableHead><TableRow><TableCell>Person</TableCell><TableCell>Status</TableCell>
              {view.check && <TableCell>Check</TableCell>}<TableCell>Note</TableCell></TableRow></TableHead>
            <TableBody>
              {rows.slice(0, all ? rows.length : PAGE).map((a) => (
                <TableRow key={a.user} data-testid="account-row">
                  <TableCell sx={{ fontWeight: 600 }}>{a.user}</TableCell><TableCell>{a.status}</TableCell>
                  {view.check && <TableCell>{a.check
                    ? <Chip size="small" label={a.check} color={CHECK_COLOR[a.check] ?? 'default'} variant="outlined" /> : '—'}</TableCell>}
                  <TableCell sx={{ color: 'text.secondary' }}>{a.checkNote || a.note || '—'}</TableCell>
                </TableRow>
              ))}
              {rows.length === 0 && <TableRow><TableCell colSpan={4}>Nobody matches.</TableCell></TableRow>}
            </TableBody>
          </Table>
        </Box>
        {!all && rows.length > PAGE && (
          <Chip clickable label={`Show all ${n(rows.length)}`} onClick={() => setAll(true)} sx={{ mt: 1 }} />
        )}
      </Paper>

      {inner && (
        <Accordion variant="outlined" disableGutters>
          <AccordionSummary expandIcon={<ExpandIcon />}><Typography sx={{ fontWeight: 600 }}>Operator details</Typography></AccordionSummary>
          <AccordionDetails>
            <Typography variant="subtitle2">Running now</Typography>
            <Typography variant="body2" sx={{ mb: 1 }}>
              {inner.jobs.length ? inner.jobs.map((j) => `${j.name} (pid ${j.pid}, since ${when(j.startedAt)})`).join('; ') : 'Nothing is running.'}
            </Typography>
            <Typography variant="subtitle2">Daily-limit schedule</Typography>
            <Typography variant="body2" sx={{ mb: 1 }}>
              {inner.capSchedule.paused ? 'Paused. ' : ''}
              {inner.capSchedule.wakeAt ? `Sleeping until ${when(inner.capSchedule.wakeAt)}. ` : ''}
              {inner.capSchedule.completeAt ? `Every batch had its turn (${when(inner.capSchedule.completeAt)}). ` : ''}
              Copied in the last 24 h: {inner.capSchedule.copiedGb24h} GB of a {inner.capSchedule.dailyGb} GB budget.
            </Typography>
            {inner.capSchedule.batches.length > 0 && (
              <Table size="small" sx={{ mb: 1 }}>
                <TableHead><TableRow><TableCell>Batch</TableCell><TableCell>Status</TableCell><TableCell>Users</TableCell>
                  <TableCell>Size (GB)</TableCell><TableCell>Tries</TableCell><TableCell>Note</TableCell></TableRow></TableHead>
                <TableBody>
                  {inner.capSchedule.batches.map((b) => (
                    <TableRow key={b.id}><TableCell>{b.name}</TableCell><TableCell>{b.status}</TableCell><TableCell>{b.users}</TableCell>
                      <TableCell>{b.estGb}</TableCell><TableCell>{b.tries}</TableCell><TableCell>{b.note || '—'}</TableCell></TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
            <Typography variant="subtitle2">Open incidents</Typography>
            {inner.incidents.length === 0 && <Typography variant="body2">None.</Typography>}
            {inner.incidents.map((i) => (
              <Typography key={i.id} variant="body2">#{i.id} · {i.severity} · {i.title}</Typography>
            ))}
          </AccordionDetails>
        </Accordion>
      )}
    </Box>
  )
}

export default Status
