import React, { useEffect, useState } from 'react'
import { Alert, Box, Button, List, ListItem, ListItemIcon, ListItemText, Paper, Stack, Typography } from '@mui/material'
import {
  CheckCircleOutline as OkIcon, ErrorOutline as ErrorIcon, HelpOutline as UnknownIcon,
  HourglassEmpty as WaitingIcon, WarningAmber as ActionIcon,
} from '@mui/icons-material'
import { checkCutover, fetchCutover, type Cutover, type CutoverStatus } from '@/api/controlPlane'
import { spokenTime } from '@/utils/formatters'

const ICON: Record<CutoverStatus, React.ReactElement> = {
  ok: <OkIcon color="success" fontSize="small" titleAccess="done" />,
  waiting: <WaitingIcon color="info" fontSize="small" titleAccess="in progress" />,
  action: <ActionIcon color="warning" fontSize="small" titleAccess="to do" />,
  error: <ErrorIcon color="error" fontSize="small" titleAccess="problem" />,
  unknown: <UnknownIcon color="disabled" fontSize="small" titleAccess="not known" />,
}
const SHOWN_ROWS = 12

/** The checklist after a recorded domain switch (cutover.py): the final Delta, mail DNS, signatures on the new
 *  addresses, apps to sign back into, approval. Nothing at all before a switch is recorded. */
const CutoverChecklist: React.FC<{ accountId: number }> = ({ accountId }) => {
  const [v, setV] = useState<Cutover | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  useEffect(() => {
    Promise.resolve().then(() => fetchCutover(accountId)).then(setV).catch(() => {})
  }, [accountId])
  if (!v?.switch) return null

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
  const sides = Object.entries(sw.sides).map(([side, s]) => `${side} ${s.from} → ${s.to}`).join(', ')
  return (
    <Paper variant="outlined" sx={{ p: 2, mb: 3 }} data-testid="cutover">
      <Stack direction="row" spacing={1} alignItems="center">
        <Typography variant="subtitle2" sx={{ fontWeight: 600, flex: 1 }}>Cutover checklist</Typography>
        {sw.appliedAt && (
          <Button size="small" variant="outlined" disabled={busy} onClick={again} data-testid="cutover-check">
            {busy ? 'Checking…' : 'Check again'}
          </Button>
        )}
      </Stack>
      <Typography variant="body2" color="text.secondary">
        Domain switch: {sides}{sw.appliedAt ? `, applied ${spokenTime(sw.appliedAt)}. Checked: ${spokenTime(v.checkedAt)}.` : '.'}
      </Typography>
      <List dense disablePadding>
        {(v.items ?? []).map((it) => {
          const todo = (it.rows ?? []).filter((r) => r.status !== 'ok')
          return (
            <ListItem key={it.key} disableGutters alignItems="flex-start" data-testid={`cutover-${it.key}`}>
              <ListItemIcon sx={{ minWidth: 32, mt: 0.5 }}>{ICON[it.status]}</ListItemIcon>
              <ListItemText primary={it.title} secondaryTypographyProps={{ component: 'div' }} secondary={
                <>
                  {it.detail}{it.at ? ` (${spokenTime(it.at)})` : ''}
                  {todo.slice(0, SHOWN_ROWS).map((r) => <Box key={r.label}>{r.label}: {r.detail}</Box>)}
                  {todo.length > SHOWN_ROWS && <Box>and {todo.length - SHOWN_ROWS} more</Box>}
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
