/**
 * Making the sign-in file, for a client without an administrator: what to press in Google, in the words on Google's own buttons
 * (its pages read on 31 Dec 2026), then the upload. The app must hold Bitport's return address and Google gives the file only
 * once, so the address is here before anybody makes it (lesson 234).
 */
import React, { useState } from 'react'
import { Alert, Box, Button, FormControlLabel, Link, Radio, RadioGroup, Stack, TextField, Typography } from '@mui/material'
import { uploadSigninClient } from '@/api/signins'

const GOOGLE = 'https://console.cloud.google.com'
const APP = 'https://console.developers.google.com/auth'
const SERVICES = [['Gmail', 'gmail'], ['Drive', 'drive'], ['Calendar', 'calendar-json'], ['Contacts', 'people'], ['Tasks', 'tasks'],
  ['Docs', 'docs'], ['Sheets', 'sheets'], ['Slides', 'slides'], ['Forms', 'forms'], ['Groups', 'cloudidentity']]
/** [Name](address) in `say` and `each` is a page of Google's to open. */
interface Step { say: string; each?: string[]; paste?: string }

/** `own`: in the operator's own Google account, which Google calls External, instead of inside the old Workspace (Internal). */
const steps = (own: boolean, domain: string, address: string): Step[] => [
  { say: `Sign in to Google with ${own ? 'your own account' : `any ${domain || 'work'} account of the client`}. It needs 2-Step Verification: ` +
      'if that is off, open [Security](https://myaccount.google.com/security) and turn it on.' },
  { say: `Open [New project](${GOOGLE}/projectcreate), name it Migration and press Create. When it is ready, choose it at the top of the page.` },
  { say: 'Open each of these with that project chosen, press Next, then Enable:',
    each: SERVICES.map(([name, api]) => `[${name}](${GOOGLE}/apis/enableflow;apiid=${api}.googleapis.com)`) },
  { say: `Open [Branding](${APP}/branding) and press Get Started. App name: Migration. User support email: your own. Audience: ` +
      `${own ? 'External' : 'Internal'}. Contact Information: your own email. Agree to the policy, then press Create.` },
  ...(own ? [{ say: `Open [Audience](${APP}/audience), press Publish app and confirm. Without this, everyone's permission ends after 7 days.` }] : []),
  { say: `Open [Clients](${APP}/clients), press Create Client and choose Web application. Under Authorized redirect URIs press Add URI, ` +
      'paste this address, then press Create:', paste: address },
  { say: 'Download the file (JSON) in the window that opens. Google offers it only this once.' },
]
const PAGE = /\[([^\]]+)\]\(([^)]+)\)/
const asText = (say: string) => say.replace(new RegExp(PAGE, 'g'), '$1 ($2)')
const asLinks = (say: string) => say.split(PAGE).map((part, i, all) => (i % 3 === 0 ? part : i % 3 === 1
  ? <Link key={all[i + 1]} href={all[i + 1]} target="_blank" rel="noreferrer">{part}</Link> : null))

/** For whoever makes the file at the client. */
const stepsText = (domain: string, address: string) => `Hi,

To migrate your company's email and files we need one small file from Google. Anyone with a ${domain || 'work'} account can make it, in about 10 minutes. Nothing in your email or files is changed.

${steps(false, domain, address).map((s, i) => [`${i + 1}. ${asText(s.say)}`, ...(s.paste ? [s.paste] : []),
    ...(s.each ?? []).map(asText)].join('\n')).join('\n\n')}

Then send us that file. If Google does not let you do one of the steps, send us a picture of what it says: there is another way.`

const Copy: React.FC<{ text: string; label: string }> = ({ text, label }) => {
  const [done, setDone] = useState(false)
  return <Button size="small" variant="outlined" onClick={() => navigator.clipboard?.writeText(text).then(() => setDone(true))}>
    {done ? 'Copied' : label}</Button>
}

export const SigninFile: React.FC<{ accountId: number; address: string; domain?: string; onDone: () => void }> =
  ({ accountId, address, domain = '', onDone }) => {
  const [typed, setTyped] = useState(domain)
  const [own, setOwn] = useState(false)
  const [err, setErr] = useState('')
  const old = typed.trim().toLowerCase().replace(/^.*@/, '')
  const named = /^([a-z0-9-]+\.)+[a-z0-9-]{2,}$/.test(old)

  const upload = async (f: File | undefined) => {
    if (!f) return
    setErr('')
    try {
      await uploadSigninClient(accountId, JSON.parse(await f.text()), old)
      onDone()
    } catch (e) {
      setErr(e instanceof SyntaxError ? 'This is not the sign-in file. Its name starts with client_secret and ends in .json.'
        : e instanceof Error ? e.message : String(e))
    }
  }
  if (!address) {
    return <Alert severity="warning">Bitport has no public address yet, so nobody could come back from Google. Its administrator has to
      give it one first.</Alert>
  }
  return (
    <Stack spacing={2} data-testid="signin-file">
      <TextField label="The client's old domain" placeholder="company.com" size="small" value={typed} sx={{ maxWidth: 360 }}
                 onChange={(e) => setTyped(e.target.value)} helperText="What comes after the @ in their work email today." />
      <RadioGroup value={own ? 'own' : 'client'} onChange={(e) => setOwn(e.target.value === 'own')}>
        <FormControlLabel value="client" control={<Radio size="small" />} label={`Make it with a ${old || 'work'} account of the client (best)`} />
        <FormControlLabel value="own" control={<Radio size="small" />} label="Make it with my own Google account" />
      </RadioGroup>
      <Typography variant="body2" color="text.secondary">
        {own ? `Nothing for the client to make. But Google tells each person that it hasn't verified this app: they press Advanced, then Go to
          Migration. One project is good for 100 people in all. Some Workspaces let no such app in.`
          : `Google shows nobody a warning, and it is good for any number of people. If Google does not let that account make a project, try
          another one of theirs, or your own.`}
      </Typography>
      <Box component="ol" sx={{ m: 0, pl: 2.5, '& li': { mb: 1.5 } }}>
        {steps(own, old, address).map((s) => (
          <li key={s.say}>
            <Typography variant="body2">{asLinks(s.say)}</Typography>
            {s.paste && (
              <Stack direction="row" spacing={1} alignItems="center" sx={{ my: 0.5 }}>
                <Typography variant="body2" component="code" sx={{ overflowWrap: 'anywhere', fontFamily: 'monospace' }}>{s.paste}</Typography>
                <Copy text={s.paste} label="Copy address" />
              </Stack>
            )}
            {s.each && (
              <Stack direction="row" spacing={2} useFlexGap flexWrap="wrap" sx={{ typography: 'body2', my: 0.5 }}>{s.each.map(asLinks)}</Stack>
            )}
          </li>
        ))}
      </Box>
      <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap">
        <Button component="label" variant="contained" disabled={!named}>Upload the sign-in file
          <input hidden type="file" accept="application/json,.json" data-testid="signin-file-input"
                 onChange={(e) => { upload(e.target.files?.[0]); e.target.value = '' }} /></Button>
        {!own && <Copy text={stepsText(old, address)} label="Copy these steps for the client" />}
      </Stack>
      {!named && <Typography variant="body2" color="text.secondary">Type the client&apos;s old domain first.</Typography>}
      {err && <Alert severity="error">{err}</Alert>}
    </Stack>
  )
}

export default SigninFile
