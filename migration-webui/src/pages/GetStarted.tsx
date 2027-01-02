/**
 * Get started: the guided setup for someone who knows nothing about Google admin consoles. One question first -- can you
 * manage the OLD Google Workspace? -- then only the steps for that route, each ticked off from real state:
 *   admin:     set up both sides (one admin sign-in each).
 *   adminless: set up the NEW side only, make the sign-in file, everyone clicks their link.
 * Then the list of people, which this page makes by itself, what was found, a Start button and the plain progress page
 * (/simple). No jargon on screen.
 */
import React, { useCallback, useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Alert, Box, Button, Checkbox, FormControlLabel, LinearProgress, Paper, Stack, TextField, Typography } from '@mui/material'
import { CheckCircle, RadioButtonUnchecked } from '@mui/icons-material'
import { ConsentRequest, fetchConsent, fetchEstimate, fetchFullSetupStatus, fetchIdentityMapStatus, fetchMe, fetchMetrics, fetchStatus,
  fetchTenantConfigStatus, FullSetupStatus, IdentityMapStatus, MigrationEstimate, migrationOf, sendConsent, setCatchUp,
  startFullSetup, startMigration } from '@/api/controlPlane'
import MfaBanner from '@/components/MfaBanner'
import DeviceHandoff from '@/components/DeviceHandoff'
import { CATCH_UP_EVERY, catchUpWords, formatBytes, formatDuration, spokenTime } from '@/utils/formatters'
import { fetchMigrationMap, fetchSignins, Signins } from '@/api/signins'
import { makePeopleList } from '@/utils/peopleList'
import { useViewedAccount } from '@/hooks/useViewedAccount'
import SigninFile from '@/components/SigninFile'
import SigninsPanel from '@/components/SigninsPanel'

type Route = 'admin' | 'adminless'
const KEY = 'bitport.getStarted.route'
const n = (v: number) => v.toLocaleString()

const Step: React.FC<{ n: number; title: string; done: boolean; children?: React.ReactNode }> = ({ n: num, title, done, children }) => (
  <Paper variant="outlined" sx={{ p: 2.5 }} data-testid={`step-${num}`}>
    <Stack direction="row" spacing={1.5} alignItems="center" sx={{ mb: children ? 1.5 : 0 }}>
      {done ? <CheckCircle color="success" /> : <RadioButtonUnchecked color="disabled" />}
      <Typography variant="h6" sx={{ fontWeight: 600 }}>{num}. {title}</Typography>
    </Stack>
    {children}
  </Paper>
)

/** The client's admin email and password, then the same full setup the Setup Wizard runs (project, key, delegation),
 *  with its live progress, 2-Step prompt and phone handoff. The server keeps the login root-only (startFullSetup's keepLogin
 *  default) so the end-of-migration teardown can sign in; this page keeps nothing. */
