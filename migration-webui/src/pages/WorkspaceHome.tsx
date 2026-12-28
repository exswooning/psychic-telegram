import { ReactNode, useEffect, useState } from 'react'
import { Link as RouterLink, useSearchParams } from 'react-router-dom'
import { Alert, Box, Button, Chip, List, ListItem, ListItemButton, ListItemText, Paper, Skeleton, Stack, Typography } from '@mui/material'
import { ChevronRight } from '@mui/icons-material'
import { ConsentRequest, fetchConsent, fetchMe, fetchMigrations, migrationOf, MigrationRow } from '@/api/controlPlane'
import { useMigrationView } from '@/hooks/useMigrationView'
import { useFullView, useWorkspaceContext } from '@/components/WorkspaceContext'
import { ToolIcon } from '@/components/WorkspaceIcons'
import MigrationSummary, { Section } from '@/components/MigrationSummary'
import { chooseMigration } from '@/api/migration'
import { appLink } from '@/workspace'
import { clientTitle, ownName } from '@/utils/accountLabel'
import { n, needsYou, nextStep, plural, rowState } from './WorkspaceHome.model'
import { spokenTime } from '@/utils/formatters'

/** Path, label, detail, and whether it is about one client: those lead nowhere until one is chosen. */
const tasks: [string, string, string, boolean][] = [
  ['?new=1', 'New migration', 'Name the client, then follow the steps', false],
  ['/migrations', 'See all migrations', 'Every client and how far it is', false],
  ['/users', 'Find a person', 'Their files, email and what is left', true],
  ['/verification', 'Check the result', 'Do the old and new Workspace match?', true],
  ['/report', 'Get the report', 'Totals to share, and where you approve', true],
  ['/help', 'Get help', 'How to start, stop and finish', false],
  ['/tools', 'All tools', 'Everything Bitport can do', false],
]

const Tasks = ({ id }: { id?: number }) => <Section title="What do you want to do?">
  <Box sx={{ display: 'grid', gap: 1.5, gridTemplateColumns: 'repeat(auto-fill, minmax(250px, 1fr))' }}>
    {tasks.filter(([, , , client]) => id || !client).map(([path, label, detail]) => <Paper key={path} variant="outlined" component={RouterLink} to={path === '/verification' ? `/migrations/${id}?tab=checks` : path} sx={{ p: 2, display: 'flex', gap: 2, alignItems: 'center', color: 'inherit', textDecoration: 'none', '&:hover': { bgcolor: 'action.hover' } }}>
      <Box sx={{ color: 'primary.main', display: 'flex' }}><ToolIcon path={path} size={26} /></Box>
      <Box><Typography sx={{ fontWeight: 500 }}>{label}</Typography><Typography variant="body2" color="text.secondary">{detail}</Typography></Box>
    </Paper>)}
  </Box>
</Section>

const Title = ({ children, detail, action }: { children: ReactNode; detail: ReactNode; action?: ReactNode }) => <Box>
  <Typography variant="h2" component="h1">{children}</Typography>
  <Typography color="text.secondary" sx={{ mt: 1, maxWidth: '70ch' }}>{detail}</Typography>
  {action && <Box sx={{ mt: 2.5 }}>{action}</Box>}
</Box>

/** A client being set up: which of the first steps it is at. The checklist waits for another person, and nothing said so. */
const BeingSetUp = ({ mine, id }: { mine: MigrationRow; id: number }) => {
  const [asked, setAsked] = useState<ConsentRequest | null>(null)
  useEffect(() => { Promise.resolve().then(() => fetchConsent(id)).then((r) => setAsked(r.request)).catch(() => {}) }, [id])
  const [detail, label] = asked?.status === 'pending'
    ? [`The checklist was sent on ${spokenTime(asked.requested_at)}. A supervisor other than ${asked.requested_by} approves it; the setup opens then. Nothing to do until that.`, 'See what was sent']
    : asked?.status === 'disapproved' ? [`The checklist was not approved: ${asked.decision_note}. Change that and send it again.`, 'Open the checklist']
    : asked?.status === 'approved' ? ['The checklist is approved. Next, connect the client\'s old and new Workspace.', 'Carry on with the setup']
    : ['Nothing has been migrated yet. The guided setup starts with a checklist to go through with the client, then shows only the steps you need.', 'Carry on with the setup']
  return <Title detail={detail} action={<Button component={RouterLink} to="/start" variant="contained" size="large">{label}</Button>}>{clientTitle(mine.accountName, mine.sourceDomain, mine.targetDomain)}</Title>
}

/** Nothing has run for the migration in hand: carry on setting it up, or, for a login that has none of its own (an operator's),
 *  choose one of the others. */
