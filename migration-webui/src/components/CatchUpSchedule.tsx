import React, { useCallback, useEffect, useState } from 'react'
import { Alert, Button, Paper, Stack, TextField, Typography } from '@mui/material'
import { fetchCatchUp, setCatchUp, type CatchUpSchedule as Schedule } from '@/api/controlPlane'
import { spokenTime } from '@/utils/formatters'

/** "Catch up every N hours": a Delta with split mail, then Google's import, while the client still works in the
 *  old Workspace. It stops by itself at approval or once a domain switch is recorded (catch_up.py).
 *  `onOnce` opens the page's own question for a single one, now or at a set time. */
const CatchUpSchedule: React.FC<{ accountId: number; onOnce: () => void }> = ({ accountId, onOnce }) => {
  const [s, setS] = useState<Schedule | null>(null)
  const [hours, setHours] = useState('0')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const load = useCallback(() => {
    Promise.resolve().then(() => fetchCatchUp(accountId))
      .then((r) => { setS(r); setHours(String(r?.everyHours ?? 0)) }).catch(() => {})
  }, [accountId])
  useEffect(() => { load() }, [load])

  const save = async () => {
    const n = Math.max(0, Math.min(168, Math.round(Number(hours) || 0)))
    setBusy(true); setError(null)
    try {
      const r = await setCatchUp(accountId, n, n ? `catch up every ${n} h (Migration page)` : 'catch-up off (Migration page)')
      if (!r.ok) throw new Error(r.detail || 'not saved')
      load()
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  const on = (s?.everyHours ?? 0) > 0
  return (
    <Paper variant="outlined" sx={{ p: 2, mb: 3 }} data-testid="catch-up">
      <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: on ? 1 : 0 }}>
        <Typography variant="subtitle2" sx={{ fontWeight: 600, flex: 1 }}>Keep the new Workspace up to date</Typography>
        <TextField size="small" type="number" label="Hours between (0 is off)" value={hours} sx={{ width: 190 }}
                   onChange={(e) => setHours(e.target.value)}
                   inputProps={{ min: 0, max: 168, 'data-testid': 'catch-up-hours' }} />
        <Button size="small" variant="outlined" disabled={busy} onClick={save} data-testid="catch-up-save">Save</Button>
      </Stack>
      {s && !on && (
        <Typography variant="body2" color="text.secondary">
          Off. People keep working in the old Workspace until the domain switch. Set 4, for example, and Bitport
          brings over what is new every 4 hours. It stops by itself after the domain switch or your approval.
        </Typography>
      )}
      {on && s?.stopped && <Alert severity="info" data-testid="catch-up-stopped">Stopped: {s.stopped}.</Alert>}
      {on && !s?.stopped && (
        <Typography variant="body2" data-testid="catch-up-state">
          Every {s?.everyHours} hours. Last catch-up: {spokenTime(s?.lastCatchUpAt)}. Next: {spokenTime(s?.nextAt)}.
          {s?.lastResult && !s.lastResult.startsWith('started') ? ` (${s.lastResult})` : ''}
        </Typography>
      )}
      <Button size="small" variant="outlined" sx={{ mt: 1.5 }} onClick={onOnce} data-testid="catch-up-once">Catch up once…</Button>
      {error && <Alert severity="error" sx={{ mt: 1 }}>{error}</Alert>}
    </Paper>
  )
}

export default CatchUpSchedule
