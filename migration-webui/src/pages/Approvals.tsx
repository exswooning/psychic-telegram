/**
 * Approvals: for a supervisor (superadmin). Each consent checklist an operator sends from Get started waits here until
 * it is approved or disapproved; a disapproval needs a reason, which the operator sees. Nobody approves their own.
 */
import React, { useCallback, useEffect, useState } from 'react'
import { Alert, Box, Button, Chip, FormControlLabel, Paper, Stack, Switch, TextField, Typography } from '@mui/material'
import { CheckCircle } from '@mui/icons-material'
import { ConsentRequest, decideConsent, fetchConsentRequests } from '@/api/controlPlane'

const when = (iso: string | null) => (iso ? new Date(iso).toLocaleString() : '')

const Request: React.FC<{ r: ConsentRequest; onDone: () => void }> = ({ r, onDone }) => {
  const [note, setNote] = useState('')
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  const decide = async (approve: boolean) => {
    setBusy(true); setErr('')
    try { await decideConsent(r.id, approve, note); onDone() } catch (e) { setErr(e instanceof Error ? e.message : String(e)) } finally { setBusy(false) }
  }
  return (
    <Paper variant="outlined" sx={{ p: 2.5 }} data-testid={`request-${r.id}`}>
      <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 1 }}>
        <Typography variant="h6" sx={{ fontWeight: 600, flexGrow: 1 }}>{r.client || `Migration ${r.account_id}`}</Typography>
        <Chip size="small" label={{ pending: 'Waiting', approved: 'Approved', disapproved: 'Not approved' }[r.status]} color={r.status === 'approved' ? 'success' : r.status === 'disapproved' ? 'error' : 'warning'} />
      </Stack>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>Sent by {r.requested_by}, {when(r.requested_at)}</Typography>
      <Stack spacing={0.75} sx={{ mb: 1.5 }}>
        {r.items.map((i) => (
          <Stack key={i.title} direction="row" spacing={1} alignItems="flex-start">
            <CheckCircle color="success" fontSize="small" sx={{ mt: 0.25 }} />
            <Box><Typography variant="body2" sx={{ fontWeight: 600 }}>{i.title}</Typography>
              {i.detail && <Typography variant="body2" color="text.secondary">{i.detail}</Typography>}</Box>
          </Stack>
        ))}
      </Stack>
      {r.note && <Alert severity="info" sx={{ mb: 1.5 }}>Operator's note: {r.note}</Alert>}
      {r.status === 'pending' && r.mine ? <Alert severity="info">You sent this one, so another supervisor decides it.</Alert> : r.status === 'pending' ? (
        <Stack spacing={1}>
          <TextField size="small" label="Note (needed if you do not approve)" value={note} onChange={(e) => setNote(e.target.value)} multiline />
          <Stack direction="row" spacing={1}>
            <Button variant="contained" color="success" disabled={busy} onClick={() => decide(true)} data-testid={`approve-${r.id}`}>Approve</Button>
            <Button variant="outlined" color="error" disabled={busy || !note.trim()} onClick={() => decide(false)} data-testid={`disapprove-${r.id}`}>Do not approve</Button>
          </Stack>
          {err && <Alert severity="error">{err}</Alert>}
        </Stack>
      ) : (
        <Typography variant="body2">{r.status === 'approved' ? 'Approved' : 'Not approved'} by {r.decided_by}, {when(r.decided_at)}
          {r.decision_note ? `: ${r.decision_note}` : ''}</Typography>
      )}
    </Paper>
  )
}

export const Approvals: React.FC = () => {
  const [all, setAll] = useState(false)
  const [rows, setRows] = useState<ConsentRequest[] | null>(null)
  const [err, setErr] = useState('')
  const load = useCallback(() => {
    fetchConsentRequests(all ? '' : 'pending').then((r) => { setRows(r.requests); setErr('') })
      .catch((e) => setErr(e instanceof Error ? e.message : String(e)))
  }, [all])
  useEffect(() => { load(); const t = setInterval(load, 30_000); return () => clearInterval(t) }, [load])
  return (
    <Box sx={{ maxWidth: 820, mx: 'auto', p: { xs: 2, sm: 3 } }}>
      <Stack direction="row" alignItems="center" sx={{ mb: 2 }}>
        <Typography variant="h4" sx={{ fontWeight: 700, flexGrow: 1 }}>Approvals</Typography>
        <FormControlLabel control={<Switch checked={all} onChange={(e) => setAll(e.target.checked)} />} label="Show the ones already decided" />
      </Stack>
      <Typography color="text.secondary" sx={{ mb: 2 }}>
        Before a new migration starts, the operator goes through a checklist with the client and sends it here. Read what was agreed,
        then approve it or say what is missing. Nothing can be connected until it is approved.
      </Typography>
      {err && <Alert severity="error" sx={{ mb: 2 }}>{err}</Alert>}
      {rows && rows.length === 0 && <Typography color="text.secondary">Nothing waiting.</Typography>}
      <Stack spacing={2}>{rows?.map((r) => <Request key={r.id} r={r} onDone={load} />)}</Stack>
    </Box>
  )
}

export default Approvals
