import React, { useCallback, useEffect, useState } from 'react'
import { Alert, Button, Paper, Stack, TextField, Typography } from '@mui/material'
import { fetchCatchUp, setCatchUp, type CatchUpSchedule as Schedule } from '@/api/controlPlane'
import { spokenTime } from '@/utils/formatters'

const EVERY = [0, 0.5, 1, 2, 4, 8, 12, 24]          // hours
const words = (h: number) => h === 0 ? 'Off' : h === 0.5 ? 'Every half hour' : h === 1 ? 'Every hour' : `Every ${h} hours`

/** "Catch up every half hour" to once a day: a Delta with split mail, then Google's import, while the client still works
 *  in the old Workspace. It stops by itself at approval or once a domain switch is recorded (catch_up.py).
 *  `onOnce` opens the page's own question for a single one, now or at a set time. */
const CatchUpSchedule: React.FC<{ accountId: number; onOnce: () => void }> = ({ accountId, onOnce }) => {
  const [s, setS] = useState<Schedule | null>(null)
  const [hours, setHours] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const load = useCallback(() => {
    Promise.resolve().then(() => fetchCatchUp(accountId))
      .then((r) => { setS(r); setHours(r?.everyHours ?? 0) })
      .catch((e: unknown) => setError(`The schedule could not be read: ${e instanceof Error ? e.message : String(e)}`))
  }, [accountId])
  useEffect(() => { load() }, [load])

  const save = async () => {
    setBusy(true); setError(null)
    try {
      const r = await setCatchUp(accountId, hours, `catch-up ${words(hours).toLowerCase()} (Migration page)`)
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
        {/* Until its answer comes, a schedule that is on read "Off" here, and Save would have switched it off. */}
        <TextField select size="small" label="How often" value={hours} sx={{ width: 190 }} disabled={!s}
                   onChange={(e) => setHours(Number(e.target.value))}
                   SelectProps={{ native: true }} InputLabelProps={{ shrink: true }}
                   inputProps={{ 'data-testid': 'catch-up-hours' }}>
          {(EVERY.includes(hours) ? EVERY : [...EVERY, hours].sort((a, b) => a - b)).map((h) => <option key={h} value={h}>{words(h)}</option>)}
        </TextField>
        <Button size="small" variant="outlined" disabled={busy || !s} onClick={save} data-testid="catch-up-save">Save</Button>
      </Stack>
      {s && !on && (
        <Typography variant="body2" color="text.secondary">
          Off. People keep working in the old Workspace until the domain switch. Choose how often Bitport brings over
          what is new. It stops by itself after the domain switch or your approval.
        </Typography>
      )}
      {on && s?.stopped && <Alert severity="info" data-testid="catch-up-stopped">Stopped: {s.stopped}.</Alert>}
      {on && !s?.stopped && (
        <Typography variant="body2" data-testid="catch-up-state">
          {words(s?.everyHours ?? 0)}. Last catch-up: {spokenTime(s?.lastCatchUpAt)}. Next: {spokenTime(s?.nextAt)}.
          {(s?.everyHours ?? 0) < 1 ? ' If one takes longer than that, the next starts right after it.' : ''}
          {s?.lastResult && !s.lastResult.startsWith('started') ? ` (${s.lastResult})` : ''}
        </Typography>
      )}
      <Button size="small" variant="outlined" sx={{ mt: 1.5 }} onClick={onOnce} data-testid="catch-up-once">Catch up once…</Button>
      {error && <Alert severity="error" sx={{ mt: 1 }}>{error}</Alert>}
    </Paper>
  )
}

export default CatchUpSchedule
