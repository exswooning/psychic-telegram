import React, { useCallback, useEffect, useState } from 'react'
import { Alert, Button, Paper, Stack, TextField, Typography } from '@mui/material'
import { fetchClientLinks, makeClientLink, revokeClientLinks, type ActionResult } from '@/api/controlPlane'

/** A read-only status page for the client (client_link.py): progress in plain words, no addresses, no technical
 *  detail. The link is shown once, when it is made; "Turn off" ends every link of this migration. */
const ClientLink: React.FC<{ accountId: number }> = ({ accountId }) => {
  const [on, setOn] = useState(0)
  const [made, setMade] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const load = useCallback(() => {
    Promise.resolve().then(() => fetchClientLinks(accountId)).then((r) => setOn(r?.links?.length ?? 0)).catch(() => {})
  }, [accountId])
  useEffect(() => { load() }, [load])

  const act = async (fn: () => Promise<ActionResult & { url?: string }>) => {
    setBusy(true); setError(null)
    try {
      const r = await fn()
      if (!r.ok) throw new Error(r.detail || 'not done')
      setMade(r.url ?? null)
      load()
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }
  return (
    <Paper variant="outlined" sx={{ p: 2, mb: 3 }} data-testid="client-link">
      <Stack direction="row" spacing={1} alignItems="center">
        <Typography variant="subtitle2" sx={{ fontWeight: 600, flex: 1 }}>Client status link</Typography>
        <Button size="small" variant="outlined" disabled={busy} data-testid="client-link-make"
                onClick={() => act(() => makeClientLink(accountId, 'client status link (Migration page)'))}>
          Make a link
        </Button>
        {on > 0 && (
          <Button size="small" color="warning" disabled={busy} data-testid="client-link-off"
                  onClick={() => act(() => revokeClientLinks(accountId, 'client status links turned off (Migration page)'))}>
            Turn off {on === 1 ? 'the link' : `${on} links`}
          </Button>
        )}
      </Stack>
      <Typography variant="body2" color="text.secondary">
        A read-only page for the client: the migration&apos;s progress in plain words, with no addresses or technical
        detail. The link is shown once, when it is made.
      </Typography>
      {made && (
        <TextField fullWidth size="small" sx={{ mt: 1 }} value={made} onFocus={(e) => e.target.select()}
                   inputProps={{ readOnly: true, 'data-testid': 'client-link-url' }} />
      )}
      {made?.startsWith('/') && (
        <Alert severity="warning" sx={{ mt: 1 }} data-testid="client-link-local">
          This link cannot be opened from outside yet: the box has no public address for it (BITPORT_CLIENT_ORIGIN),
          and its path is not public.
        </Alert>
      )}
      {error && <Alert severity="error" sx={{ mt: 1 }}>{error}</Alert>}
    </Paper>
  )
}

export default ClientLink
