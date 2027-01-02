import React, { useCallback, useEffect, useState } from 'react'
import { Alert, Box, Button, Stack, Typography } from '@mui/material'
import { cancelScheduledRun, fetchScheduledRuns, type ScheduledRun } from '@/api/controlPlane'
import { spokenTime } from '@/utils/formatters'

const WORD: Record<string, string> = { PENDING: 'waiting', FAILED: 'not started' }

/** Migrations and catch-ups set for a time: what is waiting, and what became of the last few. Shows nothing
 *  until one exists. */
const ScheduledRuns: React.FC<{ accountId: number }> = ({ accountId }) => {
  const [runs, setRuns] = useState<ScheduledRun[]>([])
  const load = useCallback(() => {
    Promise.resolve().then(() => fetchScheduledRuns(accountId))
      .then((r) => setRuns(r?.runs ?? [])).catch(() => {})
  }, [accountId])
  useEffect(() => { load() }, [load])
  const shown = runs.filter((r) => r.status === 'PENDING' || r.status === 'STARTING' || runs.indexOf(r) < 3)
  if (!shown.length) return null
  return (
    <Box sx={{ mb: 2 }} data-testid="scheduled-runs">
      <Typography variant="subtitle2" sx={{ fontWeight: 600, mb: 0.5 }}>Set to start by themselves</Typography>
      <Stack spacing={0.5}>
        {shown.map((r) => (
          <Alert key={r.id} severity={r.status === 'FAILED' || r.status === 'MISSED' ? 'warning' : 'info'}
                 icon={false} data-testid={`scheduled-${r.id}`}
                 action={r.status === 'PENDING' ? (
                   <Button color="inherit" size="small" onClick={() => cancelScheduledRun(r.id, accountId).then(load).catch(() => {})}>
                     Cancel
                   </Button>) : undefined}>
            <strong>{r.kind === 'delta' ? 'Catch-up' : 'Migration'}, {spokenTime(r.runAt)}</strong>: {WORD[r.status] ?? r.status.toLowerCase()}
            {r.detail && r.status !== 'STARTED' ? ` (${r.detail})` : ''}
          </Alert>
        ))}
      </Stack>
    </Box>
  )
}

export default ScheduledRuns