export const AdminConnect: React.FC<{ side: 'source' | 'target'; label: string; onDone: () => void }> = ({ side, label, onDone }) => {
  const [open, setOpen] = useState(false)
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  const [st, setSt] = useState<FullSetupStatus | null>(null)
  // The result on disk outlives its run: only one written after this Connect counts.
  const [since, setSince] = useState(0)
  const fresh = (v: FullSetupStatus | null) => !!v && !v.running && !!v.result && (v.resultAt ?? 0) >= since
  const watching = busy || !!st?.running
  useEffect(() => {
    if (!watching) return undefined
    const tick = () => fetchFullSetupStatus(side).then((v) => {
      setSt(v)
      if (fresh(v)) { setBusy(false); if (v.result?.ok) onDone() }
    }).catch(() => {})
    tick(); const t = setInterval(tick, 3000); return () => clearInterval(t)
  }, [watching, side, onDone, since]) // eslint-disable-line react-hooks/exhaustive-deps
  const domain = email.includes('@') ? email.split('@')[1].trim().toLowerCase() : ''
  const go = async () => {
    setErr(''); setSt(null); setSince(Math.floor(Date.now() / 1000) - 5); setBusy(true)
    try {
      const r = await startFullSetup(`connected from Get started (${side})`, side, domain, email.trim(), password, { dryRun: false })
      setPassword('')
      if (!r.ok) throw new Error(r.detail || 'Could not start.')
    } catch (e) { setBusy(false); setErr(e instanceof Error ? e.message : String(e)) }
  }
  if (!open) return <Button variant="contained" onClick={() => setOpen(true)} data-testid={`connect-${side}`}>{label}</Button>
  const failed = fresh(st) && !st?.result?.ok
  return (
    <Stack spacing={1.5} sx={{ maxWidth: 420 }}>
      {!watching && (
        <>
          <TextField label="Admin email" type="email" value={email} onChange={(e) => setEmail(e.target.value)}
                     inputProps={{ 'data-testid': `admin-email-${side}` }} autoComplete="off" />
          <TextField label="Password" type="password" value={password} onChange={(e) => setPassword(e.target.value)}
                     inputProps={{ 'data-testid': `admin-password-${side}` }} autoComplete="new-password" />
          <Typography variant="body2" color="text.secondary">
            Kept only on Bitport's server, in a file only its administrator can read, so Bitport can remove this setup when the
            migration is finished.</Typography>
          <Stack direction="row" spacing={1}>
            <Button variant="contained" disabled={!domain || !password} onClick={go} data-testid={`connect-go-${side}`}>Connect</Button>
            <Button onClick={() => setOpen(false)}>Cancel</Button>
          </Stack>
        </>
      )}
      {watching && (
        <Box data-testid={`connecting-${side}`}>
          <Typography sx={{ mb: 1 }}>Setting up {domain || 'the Workspace'}… this takes a few minutes.</Typography>
          {typeof st?.progressPct === 'number' ? <LinearProgress variant="determinate" value={st.progressPct} /> : <LinearProgress />}
        </Box>
      )}
      <MfaBanner challenge={st?.challenge} />
      <DeviceHandoff side={side} handoff={st?.handoff} />
      {failed && <Alert severity="error">Setup did not finish{st?.result?.phases?.find((p) => !/ok|done|success|skip/i.test(p.status))
        ? `: ${st.result.phases.find((p) => !/ok|done|success|skip/i.test(p.status))?.name}` : ''}. Check the email and password and try again.</Alert>}
      {err && <Alert severity="error">{err}</Alert>}
    </Stack>
  )
}

/** The least a migration needs, in plain words for the person setting up (docs/tasks/minimum-requirements.md). Bitport
 *  checks each before it starts and names what is missing. */
const NEEDS: Record<Route, string[]> = {
  admin: [
    'Someone who can sign in to admin.google.com as a super administrator, once for the old Workspace and once for the ' +
      'new one, with 2-Step Verification turned on.',
    'An account with a licence for each person on the new Workspace, or free licences so Bitport can create them.',
    'Enough storage on the new Workspace for everything on the old one.',
    'To migrate email with Google\'s own tool: a super administrator of the old Workspace approves one request from Google, once.',
    'Nothing from the people themselves.',
  ],
  adminless: [
    'Each person on the old Workspace signs in once and clicks Allow. Anyone who doesn\'t is not migrated.',
    'A small file from Google, made once in about 10 minutes with any work account of the client. No administrator is needed.',
    'The old Workspace lets its people use outside apps. It does unless someone turned that off.',
    'Someone who can sign in to admin.google.com for the new Workspace as a super administrator, once, with 2-Step ' +
      'Verification turned on.',
    'An account with a licence for each person on the new Workspace, or free licences so Bitport can create them.',
    'Enough storage on the new Workspace for everything on the old one.',
  ],
}