const NotStarted = ({ rows, id }: { rows: MigrationRow[]; id: number }) => {
  const mine = rows.find((r) => r.accountId === id)
  const others = rows.filter((r) => r.sourceDomain && r.targetDomain).sort((a, b) => Number(b.running) - Number(a.running) || Number(!!a.approvedAt) - Number(!!b.approvedAt) || b.accountId - a.accountId)
  if (mine) return <Stack spacing={4}><BeingSetUp mine={mine} id={id} /><Tasks /></Stack>
  if (!others.length) return <Stack spacing={4}>
    <Title detail="Bitport migrates a client's email, files, calendars, contacts and tasks from their old Google Workspace to their new one. Nothing in the old one is changed. The guided setup shows only the steps you need."
           action={<Button component={RouterLink} to="?new=1" variant="contained" size="large">Start the first migration</Button>}>Welcome to Bitport</Title>
    <Tasks />
  </Stack>
  const open = (m: MigrationRow) => { chooseMigration(m.accountId); window.location.assign(appLink(`/overview?account=${m.accountId}`)) }
  return <Stack spacing={4}>
    <Title detail="Choose a client to see how far it is and what it needs.">Your migrations</Title>
    <Paper variant="outlined"><List disablePadding>{others.map((m, i) => {
      const own = ownName(m.accountName, m.sourceDomain, m.targetDomain), pair = `${m.sourceDomain} to ${m.targetDomain}`, at = rowState(m)
      return <ListItemButton key={m.accountId} onClick={() => open(m)} divider={i < others.length - 1} sx={{ py: 1.5, borderRadius: 0 }}>
        <ListItemText primary={own || pair} secondary={`${own ? `${pair} · ` : ''}${n(m.progress.done)} of ${plural(m.progress.users, 'person', 'people')} migrated`} primaryTypographyProps={{ fontWeight: 500 }} />
        <Chip size="small" color={at.tone} variant={at.tone === 'primary' ? 'filled' : 'outlined'} label={at.word} sx={{ mr: 1 }} /><ChevronRight color="action" />
      </ListItemButton>})}</List></Paper>
    <Tasks />
  </Stack>
}

export default function WorkspaceHome() {
  const [params] = useSearchParams()
  const asked = Number(params.get('account')) || undefined
  const full = useFullView()
  const waiting = useWorkspaceContext()?.approvals ?? 0
  const [id, setId] = useState(asked)
  const { view, cutover, missing, error } = useMigrationView(id)
  const [rows, setRows] = useState<MigrationRow[] | null>(null)
  const [failed, setFailed] = useState('')
  const why = (e: unknown) => setFailed(e instanceof Error ? e.message : String(e))
  useEffect(() => {
    if (asked) setId(asked)
    else fetchMe().then((m) => setId(migrationOf(m))).catch(why)
  }, [asked])
  useEffect(() => { if (missing) fetchMigrations().then((r) => { setRows(r.migrations); setFailed('') }).catch(why) }, [missing, id])

  const bad = error || failed
  const top = <>
    {bad && <Alert severity={view ? 'warning' : 'error'} sx={{ mb: 3 }}>{view ? 'These numbers may be out of date: ' : 'Could not open this migration: '}{bad}</Alert>}
    {waiting > 0 && <Alert severity="info" sx={{ mb: 3 }} action={<Button color="inherit" component={RouterLink} to="/approvals">Open</Button>}>
      {waiting === 1 ? 'A new migration waits' : `${n(waiting)} new migrations wait`} for your approval before it can start.</Alert>}
  </>
  if (!view && id && missing && rows) return <>{top}<NotStarted rows={rows} id={id} /></>
  if (!view || !id) return <>{top}{!bad && <Stack spacing={3} aria-busy="true" aria-label="Opening your migration"><Skeleton variant="text" width="50%" height={56} /><Skeleton variant="rounded" height={150} /><Skeleton variant="rounded" height={220} /></Stack>}</>

  const next = nextStep(view, needsYou(view, cutover, id), id)
  const own = ownName(view.client, view.source, view.target), pair = view.source && view.target ? `${view.source} to ${view.target}` : ''
  return <Box>{top}<Stack spacing={4}>
    <Title detail={<>{own && pair && <>{pair}<br /></>}{view.headline.text}</>}
           action={<Button component={RouterLink} to={next.to} variant="contained" size="large">{next.label}</Button>}>{own || pair || 'Welcome to Bitport'}</Title>
    <MigrationSummary view={view} cutover={cutover} id={id} />
    <Tasks id={id} />
    {full && view.activity.length > 0 && <Section title="Recent activity">
      <List disablePadding>{view.activity.slice(0, 8).map((a, i) => <ListItem key={i} disableGutters divider><ListItemText primary={a.text} secondary={a.at ? spokenTime(a.at) : ''} /></ListItem>)}</List>
    </Section>}
  </Stack></Box>
}
