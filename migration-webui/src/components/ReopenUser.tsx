import { useState } from 'react'
import { Alert, Button, Checkbox, FormControlLabel, Paper, Stack, Typography } from '@mui/material'
import { reopenUser } from '@/api/controlPlane'
import { SERVICE_WORDS } from '@/utils/formatters'
import ReasonCodeDialog from './ReasonCodeDialog'

const SERVICES = ['drive', 'gmail', 'calendar', 'contacts', 'tasks', 'chat']

/**
 * Make the next run genuinely look at this person again: some kinds of data, or all of it (back to PENDING). Before this it was
 * an UPDATE on identity_map typed over SSH. The server refuses while a migration runs on the account, and refuses a kind the
 * ledger does not have marked done.
 */
const ReopenUser = ({ email, accountId }: { email: string; accountId?: number }) => {
  const [picked, setPicked] = useState<string[]>([])
  const [asking, setAsking] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [done, setDone] = useState('')
  const what = picked.length ? picked.map((s) => SERVICE_WORDS[s]).join(', ') : 'everything'

  return (
    <Paper variant="outlined" sx={{ p: 2 }} data-testid="reopen-user">
      <Typography variant="h6" component="h2">Something missing for this person?</Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
        A run skips what it has already finished. Ask the next run to look at them again, and it migrates whatever is missing.
        Tick only what to look at, or leave all of it empty for everything.
      </Typography>
      <Stack direction="row" sx={{ flexWrap: 'wrap' }}>
        {SERVICES.map((s) => (
          <FormControlLabel key={s} label={SERVICE_WORDS[s]}
            control={<Checkbox size="small" checked={picked.includes(s)}
                               onChange={() => setPicked((p) => (p.includes(s) ? p.filter((x) => x !== s) : [...p, s]))}
                               inputProps={{ 'data-testid': `reopen-${s}` } as never} />} />
        ))}
      </Stack>
      <Button size="small" variant="outlined" onClick={() => setAsking(true)} data-testid="reopen-go">Look at {what} again</Button>
      {done && <Alert severity="success" sx={{ mt: 1 }} onClose={() => setDone('')}>{done}</Alert>}
      <ReasonCodeDialog
        open={asking} error={err}
        title={`Look at ${what} again for ${email}?`}
        description="Nothing is deleted, and nothing is migrated twice. The next run migrates what is missing."
        onCancel={() => { setAsking(false); setErr(null) }}
        onConfirm={async (reason) => {
          try {
            const r = await reopenUser(email, picked, reason, accountId)
            if (!r.ok) throw new Error(r.detail)
            setDone(`Done. The next run looks at ${what} again. Start it from the migration's page.`); setAsking(false); setErr(null)
          } catch (e) {
            setErr(e instanceof Error ? e.message : String(e))
          }
        }}
      />
    </Paper>
  )
}

export default ReopenUser