const KNOW: [string, string][] = [
  ['What is migrated', 'Email, Drive files and folders (with their sharing), calendars, contacts and tasks, from the client\'s old ' +
    'Google Workspace to their new one. Chat is not migrated unless asked for.'],
  ['The old Workspace is only read', 'Nothing there is deleted or changed. Bitport\'s access to it is read-only.'],
  ['What setup adds to each Workspace', 'A Google Cloud project, a service account and an access grant for it in the admin ' +
    'console: read-only on the old Workspace, read and write on the new one. Bitport removes them by itself 30 days after ' +
    'the finished migration is approved, or earlier if the operator asks.'],
  ['The admin password', 'It is used to do that setup by signing in to Google\'s consoles. It is kept on Bitport\'s server ' +
    'in a file only its administrator can read, so the setup can be removed later. Change it once the migration is finished.'],
  ['Email', 'Most email is migrated by Google\'s own mail import, which the client\'s admin approves once; that leaves an ' +
    'approval email and an access entry in the old Workspace. Links to Drive files inside emails are pointed at the migrated files.'],
  ['Nobody is told', 'Bitport sends no emails to anyone, inside or outside the company, about the migration. Google itself may ' +
    'email the client\'s own people a notice when comments on their Docs are migrated.'],
  ['What Bitport keeps', 'A record of what was migrated (names and IDs, not the contents) so it can check and repair the migration. ' +
    'Some data, mostly email, passes through Bitport\'s server on its way and is not kept there once it lands.'],
  ['What may not be migrated', 'Files owned by people outside the company, and anything the new Workspace has no room for. ' +
    'They are listed, never silently dropped. The new Workspace needs enough storage before the migration starts.'],
  ['How long', 'Hours to days, depending on size. Google limits how much can be migrated each day, so large Workspaces ' +
    'are migrated in daily batches.'],
  ['Without an admin', 'Each person signs in once and only their own data is migrated. All of their email is migrated by Bitport.'],
  ['Finishing', 'The migration is finished only when the operator approves it, once the client is happy. Bitport\'s access is removed 30 ' +
    'days after that; until then the approval can be undone.'],
]

/** For the operator to paste to the client: descriptive, plain, no technical detail (operator, 17 Dec 2026). The
 *  technical detail is the checklist below, which the operator goes through. Keep both true together. */
export const CLIENT_MESSAGE = `Hi,

We are ready to migrate your Google Workspace to your new one. Here is what to expect, from start to finish.

WHAT WILL BE MIGRATED
- Email: every message, with its attachments and the labels or folders it is filed under.
- Files: your documents, spreadsheets, presentations and other files, kept in the same folders and shared with the same colleagues as today.
- Calendars: your events, meetings and the people invited to them.
- Contacts and tasks.
Links inside your emails that point to your files will open the migrated files in your new Workspace.

NO DATA WILL BE CHANGED
Nothing in your current Workspace is changed or deleted. Everyone can keep working as normal while the migration runs. Anything that arrives or changes during the migration is brought across in a final catch-up before we finish.

WHAT WE NEED FROM YOU
1. The person who manages your current Google Workspace signs in once with us, so we can set things up. If nobody in your company can do this, we will instead send each person their own link: they sign in with their work email and click Allow. It takes under a minute, and only the people who do it are migrated.
2. The person who manages your new Google Workspace signs in once with us as well.
3. Every person who should be migrated needs an account in the new Workspace, and the new Workspace needs enough storage space for everything. We will tell you if anything is missing.

HOW LONG IT TAKES
From a few hours to a few days, depending on how much there is. Larger Workspaces are migrated in stages over several days. You do not need to do anything while it runs.

WHAT MAY NOT COME ACROSS
Google Chat conversations are migrated only if you ask for them. If your team uses Google Chat, please tell us before we start.
Files that people outside your company own and have shared with you stay with their owners. If anything cannot be migrated, we will list it for you rather than leave it out quietly.

YOUR PRIVACY
We do not contact anyone, inside or outside your company, about the migration. We keep only a list of what was migrated so we can check it; we do not keep copies of your email or files.

WHEN IT IS FINISHED
We check every account against the original and send you a summary, including anything that needs your attention. Once you confirm you are happy, we close the migration, and our access is removed within 30 days. We recommend changing your admin password at that point.

Please reply to confirm you are happy for us to go ahead.`

const AUTHORISED: [string, string] = ['The client has authorised this migration', 'They asked for their data to be migrated and know it ' +
  'will be read by Bitport.']

