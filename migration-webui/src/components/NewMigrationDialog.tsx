/**
 * New migration, from anywhere (`?new=1`): name the client, then the guided setup or two Workspaces already set up.
 *
 * The migration is opened and chosen BEFORE either of them. Both write to whichever migration the browser is on, so from a
 * client's page they would have set the next client up over that one (or replaced its pair).
 */
import { FormEvent, useState } from 'react'
import { Alert, Button, Dialog, DialogActions, DialogContent, DialogTitle, TextField, Typography } from '@mui/material'
import { fetchMe, fetchMigrations, openMigration } from '@/api/controlPlane'
import { chooseMigration } from '@/api/migration'
import { appLink } from '@/workspace'

export default function NewMigrationDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [name, setName] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [asked, setAsked] = useState(false)
  const client = name.trim()
  const missing = asked && !client
  const start = async (path: string) => {
    setAsked(true)
    if (!client || busy) return
    setBusy(true); setError('')
    try {
      const [{ migrations }, me] = await Promise.all([fetchMigrations(), fetchMe()])
      // One already opened under this name and not set up yet: carry on with it, don't open another beside it.
      let id = migrations.find((m) => m.ownerId === me.id && m.accountName === client && !m.sourceDomain && !m.targetDomain)?.accountId ?? null
      if (id == null) {
        const made = await openMigration(client)
        if (!made.ok || made.accountId == null) throw new Error(made.detail || 'Could not open a new migration.')
        id = made.accountId
      }
      chooseMigration(id)
      window.location.assign(appLink(`${path}account=${id}`))
    } catch (e) { setError(e instanceof Error ? e.message : String(e)); setBusy(false) }
  }
  return (
    <Dialog open={open} onClose={busy ? undefined : onClose} fullWidth maxWidth="xs" aria-labelledby="new-migration-title">
      <form onSubmit={(e: FormEvent) => { e.preventDefault(); start('/start?') }}>
        <DialogTitle id="new-migration-title">New migration</DialogTitle>
        <DialogContent>
          <Typography color="text.secondary" sx={{ mb: 2 }}>Who is it for? Your other migrations stay as they are.</Typography>
          <TextField autoFocus fullWidth label="Client name" value={name} onChange={(e) => setName(e.target.value)} disabled={busy}
                     error={missing} helperText={missing ? "Type the client's name first." : undefined} inputProps={{ maxLength: 120 }} />
          <Typography variant="body2" color="text.secondary" sx={{ mt: 2 }}>
            Next is the guided setup. Are both Workspaces set up in Bitport already?{' '}
            <Button size="small" disabled={busy} onClick={() => start('/migrations?link=1&')}>Pair them instead</Button>
          </Typography>
          {error && <Alert severity="error" sx={{ mt: 2 }}>{error}</Alert>}
        </DialogContent>
        <DialogActions>
          <Button onClick={onClose} disabled={busy}>Cancel</Button>
          <Button type="submit" variant="contained" disabled={busy}>{busy ? 'Opening…' : 'Continue'}</Button>
        </DialogActions>
      </form>
    </Dialog>
  )
}
