/**
 * Simple: the migration for someone who wants only "how far along is it". A full page with no menus, no jobs, no logs:
 * the progress ring, the steps, what has moved, how many accounts match, and what is left in plain words. Same data
 * as Status (`/api/v2/status`), refreshed every 30 seconds; "Full details" goes to Status.
 */
import React, { useCallback, useEffect, useState } from 'react'
import { Link as RouterLink, useSearchParams } from 'react-router-dom'
import { Box, Button, Paper, Stack, Typography } from '@mui/material'
import { CheckCircle, RadioButtonUnchecked, Autorenew } from '@mui/icons-material'
import { spokenTime } from '@/utils/formatters'
import { fetchMe, fetchStatus, migrationOf, StatusView } from '@/api/controlPlane'
import { Ring } from './Status'

const n = (v: number) => v.toLocaleString()
const ICON = { done: <CheckCircle color="success" />, active: <Autorenew color="primary" />, next: <RadioButtonUnchecked color="disabled" /> }

export const Simple: React.FC = () => {
  const [params] = useSearchParams()
  const [accountId, setAccountId] = useState<number | undefined>(Number(params.get('account')) || undefined)
  const [view, setView] = useState<StatusView | null>(null)
  const [error, setError] = useState('')

  useEffect(() => {
    if (!accountId) fetchMe().then((m) => setAccountId(migrationOf(m))).catch(() => setError('Could not load.'))
  }, [accountId])
  const load = useCallback(() => {
    if (accountId) fetchStatus(accountId).then((v) => { setView(v); setError('') }).catch(() => setError('Could not load.'))
  }, [accountId])
  useEffect(() => { load(); const t = setInterval(load, 30_000); return () => clearInterval(t) }, [load])

  const files = view?.stages.find((s) => s.key === 'files')
  const c = view?.check, yours = view?.headline.state === 'approved' ? [] : view?.attention.filter((a) => a.who !== 'Bitport') ?? []
  return (
    <Box sx={{ maxWidth: 640, mx: 'auto', p: { xs: 2, sm: 4 } }}>
      {!view ? <Typography color="text.secondary">{error || 'Loading…'}</Typography>
        : view.headline.state === 'empty' ? <Typography variant="h5">No migration yet.</Typography> : (
        <Stack spacing={3}>
          <Box sx={{ textAlign: 'center' }}>
            <Typography variant="h5" sx={{ fontWeight: 700 }}>
              {view.source && view.target ? `${view.source} → ${view.target}` : 'Your migration'}
            </Typography>
            <Box sx={{ my: 2 }}><Ring done={files?.done ?? 0} total={files?.total ?? 0} /></Box>
            <Typography variant="h6">{view.headline.text}</Typography>
            <Typography color="text.secondary">{n(view.accounts.moved)} of {n(view.accounts.total)} people migrated</Typography>
          </Box>

          {yours.length > 0 && (
            <Paper variant="outlined" sx={{ p: 2 }} data-testid="simple-needs">
              <Typography variant="h6">Needs you</Typography>
              {yours.map((a) => (
                <Box key={a.user} sx={{ mt: 1 }}>
                  <Typography sx={{ fontWeight: 600 }}>{a.user}</Typography>
                  <Typography color="text.secondary" sx={{ overflowWrap: 'anywhere' }}>{a.note}</Typography>
                </Box>
              ))}
            </Paper>
          )}

          <Paper variant="outlined" sx={{ p: 2 }}>
            {view.stages.map((s) => (
              <Stack key={s.key} direction="row" spacing={1.5} alignItems="center" sx={{ py: 0.75 }} data-testid={`simple-${s.key}`}>
                {ICON[s.state]}
                <Typography sx={{ flexGrow: 1, fontWeight: s.state === 'active' ? 700 : 400 }}>{s.title}</Typography>
                <Typography color="text.secondary">
                  {s.state === 'done' ? 'Done' : s.state === 'active' ? `${n(s.done)} of ${n(s.total)}` : 'Next'}
                </Typography>
              </Stack>
            ))}
          </Paper>

          <Stack direction="row" spacing={2}>
            {([['Files', view.counts.files], ['Folders', view.counts.folders], ['Emails', view.counts.emails]] as const).map(([l, v]) => (
              <Paper key={l} variant="outlined" sx={{ p: 2, flex: 1, textAlign: 'center' }}>
                <Typography variant="h5" sx={{ fontWeight: 700 }}>{n(v)}</Typography>
                <Typography color="text.secondary">{l} migrated</Typography>
              </Paper>
            ))}
          </Stack>

          {c && (
            <Paper variant="outlined" sx={{ p: 2 }} data-testid="simple-check">
              <Typography variant="h6">{n(c.atParity)} of {n(c.users)} people match exactly</Typography>
              {c.left.length === 0 ? <Typography color="success.main">Nothing is left.</Typography> : (
                <>
                  <Typography color="text.secondary" sx={{ mt: 1 }}>Still being looked at:</Typography>
                  {c.left.map((k) => (
                    <Typography key={k.kind}>• {k.title} ({k.kind.startsWith('shared_drive') ? k.accounts.join(', ')
                      : `${k.accounts.length} ${k.accounts.length === 1 ? 'person' : 'people'}`})</Typography>
                  ))}
                </>
              )}
            </Paper>
          )}

          <Stack direction="row" justifyContent="space-between" alignItems="center">
            <Typography variant="caption" color="text.secondary">Updated {spokenTime(view.generatedAt)}</Typography>
            <Button component={RouterLink} to={accountId ? `/status?account=${accountId}` : '/status'} size="small">Full details</Button>
          </Stack>
        </Stack>
      )}
    </Box>
  )
}

export default Simple