/** Before the guided steps: the operator ticks every item with the client, sends it, and a supervisor approves or
 *  disapproves it on the Approvals page. Only an approved request opens the steps. Kept on the server per migration. */
const Consent: React.FC<{ accountId: number; request: ConsentRequest | null; onSent: (r: ConsentRequest) => void; onRefresh: () => void }> =
  ({ accountId, request, onSent, onRefresh }) => {
  const list = [AUTHORISED, ...KNOW]
  const [ticked, setTicked] = useState<boolean[]>(() => list.map(() => false))
  const [note, setNote] = useState('')
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  const [copied, setCopied] = useState(false)
  const all = ticked.every(Boolean)
  const send = async () => {
    setBusy(true); setErr('')
    try {
      const r = await sendConsent(accountId, list.map(([title, detail], i) => ({ title, detail, ticked: ticked[i] })), note)
      onSent(r.request)
    } catch (e) { setErr(e instanceof Error ? e.message : String(e)) } finally { setBusy(false) }
  }
  if (request?.status === 'pending') {
    return (
      <Box sx={{ maxWidth: 720, mx: 'auto', p: { xs: 2, sm: 3 } }} data-testid="consent-pending">
        <Typography variant="h4" sx={{ fontWeight: 700, mb: 0.5 }}>Waiting for approval</Typography>
        <Typography color="text.secondary" sx={{ mb: 2 }}>
          {request.requested_by} sent the checklist on {new Date(request.requested_at).toLocaleString()}. Another supervisor has to
          approve it, under Approvals: nobody approves their own. The steps open here by themselves once it is approved.
        </Typography>
        <Button variant="outlined" onClick={onRefresh}>Check again</Button>
      </Box>
    )
  }
  return (
    <Box sx={{ maxWidth: 720, mx: 'auto', p: { xs: 2, sm: 3 } }} data-testid="consent">
      <Typography variant="h4" sx={{ fontWeight: 700, mb: 0.5 }}>Before you start</Typography>
      <Typography color="text.secondary" sx={{ mb: 2 }}>
        Go through each item with the client and tick it. Then send the checklist to a supervisor to approve.
      </Typography>
      {request?.status === 'disapproved' && (
        <Alert severity="error" sx={{ mb: 2 }} data-testid="consent-disapproved">
          Not approved by {request.decided_by}: {request.decision_note}. Fix that, then send it again.
        </Alert>
      )}
      <Paper variant="outlined" sx={{ p: 2, mb: 2 }} data-testid="client-message">
        <Stack direction="row" alignItems="center" sx={{ mb: 1 }}>
          <Typography sx={{ fontWeight: 600, flexGrow: 1 }}>Message for the client</Typography>
          <Button size="small" variant="outlined" data-testid="copy-client-message"
                  onClick={() => navigator.clipboard?.writeText(CLIENT_MESSAGE).then(() => setCopied(true))}>
            {copied ? 'Copied' : 'Copy'}
          </Button>
        </Stack>
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
          Paste this to the client before you tick the list, and keep their reply.
        </Typography>
        <Box component="pre" sx={{ m: 0, p: 1.5, bgcolor: 'action.hover', borderRadius: 1, whiteSpace: 'pre-wrap',
                                   fontFamily: 'inherit', fontSize: 14, maxHeight: 260, overflow: 'auto' }}>{CLIENT_MESSAGE}</Box>
      </Paper>
      <Paper variant="outlined" sx={{ p: 2, mb: 2 }}>
        <Stack spacing={0.5}>
          {list.map(([t, d], i) => (
            <FormControlLabel key={t} sx={{ alignItems: 'flex-start', m: 0 }}
              control={<Checkbox checked={ticked[i]} sx={{ mt: -0.5 }} inputProps={{ 'aria-label': t }}
                onChange={(e) => setTicked((cur) => cur.map((v, j) => (j === i ? e.target.checked : v)))} />}
              label={<Box sx={{ pb: 1 }}><Typography sx={{ fontWeight: 600 }}>{t}</Typography>
                <Typography variant="body2" color="text.secondary">{d}</Typography></Box>} />
          ))}
        </Stack>
      </Paper>
      <TextField label="Note for the supervisor (optional)" value={note} onChange={(e) => setNote(e.target.value)}
                 fullWidth multiline minRows={2} sx={{ mb: 2 }} />
      <Stack direction="row" spacing={2} alignItems="center">
        <Button variant="contained" size="large" disabled={!all || busy} onClick={send} data-testid="consent-send">
          {busy ? 'Sending…' : 'Send to supervisor for approval'}
        </Button>
        <Typography variant="body2" color="text.secondary">{ticked.filter(Boolean).length} of {list.length} ticked</Typography>
      </Stack>
      {err && <Alert severity="error" sx={{ mt: 2 }}>{err}</Alert>}
    </Box>
  )
}

