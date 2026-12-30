import React, { useCallback, useEffect, useState } from 'react'
import { Link as RouterLink } from 'react-router-dom'
import { Alert, Box, Button, Checkbox, Chip, FormControlLabel, Link, Paper, Table, TableBody, TableCell, TableHead, TableRow, Tooltip, Typography } from '@mui/material'
import { fetchHistory, HistoryRun, HistoryView } from '@/api/controlPlane'
import { describeElapsed } from '@/hooks/useRunningJobs'
import { clientTitle } from '@/utils/accountLabel'
import { spokenTime } from '@/utils/formatters'
import { plainRunDetail, runWords } from '@/utils/runDetail'
import { useFullView } from './WorkspaceContext'

const PAGE = 200

const duration = (r: HistoryRun): string => {
  const start = r.startedAt ? Date.parse(r.startedAt) : NaN
  if (Number.isNaN(start)) return '—'
  const end = r.finishedAt ? Date.parse(r.finishedAt) : Date.now()
  return describeElapsed(Math.max(0, Math.round((end - start) / 1000)))
}

/** rc is a real exit code where one was observed, a negative number for a signal
 *  death -- judged `!= 0`, never `> 0` -- and null where none was ever observed
 *  (a restart mid-run, most often), which must read as unknown, never as clean.
 *  130, 137 and 143 are what a shell reports for one stopped by a signal. */
const Outcome: React.FC<{ r: HistoryRun; full: boolean }> = ({ r, full }) => {
  if (r.running) return <Chip size="small" color="info" label="running" />
  if (r.rc === null) return <Chip size="small" color="warning" variant="outlined" label={full ? 'unknown' : 'not recorded'} />
  if (r.rc === 0) return <Chip size="small" color="success" variant="outlined" label="finished" />
  if (r.rc < 0 && full) return <Chip size="small" color="error" label={`crashed (signal ${-r.rc})`} />
  if (full) return <Chip size="small" color="error" label={`failed (exit ${r.rc})`} />
  return r.rc < 0 || [130, 137, 143].includes(r.rc) ? <Chip size="small" label="stopped" />
    : <Chip size="small" color="warning" label="did not finish" />
}

/**
 * Every run one client has had, or every client's when none is named: migrate, delta, seed, reset, setup, dms... newest
 * first, as far back as the record goes. Runs that only compare or count outnumber the rest two to one, so they wait
 * behind the box; "Show older runs" fetches further back. Catch-ups that ended clean one after another are one row: at
 * one every half hour they would push everything else off the page.
 */
const RunsTable: React.FC<{ accountId?: number }> = ({ accountId }) => {
  const full = useFullView()
  const [asked, setAsked] = useState<boolean | null>(null)
  const checks = asked ?? full
  const [limit, setLimit] = useState(PAGE)
  const [view, setView] = useState<HistoryView | null>(null)
  const [error, setError] = useState('')
  const load = useCallback(() => {
    fetchHistory(accountId, { checks, limit, fold: true }).then((v) => { setView(v); setError('') })
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
  }, [accountId, checks, limit])
  useEffect(() => { load(); const t = setInterval(load, 30_000); return () => clearInterval(t) }, [load])

  const runs = view?.runs ?? []
  const client = (r: HistoryRun) => {
    const c = view?.clients?.[String(r.accountId)]
    return c ? clientTitle(c.name, c.source, c.target) : ''
  }
  const columns = ['What ran', ...(accountId ? [] : ['Client']), 'Started', 'Took', 'Result', ...(full ? ['Detail'] : [])]
  return (
    <Box>
      <FormControlLabel sx={{ mb: 1 }} label="Also show comparisons, counts and repairs"
                        control={<Checkbox size="small" checked={checks} onChange={(e) => { setAsked(e.target.checked); setLimit(PAGE) }} />} />
      {error && <Alert severity="error" sx={{ mb: 2 }}>{error}</Alert>}
      <Paper variant="outlined" sx={{ overflowX: 'auto' }}>
        <Table size="small">
          <TableHead><TableRow>{columns.map((c) => <TableCell key={c}>{c}</TableCell>)}</TableRow></TableHead>
          <TableBody>
            {runs.map((r, i) => (
              <TableRow key={`${r.accountId}-${r.jobName}-${r.pid}-${r.startedAt}-${i}`} hover data-testid={`history-row-${i}`}>
                <TableCell>
                  {full ? <Chip size="small" variant="outlined" label={r.jobName} title={runWords(r.jobName)} /> : runWords(r.jobName)}
                  {(r.times ?? 1) > 1 && <Typography variant="caption" color="text.secondary" component="div">
                    The last of {r.times} since {spokenTime(r.since)}
                  </Typography>}
                </TableCell>
                {!accountId && <TableCell>
                  <Link component={RouterLink} to={`/migrations/${r.accountId}?tab=history`} underline="hover">{client(r)}</Link>
                </TableCell>}
                <TableCell sx={{ whiteSpace: 'nowrap' }} title={r.startedAt ?? undefined}>{spokenTime(r.startedAt)}</TableCell>
                <TableCell sx={{ whiteSpace: 'nowrap', fontVariantNumeric: 'tabular-nums' }}>{duration(r)}</TableCell>
                <TableCell><Outcome r={r} full={full} /></TableCell>
                {full && <TableCell sx={{ maxWidth: 360 }}>
                  {r.detail && <Tooltip title={plainRunDetail(r.detail)}>
                    <Typography variant="body2" color="text.secondary" noWrap>{plainRunDetail(r.detail)}</Typography>
                  </Tooltip>}
                </TableCell>}
              </TableRow>
            ))}
            {!runs.length && !error && <TableRow><TableCell colSpan={columns.length}>
              <Typography variant="body2" color="text.secondary" sx={{ py: 2 }}>{view ? 'Nothing has run yet.' : 'Loading…'}</Typography>
            </TableCell></TableRow>}
          </TableBody>
        </Table>
      </Paper>
      {view?.more && <Button sx={{ mt: 1.5 }} onClick={() => setLimit((n) => n + PAGE)}>Show older runs</Button>}
    </Box>
  )
}

export default RunsTable
