/**
 * Adminless source: the link each person opens to sign in once, and who has. Without a source admin Bitport reads each
 * person's data with their own sign-in; this card is how the operator sends the links and sees who is still missing.
 * An account with an admin shows only the way in: upload the source organisation's sign-in app (its OAuth client JSON).
 */
import React, { useCallback, useEffect, useState } from 'react'
import { Accordion, AccordionDetails, AccordionSummary, Alert, Button, Chip, Paper, Stack, Table, TableBody, TableCell,
  TableHead, TableRow, Typography } from '@mui/material'
import { ExpandMore as ExpandIcon } from '@mui/icons-material'
import { fetchSignins, Signins, uploadSigninClient } from '@/api/signins'
import { useFullView } from './WorkspaceContext'
import { workspaceUI } from '@/workspace'

const copy = (text: string) => navigator.clipboard?.writeText(text)

export const SigninsPanel: React.FC<{ accountId: number }> = ({ accountId }) => {
  const full = useFullView()
  const [s, setS] = useState<Signins | null>(null)
  const [msg, setMsg] = useState('')
  const [checking, setChecking] = useState(false)
  const load = useCallback((check = false) => {
    setChecking(check)
    fetchSignins(accountId, check).then(setS).catch((e) => setMsg(String(e instanceof Error ? e.message : e)))
      .finally(() => setChecking(false))
  }, [accountId])
  useEffect(() => { load() }, [load])

  const upload = async (f: File | undefined) => {
    if (!f) return
    try {
      await uploadSigninClient(accountId, JSON.parse(await f.text()))
      setMsg(''); load()
    } catch (e) { setMsg(e instanceof Error ? e.message : String(e)) }
  }

  if (!s) return null
  // With an admin nobody signs in by themselves (operator, 17 Dec 2026): offering it first made a beginner ask everyone.
  if (!s.adminless && workspaceUI && !full) return null
  if (!s.adminless) {
    return (
      <Accordion variant="outlined" disableGutters sx={{ mb: 2 }} data-testid="signins-setup">
        <AccordionSummary expandIcon={<ExpandIcon />}><Typography>Source has no admin? Each person signs in instead</Typography></AccordionSummary>
        <AccordionDetails>
          <Typography variant="body2" sx={{ mb: 1 }}>
            In the source organisation's Google Cloud, make an OAuth client (Internal app, type Web) whose redirect URI
            ends in <code>/api/v2/signin/callback</code>, download its JSON and upload it here. Bitport then sends no
            admin requests to the source: each person opens a link and presses Allow. All email is migrated by Bitport (no
            Google import without an admin).
          </Typography>
          <Button component="label" variant="outlined" size="small">Upload sign-in app JSON
            <input hidden type="file" accept="application/json" onChange={(e) => upload(e.target.files?.[0])} /></Button>
          {msg && <Alert severity="error" sx={{ mt: 1 }}>{msg}</Alert>}
        </AccordionDetails>
      </Accordion>
    )
  }
  const people = s.people ?? []
  return (
    <Paper variant="outlined" sx={{ p: 2, mb: 2 }} data-testid="signins">
      <Stack direction="row" alignItems="baseline" spacing={1} flexWrap="wrap" useFlexGap sx={{ mb: 1 }}>
        <Typography variant="subtitle1" sx={{ fontWeight: 600, flexGrow: 1 }}>
          Sign-ins: {s.signedIn ?? 0} of {people.length} people have signed in
        </Typography>
        <Button size="small" onClick={() => copy(s.link ?? '')}>Copy link for everyone</Button>
        <Button size="small" disabled={checking} onClick={() => load(true)}>{checking ? 'Checking…' : 'Check they still work'}</Button>
      </Stack>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
        Send each person their link yourself (Bitport never emails anyone). They sign in with their {s.domain} account and
        press Allow; nothing else is needed from them. Only people who signed in are migrated.
      </Typography>
      {s.localOnly && (
        <Alert severity="warning" sx={{ mb: 1 }}>
          These links work only on this computer: the sign-in app sends people back to localhost.
          {s.addRedirect
            ? <> Add this return address to the app in the source organisation's Google Cloud console: <code>{s.addRedirect}</code></>
            : ' Add Bitport\'s public sign-in address to the app in the source organisation\'s Google Cloud console.'}
        </Alert>
      )}
      {msg && <Alert severity="error" sx={{ mb: 1 }}>{msg}</Alert>}
      {people.length > 0 && (
        <Table size="small" aria-label="Sign-ins">
          <TableHead><TableRow><TableCell>Person</TableCell><TableCell>Signed in</TableCell><TableCell /></TableRow></TableHead>
          <TableBody>
            {people.map((p) => {
              const broken = p.token && p.token !== 'works'
              return (
                <TableRow key={p.user}>
                  <TableCell>{p.user}</TableCell>
                  <TableCell>
                    <Chip size="small" color={broken ? 'error' : p.signedIn ? 'success' : 'default'}
                          label={broken ? 'Withdrawn: send the link again' : p.signedIn ? 'Yes' : 'Not yet'} />
                  </TableCell>
                  <TableCell align="right"><Button size="small" onClick={() => copy(p.link)}>Copy link</Button></TableCell>
                </TableRow>
              )
            })}
          </TableBody>
        </Table>
      )}
    </Paper>
  )
}

export default SigninsPanel