export const GetStarted: React.FC = () => {
  const navigate = useNavigate()
  // useViewedAccount is undefined for "my own" (and for anyone not a superadmin): the page then waited for an
  // account for ever and showed Loading… (22 Dec 2026). Own = the migration this login is on.
  const viewed = useViewedAccount()
  const [own, setOwn] = useState<number>()
  useEffect(() => {
    if (viewed === undefined) fetchMe().then((m) => setOwn(migrationOf(m))).catch(() => {})
  }, [viewed])
  const aid = viewed ?? own
  const [route, setRoute] = useState<Route | null>(() => (localStorage.getItem(KEY) as Route | null))
  const [oldSide, setOldSide] = useState('')
  const [newSide, setNewSide] = useState('')
  const [signins, setSignins] = useState<Signins | null>(null)
  const [found, setFound] = useState<{ people: number; counted: number; files: number; emails: number } | null>(null)
  const [map, setMap] = useState<IdentityMapStatus | null>(null)      // the list of who is migrated; null: not read
  const [list, setList] = useState({ busy: false, error: '' })
  const [eta, setEta] = useState<{ seconds: number | null; bytes: number } | null>(null)
  const [est, setEst] = useState<MigrationEstimate | null>(null)
  const [started, setStarted] = useState(false)
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState(false)
  const [every, setEvery] = useState(0.5)      // hours between two catch-ups once it has started; 0: none

  // undefined: not read yet; null: nothing sent.
  const [consent, setConsent] = useState<ConsentRequest | null | undefined>(undefined)
  const loadConsent = useCallback(() => {
    if (aid) fetchConsent(aid).then((r) => setConsent(r.request)).catch(() => setConsent(null))
  }, [aid])
  useEffect(() => { loadConsent() }, [loadConsent])
  useEffect(() => {
    if (consent?.status !== 'pending') return undefined
    const t = setInterval(loadConsent, 15_000); return () => clearInterval(t)
  }, [consent?.status, loadConsent])
  const load = useCallback(() => {
    const domainIfKey = (side: 'source' | 'target') =>
      fetchTenantConfigStatus(side, aid).then((s) => (s.hasKey ? s.domain || 'connected' : '')).catch(() => '')
    domainIfKey('source').then(setOldSide)
    domainIfKey('target').then(setNewSide)
    if (aid) {
      fetchSignins(aid).then(setSignins).catch(() => setSignins(null))
      fetchIdentityMapStatus(aid).then(setMap).catch(() => setMap(null))
      fetchMigrationMap(aid).then((m) => {
        const theirs = m.people.filter((p) => p.result)      // the rest are colleagues and outsiders something is shared with
        setFound({ people: theirs.length, counted: theirs.filter((p) => p.found).length,
                   files: theirs.reduce((t, p) => t + (p.found?.files ?? 0), 0),
                   emails: theirs.reduce((t, p) => t + (p.found?.messages ?? 0), 0) })
      }).catch(() => setFound(null))
      fetchMetrics(aid, 1).then((m) => setEta(m.throughput ? { seconds: m.throughput.etaSeconds, bytes: m.throughput.expectedBytes } : null))
        .catch(() => setEta(null))
      Promise.resolve().then(() => fetchEstimate(aid)).then(setEst).catch(() => setEst(null))
      // Somebody on the list who only waits is not a start: the button to start was gone as soon as the list was there.
      fetchStatus(aid).then((v) => setStarted(v.headline.state === 'approved' || v.accounts.total > v.accounts.waiting
        || v.counts.files + v.counts.folders + v.counts.emails > 0)).catch(() => setStarted(false))
    }
  }, [aid])
  useEffect(() => { load() }, [load])

  // Before a run, the time comes from the source scan at this box's measured rates (estimate.py); during one, from its pace.
  const planned = (est?.hours?.total ?? 0) * 3600
  const size = eta?.bytes || est?.scan?.bytes || 0

  // What is already set up answers the question for them.
  const known: Route | null = signins?.adminless ? 'adminless' : oldSide ? 'admin' : null
  const r = known ?? route
  const choose = (v: Route | null) => { setRoute(v); if (v) localStorage.setItem(KEY, v); else localStorage.removeItem(KEY) }

  const oldReady = r === 'admin' ? !!oldSide : (signins?.signedIn ?? 0) > 0
  const ready = oldReady && !!newSide

  // Who is migrated: made here once both sides are connected, and again when somebody else has signed in. Nothing on this page
  // made it until 31 Dec 2026, so nobody was counted and Start was refused, on both routes (lesson 234).
  const makeList = useCallback(async () => {
    if (!aid) return
    setList({ busy: true, error: '' })
    try {
      await makePeopleList(aid, 'made by Get started: both Workspaces are connected')
      setList({ busy: false, error: '' })
    } catch (e) { setList({ busy: false, error: e instanceof Error ? e.message : String(e) }) }
    load()
  }, [aid, load])
  // Only who signed in since the list was made (two minutes' grace): who was taken off it by hand on the User map stays off.
  const since = map?.at ? Date.parse(map.at) - 120_000 : 0
  const fresh = (signins?.adminless ? signins.people ?? [] : [])
    .filter((p) => p.signedIn && !p.status && Date.parse(p.since ?? '') > since).map((p) => p.user).join()
  const due = ready && !started && map && (map.mapped === 0 || fresh) ? `${aid}:${fresh}` : ''
  const tried = useRef('')      // once by itself for the same people: a list that fails waits for "Try again"
  useEffect(() => {
    if (!due || tried.current === due) return
    tried.current = due
    makeList()
  }, [due, makeList])
  // Counting the old Workspace starts by itself after the list, and takes minutes; who signed in meanwhile comes after it.
  const uncounted = found ? found.people - found.counted : 0
  const counting = ready && !started && !!map?.mapped && (!est?.scan || uncounted > 0)
  useEffect(() => {
    if (!counting) return undefined
    const t = setInterval(load, 15_000); return () => clearInterval(t)
  }, [counting, load])
  const start = async () => {
    setBusy(true); setMsg('')
    try {
      const res = await startMigration('started from Get started', ['all'], [], false, aid)
      if (!res.ok) throw new Error(res.detail || 'Could not start.')
      // It has started either way: a schedule that could not be kept is asked for again on Home.
      if (aid && every) await setCatchUp(aid, every, 'chosen in Get started').catch(() => undefined)
      navigate(aid ? `/simple?account=${aid}` : '/simple')
    } catch (e) { setMsg(e instanceof Error ? e.message : String(e)) } finally { setBusy(false) }
  }

  if (!aid || consent === undefined) return <Box sx={{ p: 3 }}><Typography color="text.secondary">Loading…</Typography></Box>
  if (consent?.status !== 'approved') return <Consent accountId={aid} request={consent} onSent={setConsent} onRefresh={loadConsent} />
  return (
    <Box sx={{ maxWidth: 720, mx: 'auto', p: { xs: 2, sm: 3 } }}>
      <Typography variant="h4" sx={{ fontWeight: 700, mb: 0.5 }}>Migrate a client to their new Google Workspace</Typography>
      <Typography color="text.secondary" sx={{ mb: 3 }}>
        A few steps. Bitport does the technical part; nothing is deleted from the client's old Workspace.
      </Typography>
      <Typography variant="body2" color="success.main" sx={{ mt: -2, mb: 2 }} data-testid="consent-approved">
        Checklist approved by {consent.decided_by}{consent.decided_at ? `. ${spokenTime(consent.decided_at)}` : ''}.
      </Typography>

      <Stack spacing={2}>
        <Step n={1} title="Does the client have access to their admin account (admin.google.com)?" done={!!r}>
          {!r ? (
            <>
              <Typography sx={{ mb: 2 }}>
                This is for the client's OLD Google Workspace. If you're not sure, ask the client or their IT person
                whether they can log in to <b>admin.google.com</b> and see everyone in their company.
              </Typography>
              <Stack direction="row" spacing={1.5}>
                <Button variant="contained" onClick={() => choose('admin')} data-testid="route-admin">Yes, they have it</Button>
                <Button variant="outlined" onClick={() => choose('adminless')} data-testid="route-adminless">No, they don't</Button>
              </Stack>
            </>
          ) : (
            <Stack direction="row" spacing={1} alignItems="center">
              <Typography>
                {r === 'admin' ? 'Yes: Bitport will use the client\'s admin sign-in.' : 'No: each of the client\'s people will sign in once instead.'}
              </Typography>
              {!known && <Button size="small" onClick={() => choose(null)}>Change</Button>}
            </Stack>
          )}
        </Step>

        {r && (
          <Paper variant="outlined" sx={{ p: 2 }} data-testid="needs">
            <Typography variant="subtitle2" sx={{ fontWeight: 600, mb: 1 }}>What this needs</Typography>
            <Box component="ul" sx={{ m: 0, pl: 2.5 }}>
              {NEEDS[r].map((t) => <li key={t}><Typography variant="body2">{t}</Typography></li>)}
            </Box>
            <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
              Nothing about the domain or its email settings changes before the migration; that comes at the very end.
              Bitport checks all of this before it starts and says what is missing.
            </Typography>
          </Paper>
        )}

        {r === 'admin' && (
          <Step n={2} title="Connect the client's old Workspace" done={!!oldSide}>
            <Typography sx={{ mb: 1.5 }}>
              Sign in once with the client's admin account. Bitport sets everything else up by itself.
            </Typography>
            {oldSide ? <Typography variant="body2" color="text.secondary">Connected: {oldSide}</Typography>
              : <AdminConnect side="source" label="Connect" onDone={load} />}
          </Step>
        )}

        {r === 'adminless' && (
          <>
            <Step n={2} title="Connect the client's NEW Workspace" done={!!newSide}>
              <Typography sx={{ mb: 1.5 }}>
                {newSide ? `Connected: ${newSide}.` : 'Sign in with the admin account of the client\'s new Workspace.'}
              </Typography>
              {!newSide && <AdminConnect side="target" label="Connect" onDone={load} />}
            </Step>
            <Step n={3} title="Make the sign-in file" done={!!signins?.adminless}>
              <Typography sx={{ mb: 1.5 }}>
                {signins?.adminless ? 'Done: the sign-in file is uploaded.' : `A small file from Google that lets each person give
                Bitport access to their own email and files. Making it takes about 10 minutes, once.`}
              </Typography>
              {signins && !signins.adminless && newSide && (
                <SigninFile accountId={aid} address={signins.returnAddress ?? ''} domain={signins.domain} onDone={load} />
              )}
              {!newSide && <Typography variant="body2" color="text.secondary">Do step 2 first.</Typography>}
            </Step>
            <Step n={4} title="The client's people click their link" done={(signins?.signedIn ?? 0) > 0}>
              <Typography sx={{ mb: 1.5 }}>
                Send the client's people the message below. They open the link and allow it with their old work email. Only the
                people who did are migrated.
              </Typography>
              {signins?.adminless ? <SigninsPanel accountId={aid} onLoad={setSignins} />
                : <Typography variant="body2" color="text.secondary">Do step 3 first.</Typography>}
            </Step>
          </>
        )}

        {r && (
          <Step n={r === 'admin' ? 3 : 5} title="What the client has" done={!!found && found.people > 0}>
            {found && found.people > 0 ? (
              <>
              <Stack direction="row" spacing={4} useFlexGap flexWrap="wrap" data-testid="found">
                {([['Users', n(found.people)], ['Files', found.counted ? n(found.files) : 'being counted'],
                   ['Emails', found.counted ? n(found.emails) : 'being counted'],
                   ...(size ? [['Size', formatBytes(size)]] : []),
                   ...(eta?.seconds ? [['Time to migrate', `about ${formatDuration(eta.seconds * 1000)}`]] : started ? []
                     : [['Time to migrate', planned ? `about ${formatDuration(planned * 1000)}` : 'shown once the migration starts']]),
                ] as [string, string][]).map(([l, v]) => (
                  <Box key={l}><Typography variant="h5" sx={{ fontWeight: 700 }}>{v}</Typography>
                    <Typography color="text.secondary">{l}</Typography></Box>
                ))}
              </Stack>
              {found.counted > 0 && uncounted > 0 && (
                <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
                  Without {uncounted === 1 ? 'one person' : `${uncounted} people`}, not counted yet.</Typography>
              )}
              {!eta?.seconds && !started && planned > 0 && (
                <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 1 }} data-testid="estimate-basis">
                  Estimated from the speed of this system&apos;s own past migrations ({est?.basis?.migrations}) and email
                  imports ({est?.basis?.imports}).
                </Typography>
              )}
              </>
            ) : <Typography color="text.secondary">
                {list.busy ? 'Making the list of people…' : r === 'admin' ? 'Counted once both sides are connected.'
                  : 'Counted once the first person has signed in.'}</Typography>}
            {list.error && (
              <Alert severity="error" sx={{ mt: 1.5 }} data-testid="list-error"
                     action={<Button size="small" onClick={makeList}>Try again</Button>}>{list.error}</Alert>
            )}
          </Step>
        )}

        {r && (
          <Step n={r === 'admin' ? 4 : 6} title="Migrate everything" done={started}>
            {started ? (
              <Button variant="contained" onClick={() => navigate(aid ? `/simple?account=${aid}` : '/simple')}>See progress</Button>
            ) : (
              <>
                <Typography sx={{ mb: 1.5 }}>
                  Email, files, calendars, contacts and tasks. You can close this page; it keeps going.
                  {signins?.adminless && oldReady && ` It starts with the ${signins.signedIn === 1 ? 'one person' : `${signins.signedIn} people`}
                    who signed in. When somebody signs in later, Bitport tells you, and one click migrates them too.`}
                </Typography>
                <TextField select size="small" label="Then bring over what is new" value={every} onChange={(e) => setEvery(Number(e.target.value))}
                           helperText="People can keep using the old Workspace until the domain switch. This stops by itself then, or when you approve the migration."
                           SelectProps={{ native: true }} inputProps={{ 'data-testid': 'keep-up' }} sx={{ display: 'block', mb: 2, maxWidth: 420 }}>
                  {CATCH_UP_EVERY.map((h) => <option key={h} value={h}>{catchUpWords(h)}</option>)}
                </TextField>
                <Button variant="contained" size="large" disabled={!ready || map?.mapped === 0 || list.busy || busy} onClick={start} data-testid="start">
                  {busy ? 'Starting…' : 'Start the migration'}
                </Button>
                {(!ready || list.busy) && <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
                  {ready ? 'Making the list of people first…' : oldReady && !newSide ? "Connect the client's new Workspace first."
                    : 'Finish the steps above first.'}</Typography>}
                {oldReady && !newSide && <Box sx={{ mt: 1 }}><AdminConnect side="target" label="Connect the new Workspace" onDone={load} /></Box>}
              </>
            )}
            {msg && <Alert severity="error" sx={{ mt: 1.5 }}>{msg}</Alert>}
          </Step>
        )}
      </Stack>
    </Box>
  )
}

export default GetStarted
