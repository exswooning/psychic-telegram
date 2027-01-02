/**
 * Adminless source: the link each person opens to sign in once, and who has. Without a source admin Bitport reads each
 * person's data with their own sign-in; this card is how the operator sends the link, sees who is still missing, and takes
 * in who signed in after the start. It looks again by itself, and asks Google about each new sign-in.
 * An account with an admin shows only the way in: the steps to the sign-in file.
 */
import React, { useCallback, useEffect, useState } from 'react'
import { Accordion, AccordionDetails, AccordionSummary, Alert, Box, Button, Chip, Link, Paper, Stack, Table, TableBody, TableCell,
  TableHead, TableRow, Typography } from '@mui/material'
import { ExpandMore as ExpandIcon } from '@mui/icons-material'
import { startMigration } from '@/api/controlPlane'
import { fetchSignins, Signins } from '@/api/signins'
import { makePeopleList } from '@/utils/peopleList'
import SigninFile from './SigninFile'
import { useFullView } from './WorkspaceContext'
import { workspaceUI } from '@/workspace'

const copy = (text: string) => navigator.clipboard?.writeText(text)
const said = (e: unknown) => (e instanceof Error ? e.message : String(e))
const n = (v: number, one: string, many: string) => `${v} ${v === 1 ? one : many}`
const withLinks = (text: string) => text.split(/(https?:\/\/\S+)/).map((part, i) =>
  (i % 2 ? <Link key={part} href={part} target="_blank" rel="noreferrer">this page</Link> : part))

/** What the operator sends to the client's people. */
const inviteText = (domain: string, link: string) => `Hi,

Your company is getting a new Google Workspace. We need your permission once to migrate your email, files, calendar, contacts and tasks. It takes about a minute.

1. Open this link on the computer or phone where you already use your ${domain} email:
${link}
2. Choose your ${domain} account. If Google says it hasn't verified this app, press Advanced, then the line below it that starts with "Go to".
3. Tick every box, then press Continue.
4. When the page says "Done, thank you", you are finished.

If Google says that access is blocked, open the link in Chrome or Safari and choose your ${domain} account. If it still says so, send us a picture of that page.

Nothing in your account is changed or deleted, and you can keep working as normal. We never ask for your password.

Only the people who do this are migrated.`

/** What stands at the foot of Google's own page when it stops somebody there, and what helps. Nobody comes back from that page, so
 *  Bitport cannot tell (the codes: support.google.com/accounts/answer/16668185, read 1 Jan 2027; lesson 292). */
const stopped = (domain: string): [code: string, help: string][] => [
  ['org_internal', `They chose another account. They open the link again and choose their ${domain} account.`],
  ['disallowed_useragent', 'The link opened inside another app, such as a chat app. They open it in Chrome or Safari.'],
  ['admin_policy_enforced or access_not_configured', 'The old Workspace keeps this app out. Was the sign-in file made with your own Google ' +
    `account? Make one with a ${domain} account of the client: that usually gets in. If it was made that way already, only whoever runs ` +
    'the old Workspace can let it in.'],
  ['access_denied', 'The sign-in app is still in test mode. In the Google account that made it, open https://console.developers.google.com/auth/audience ' +
    'and press Publish app.'],
  ['policy_enforced', "Their account is in Google's Advanced Protection Program. They leave it, open the link again, and join it again once " +
    'everything is migrated.'],
  ['rate_limit_exceeded', 'Google lets nobody else in for now: they try again tomorrow. A file made with your own Google account is good for ' +
    '100 people in all.'],
  ['Anything else', 'Most often the sign-in app was changed or deleted at Google. Press Change the sign-in file and make a new one.'],
]

