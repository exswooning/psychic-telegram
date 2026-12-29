import React, { useCallback, useEffect, useState } from 'react'
import { Alert, Box, Button, List, ListItem, ListItemIcon, ListItemText, Paper, Stack, Typography } from '@mui/material'
import {
  CheckCircleOutline as OkIcon, ErrorOutline as ErrorIcon, HelpOutline as UnknownIcon,
  HourglassEmpty as WaitingIcon, WarningAmber as ActionIcon,
} from '@mui/icons-material'
import { checkCutover, fetchCutover, giveAddresses, type Cutover, type CutoverItem, type CutoverRow, type CutoverStatus } from '@/api/controlPlane'
import ReasonCodeDialog from '@/components/ReasonCodeDialog'
import { spokenTime } from '@/utils/formatters'

const ICON: Record<CutoverStatus, React.ReactElement> = {
  ok: <OkIcon color="success" fontSize="small" titleAccess="done" />,
  waiting: <WaitingIcon color="info" fontSize="small" titleAccess="in progress" />,
  action: <ActionIcon color="warning" fontSize="small" titleAccess="to do" />,
  error: <ErrorIcon color="error" fontSize="small" titleAccess="problem" />,
  unknown: <UnknownIcon color="disabled" fontSize="small" titleAccess="not known" />,
}
const SHOWN_ROWS = 12

/** People who have the same thing to do are one line, not the same sentence once each. */
const grouped = (rows: CutoverRow[]) => {
  const by = new Map<string, string[]>()
  for (const r of rows) by.set(r.detail, [...(by.get(r.detail) ?? []), r.label])
  return [...by].map(([detail, who]) => ({ detail, who }))
}

/** A message for the operator to send themselves. */
const Message: React.FC<{ to: string[]; text: string }> = ({ to, text }) => {
  const [copied, setCopied] = useState<string | null>(null)
  const copy = (what: string, value: string) =>
    navigator.clipboard?.writeText(value).then(() => setCopied(what)).catch(() => setCopied(null))
  return (
    <Box sx={{ mt: 1 }} data-testid="cutover-message">
      <Box>Ask {to.length === 1 ? 'this person' : `these ${to.length} people`} to do it. Bitport does not send this:</Box>
      <Box sx={{ whiteSpace: 'pre-wrap', bgcolor: 'action.hover', p: 1.5, my: 1, borderRadius: 1, maxHeight: 220, overflow: 'auto' }}>
        {text}
      </Box>
      <Button size="small" onClick={() => copy('message', text)}>{copied === 'message' ? 'Copied' : 'Copy message'}</Button>
      <Button size="small" onClick={() => copy('addresses', to.join(', '))}>
        {copied === 'addresses' ? 'Copied' : 'Copy addresses'}
      </Button>
    </Box>
  )
}

/** The one thing the list does itself, after asking: everyone's address in the new Workspace. */
const GiveAddresses: React.FC<{ accountId: number; action: NonNullable<CutoverItem['action']>; onDone: () => void }> = ({
  accountId, action, onDone,
}) => {
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [said, setSaid] = useState<{ ok: boolean; detail: string } | null>(null)
  const give = async (reason: string) => {
    setBusy(true)
    try {
      setSaid(await giveAddresses(accountId, reason))
      onDone()
    } catch (e: unknown) {
      setSaid({ ok: false, detail: e instanceof Error ? e.message : String(e) })
    } finally {
      setBusy(false); setOpen(false)
    }
  }
  return (
    <Box sx={{ mt: 1 }}>
      <Button size="small" variant="outlined" onClick={() => setOpen(true)} data-testid="give-addresses">{action.label}…</Button>
      {said && <Alert severity={said.ok ? 'success' : 'warning'} sx={{ mt: 1 }}>{said.detail}</Alert>}
      <ReasonCodeDialog open={open} busy={busy} title={action.label} description={action.ask}
                        onCancel={() => setOpen(false)} onConfirm={give} />
    </Box>
  )
}

/** The checklist around a domain switch (cutover.py). Before it: does everything match, signatures, apps, mail DNS.
 *  While it is under way: which half is missing, and who still has their old address.
 *  After it: the final Delta, mail DNS, signatures, apps to sign back into, approval. Nothing until something migrated. */
const CutoverChecklist: React.FC<{ accountId: number }> = ({ accountId }) => {
  const [v, setV] = useState<Cutover | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const load = useCallback(() => {
    Promise.resolve().then(() => fetchCutover(accountId)).then(setV).catch(() => {})
  }, [accountId])
  useEffect(() => { load() }, [load])
  if (!v?.items) return null

  const again = async () => {
    setBusy(true); setError(null)
    try {
      setV(await checkCutover(accountId))
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }
  const sw = v.switch
  const checked = v.checkedAt ? `Checked: ${spokenTime(v.checkedAt)}.` : 'Not checked yet.'
  const sides = Object.entries(sw?.sides ?? {}).map(([side, s]) => `${side} ${s.from} → ${s.to}`).join(', ')
  return (
    <Paper variant="outlined" sx={{ p: 2, mb: 3 }} data-testid="cutover">
      <Stack direction="row" spacing={1} alignItems="center">
        <Typography variant="subtitle2" sx={{ fontWeight: 600, flex: 1 }}>{!sw ? 'Before the domain switch' : sw.appliedAt ? 'After the domain switch' : 'The domain switch'}</Typography>
        {(!sw || sw.appliedAt) && (
          <Button size="small" variant="outlined" disabled={busy} onClick={again} data-testid="cutover-check">
            {busy ? 'Checking…' : v.checkedAt || sw ? 'Check again' : 'Check now'}
          </Button>
        )}
      </Stack>
      <Typography variant="body2" color="text.secondary">
        {!sw ? checked : `Domain switch: ${sides}${sw.appliedAt ? `, applied ${spokenTime(sw.appliedAt)}. ${checked}` : '.'}`}
      </Typography>
      <List dense disablePadding>
        {v.items.map((it) => {
          const todo = (it.rows ?? []).filter((r) => r.status !== 'ok')
          return (
            <ListItem key={it.key} disableGutters alignItems="flex-start" data-testid={`cutover-${it.key}`}>
              <ListItemIcon sx={{ minWidth: 32, mt: 0.5 }}>{ICON[it.status]}</ListItemIcon>
              <ListItemText primary={it.title} secondaryTypographyProps={{ component: 'div' }} secondary={
                <>
                  {it.detail}{it.at ? ` (${spokenTime(it.at)})` : ''}
                  {it.steps && <Box component="ol" sx={{ m: 0, mt: 0.5, pl: 2.5 }}>{it.steps.map((s) => <li key={s}>{s}</li>)}</Box>}
                  {grouped(todo.slice(0, SHOWN_ROWS)).map((g) => <Box key={g.detail} sx={{ mt: 0.5, overflowWrap: 'anywhere' }}>{g.who.join(', ')}: {g.detail}</Box>)}
                  {todo.length > SHOWN_ROWS && <Box>and {todo.length - SHOWN_ROWS} more</Box>}
                  {it.message && <Message {...it.message} />}
                  {it.action && <GiveAddresses accountId={accountId} action={it.action} onDone={load} />}
                </>
              } />
            </ListItem>
          )
        })}
      </List>
      {error && <Alert severity="error" sx={{ mt: 1 }}>{error}</Alert>}
    </Paper>
  )
}

export default CutoverChecklist