export const SigninsPanel: React.FC<{ accountId: number; onLoad?: (s: Signins) => void }> = ({ accountId, onLoad }) => {
  const full = useFullView()
  const [s, setS] = useState<Signins | null>(null)
  const [off, setOff] = useState<string[]>([])      // Google services nobody switched on for the sign-in app
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState<'' | 'checking' | 'adding'>('')
  const [newFile, setNewFile] = useState(false)
  const load = useCallback(() => fetchSignins(accountId).then((v) => { setS(v); onLoad?.(v) }).catch((e) => setMsg(said(e))),
    [accountId, onLoad])
  useEffect(() => { load() }, [load])
  useEffect(() => {
    if (!s?.adminless) return undefined
    const t = setInterval(load, 15_000); return () => clearInterval(t)
  }, [s?.adminless, load])
  const check = useCallback(() => {
    setBusy('checking')
    fetchSignins(accountId, true).then((v) => { setS(v); setOff(v.off ?? []) }).catch((e) => setMsg(said(e))).finally(() => setBusy(''))
  }, [accountId])
  const lately = (s?.people ?? []).map((p) => p.since ?? '').sort().pop()
  useEffect(() => { if (lately) check() }, [lately, check])

  if (!s) return null
  // With an admin nobody signs in by themselves (operator, 17 Dec 2026): offering it first made a beginner ask everyone.
  if (!s.adminless && workspaceUI && !full) return null
  const file = <SigninFile accountId={accountId} address={s.returnAddress ?? ''} domain={s.domain}
                           onDone={() => { setNewFile(false); setMsg(''); load() }} />
  if (!s.adminless) {
    return (
      <Accordion variant="outlined" disableGutters sx={{ mb: 2 }} data-testid="signins-setup">
        <AccordionSummary expandIcon={<ExpandIcon />}><Typography>Source has no admin? Each person signs in instead</Typography></AccordionSummary>
        <AccordionDetails>
          <Typography variant="body2" sx={{ mb: 2 }}>
            Bitport then sends no admin requests to the source: each person opens a link and presses Allow. All email is migrated by
            Bitport (no Google import without an admin). It needs one file from Google first.
          </Typography>
          {file}
        </AccordionDetails>
      </Accordion>
    )
  }
  const people = s.people ?? []
  const signed = s.signedIn ?? 0
  // Before the start Get started (which listens, onLoad) takes in who signed in by itself. After it that is a person's word:
  // an account made in the new Workspace takes a licence.
  const begun = people.some((p) => p.status && p.status !== 'PENDING')
  const late = s.running || (onLoad && !begun) ? []
    : people.filter((p) => p.signedIn && (!p.status || (begun && p.status === 'PENDING'))).map((p) => p.user)
  const takeIn = async () => {
    setBusy('adding'); setMsg('')
    try {
      await makePeopleList(accountId, 'signed in, and not in the migration yet')
      if (begun) {
        const r = await startMigration('signed in after the migration started', ['all'], late, false, accountId)
        if (!r.ok) throw new Error(r.detail || 'Could not start.')
      }
    } catch (e) { setMsg(said(e)) }
    await load(); setBusy('')
  }
  return (
    <Paper variant="outlined" sx={{ p: 2, mb: 2 }} data-testid="signins">
      <Stack direction="row" alignItems="baseline" spacing={1} flexWrap="wrap" useFlexGap sx={{ mb: 1 }}>
        <Typography variant="subtitle1" sx={{ fontWeight: 600, flexGrow: 1 }}>
          {people.length > signed ? `Sign-ins: ${signed} of ${people.length} people have signed in`
            : signed ? `${n(signed, 'person has', 'people have')} signed in` : 'Nobody has signed in yet'}
        </Typography>
        <Button size="small" variant="outlined" onClick={() => copy(inviteText(s.domain ?? '', s.link ?? ''))}>Copy message for everyone</Button>
        <Button size="small" onClick={() => copy(s.link ?? '')}>Copy link only</Button>
      </Stack>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
        Send the message yourself (Bitport never emails anyone). Each person opens the link, chooses their {s.domain} account and
        allows it; nothing else is needed from them. Only people who signed in are migrated.
        {signed === 0 && ' Try it with one person first: once their page says "Done, thank you", send it to everyone.'}
        {signed > 0 && s.everybody === false && ` Google does not show Bitport who else has an account there, so compare this list
          with the client's own: people, and mailboxes such as info@.`}
        {signed > 0 && ` A shared drive, or a group such as sales@, shows only when somebody in it has signed in: ask the client which
          ones there are.`}
      </Typography>
      {s.localOnly && (
        <Alert severity="warning" sx={{ mb: 1 }}>
          These links work only on this computer: the sign-in file was made without Bitport&apos;s own address. Make a new one below.
        </Alert>
      )}
      {off.map((t) => <Alert key={t} severity="error" sx={{ mb: 1 }}>{withLinks(t)}</Alert>)}
      {late.length > 0 && (
        <Alert severity="info" sx={{ mb: 1, overflowWrap: 'anywhere' }} data-testid="signins-late">
          Signed in, but not in the migration yet: {late.join(', ')}. Anyone without an account in the new Workspace gets one when
          they are migrated, which takes a licence.
          <Box sx={{ mt: 1 }}><Button size="small" variant="outlined" disabled={!!busy} onClick={takeIn}>
            {busy === 'adding' ? 'A moment…' : begun ? 'Migrate them too' : 'Add them'}</Button></Box>
        </Alert>
      )}
      {msg && <Alert severity="error" sx={{ mb: 1 }}>{msg}</Alert>}
      {people.length > 0 && (
        <Table size="small" aria-label="Sign-ins">
          <TableHead><TableRow><TableCell>Person</TableCell><TableCell>Signed in</TableCell><TableCell /></TableRow></TableHead>
          <TableBody>
            {people.map((p) => (
              <TableRow key={p.user}>
                <TableCell>{p.user}</TableCell>
                <TableCell>
                  <Chip size="small" color={p.again ? 'error' : p.signedIn ? 'success' : 'default'}
                        label={p.again ? 'No longer works: send the link again' : p.signedIn ? 'Yes' : 'Not yet'} />
                </TableCell>
                <TableCell align="right"><Button size="small" onClick={() => copy(p.link)}>Copy link</Button></TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
      <Accordion variant="outlined" disableGutters sx={{ mt: 1 }}>
        <AccordionSummary expandIcon={<ExpandIcon />}><Typography variant="body2">Google stops somebody at the sign-in?</Typography></AccordionSummary>
        <AccordionDetails>
          <Typography variant="body2" sx={{ mb: 1 }}>Ask for a picture of Google&apos;s page. At its foot stands one of these:</Typography>
          {stopped(s.domain || 'work').map(([code, help]) => (
            <Typography key={code} variant="body2" sx={{ mb: 1 }}><strong>{code}</strong>: {withLinks(help)}</Typography>
          ))}
        </AccordionDetails>
      </Accordion>
      <Stack direction="row" spacing={1} sx={{ mt: 1 }}>
        {signed > 0 && <Button size="small" disabled={!!busy} onClick={check}>{busy === 'checking' ? 'Checking…' : 'Check they still work'}</Button>}
        {!s.localOnly && <Button size="small" onClick={() => setNewFile((v) => !v)}>{newFile ? 'Keep this sign-in file' : 'Change the sign-in file'}</Button>}
      </Stack>
      {(s.localOnly || newFile) && <Box sx={{ mt: 2 }}>{file}</Box>}
    </Paper>
  )
}

export default SigninsPanel
