import { ReactNode, useEffect, useState } from 'react'
import { Link as RouterLink, useSearchParams } from 'react-router-dom'
import { Alert, Box, Button, Chip, LinearProgress, List, ListItem, ListItemButton, ListItemText, Paper, Skeleton, Stack, Typography } from '@mui/material'
import { CheckCircle, ChevronRight, RadioButtonUnchecked, Timelapse } from '@mui/icons-material'
import { Cutover, fetchCutover, fetchMe, fetchMigrations, fetchStatus, migrationOf, MigrationRow, StatusView } from '@/api/controlPlane'
import { useFullView } from '@/components/WorkspaceContext'
import { ToolIcon } from '@/components/WorkspaceIcons'
import { chooseMigration } from '@/api/migration'
import { appLink } from '@/workspace'
import { n, needsYou, nextStep, plural } from './WorkspaceHome.model'
import { spokenTime } from '@/utils/formatters'

const tasks: [string, string, string][] = [
  ['?new=1', 'New migration', 'Name the client, then follow the steps'],
  ['/migrations', 'See all migrations', 'Every pair and how far it is'],
  ['/users', 'Find a person', 'Their files, email and what is left'],
  ['/verification', 'Check the result', 'Compare the old and new Workspace'],
  ['/report', 'Get the report', 'Totals to share when it is finished'],
  ['/tools', 'All tools', 'Everything Bitport can do'],
]

const Section = ({ title, children }: { title: string; children: ReactNode }) =>
  <Box component="section" aria-label={title}><Typography variant="h5" component="h2" sx={{ mb: 1.5 }}>{title}</Typography>{children}</Box>

const stateIcon = { done: <CheckCircle color="success" />, active: <Timelapse color="primary" />, next: <RadioButtonUnchecked color="disabled" /> }
const stateWord = { done: 'Done', active: 'In progress', next: 'Up next' }

const Tasks = () => <Section title="What do you want to do?">
  <Box sx={{ display: 'grid', gap: 1.5, gridTemplateColumns: 'repeat(auto-fill, minmax(250px, 1fr))' }}>
    {tasks.map(([to, label, detail]) => <Paper key={to} variant="outlined" component={RouterLink} to={to} sx={{ p: 2, display: 'flex', gap: 2, alignItems: 'center', color: 'inherit', textDecoration: 'none', '&:hover': { bgcolor: 'action.hover' } }}>
      <Box sx={{ color: 'primary.main', display: 'flex' }}><ToolIcon path={to} size={26} /></Box>
      <Box><Typography sx={{ fontWeight: 500 }}>{label}</Typography><Typography variant="body2" color="text.secondary">{detail}</Typography></Box>
    </Paper>)}
  </Box>
</Section>

/** Nothing has run for the migration in hand: carry on setting it up, or, for a login that has none of its own (an operator's),
 *  choose one of the others. */
const NotStarted = ({ rows, id }: { rows: MigrationRow[]; id: number }) => {
  const mine = rows.find((r) => r.accountId === id)
  const others = rows.filter((r) => r.sourceDomain && r.targetDomain).sort((a, b) => Number(b.running) - Number(a.running) || b.accountId - a.accountId)
  if (mine || !others.length) return <Stack spacing={4}>
    <Box>
      <Typography variant="h2" component="h1">{mine ? (mine.sourceDomain && mine.targetDomain ? `${mine.sourceDomain} to ${mine.targetDomain}` : mine.accountName) : 'Welcome to Bitport'}</Typography>
      <Typography color="text.secondary" sx={{ mt: 1, maxWidth: '70ch' }}>Nothing has been migrated yet. The guided setup asks one question, then shows only the steps you need.</Typography>
      <Button component={RouterLink} to="/start" variant="contained" size="large" sx={{ mt: 2.5 }}>{mine ? 'Carry on with the setup' : 'Start guided setup'}</Button>
    </Box>
    <Tasks />
  </Stack>
  const open = (m: MigrationRow) => { chooseMigration(m.accountId); window.location.assign(appLink(`/overview?account=${m.accountId}`)) }
  return <Stack spacing={4}>
    <Box><Typography variant="h2" component="h1">Your migrations</Typography><Typography color="text.secondary" sx={{ mt: 1 }}>Choose one to see how far it is and what it needs.</Typography></Box>
    <Paper variant="outlined"><List disablePadding>{others.map((m, i) =>
      <ListItemButton key={m.accountId} onClick={() => open(m)} divider={i < others.length - 1} sx={{ py: 1.5, borderRadius: 0 }}>
        <ListItemText primary={`${m.sourceDomain} to ${m.targetDomain}`} secondary={`${n(m.progress.done)} of ${plural(m.progress.users, 'person', 'people')} migrated`} primaryTypographyProps={{ fontWeight: 500 }} />
        {m.running && <Chip size="small" color="primary" label="Running" sx={{ mr: 1 }} />}<ChevronRight color="action" />
      </ListItemButton>)}</List></Paper>
    <Tasks />
  </Stack>
}

export default function WorkspaceHome() {
  const [params] = useSearchParams()
  const asked = Number(params.get('account')) || undefined
  const full = useFullView()
  const [id, setId] = useState(asked)
  const [view, setView] = useState<StatusView | null>(null)
  const [cutover, setCutover] = useState<Cutover | null>(null)
  const [rows, setRows] = useState<MigrationRow[] | null>(null)
  const [error, setError] = useState('')
  useEffect(() => {
    if (asked) setId(asked)
    else fetchMe().then((m) => setId(migrationOf(m))).catch((e) => setError(e instanceof Error ? e.message : String(e)))
  }, [asked])
  useEffect(() => {
    if (!id) return
    let live = true
    const load = () => {
      fetchStatus(id).then((v) => { if (live) { setView(v); setRows(null); setError('') } })
        // 404 is "nothing has run here yet", which every operator's own login answers: not a failure.
        .catch((e) => { if (e?.status !== 404) throw e; return fetchMigrations().then((r) => { if (live) { setRows(r.migrations); setError('') } }) })
        .catch((e) => { if (live) setError(e instanceof Error ? e.message : String(e)) })
      fetchCutover(id).then((c) => { if (live) setCutover(c) }).catch(() => {})
    }
    setView(null); setCutover(null); setRows(null); load()
    const t = setInterval(load, 30_000)
    return () => { live = false; clearInterval(t) }
  }, [id])

  const problem = error && <Alert severity={view ? 'warning' : 'error'} sx={{ mb: 3 }}>{view ? 'These numbers may be out of date: ' : 'Could not open this migration: '}{error}</Alert>
  if (!view && id && rows) return <NotStarted rows={rows} id={id} />
  if (!view || !id) return <>{problem}{!error && <Stack spacing={3} aria-busy="true" aria-label="Opening your migration"><Skeleton variant="text" width="50%" height={56} /><Skeleton variant="rounded" height={150} /><Skeleton variant="rounded" height={220} /></Stack>}</>

  const needs = needsYou(view, cutover, id), next = nextStep(view, needs, id)
  const { moved, total, running } = view.accounts
  const empty = view.headline.state === 'empty', approved = view.headline.state === 'approved'
  return <Stack spacing={4}>
    {problem}
    <Box>
      <Typography variant="h2" component="h1">{view.source && view.target ? `${view.source} to ${view.target}` : 'Welcome to Bitport'}</Typography>
      <Typography color="text.secondary" sx={{ mt: 1, maxWidth: '70ch' }}>{view.headline.text}</Typography>
      <Button component={RouterLink} to={next.to} variant="contained" size="large" sx={{ mt: 2.5 }}>{next.label}</Button>
    </Box>

    {!empty && <Paper variant="outlined" sx={{ p: 3 }}>
      <Stack direction="row" justifyContent="space-between" alignItems="baseline" flexWrap="wrap" useFlexGap gap={1}>
        <Typography variant="h5" component="h2">{approved ? '' : `${n(moved)} of `}{plural(total, 'person', 'people')}{approved ? '' : ' migrated'}</Typography>
        <Typography variant="body2" color="text.secondary">{running ? `${n(running)} being migrated now` : `Updated ${spokenTime(view.generatedAt)}`}</Typography>
      </Stack>
      {!approved && <LinearProgress variant="determinate" value={total ? (moved / total) * 100 : 0} aria-label={`${moved} of ${total} people migrated`} sx={{ height: 10, borderRadius: 5, my: 2 }} />}
      <Typography variant="body2" color="text.secondary">
        {plural(view.counts.files, 'file', 'files')} · {plural(view.counts.folders, 'folder', 'folders')} · {plural(view.counts.emails, 'email', 'emails')}
        {view.check ? ` · ${n(view.check.atParity)} of ${n(view.check.users)} people checked and matching` : ''}
      </Typography>
      {approved && moved < total && <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
        {plural(total - moved, 'person', 'people')} had something left when it was approved. The final report says what.
      </Typography>}
    </Paper>}

    {!empty && !approved && <Section title={needs.length ? `Needs you (${needs.length})` : 'Needs you'}>
      {needs.length
        ? <Paper variant="outlined"><List disablePadding>{needs.slice(0, 5).map((x, i) =>
            <ListItemButton key={`${x.title}-${i}`} component={RouterLink} to={x.to} divider={i < Math.min(needs.length, 5) - 1} sx={{ py: 1.5, borderRadius: 0 }}>
              <ListItemText primary={x.title} secondary={x.detail} primaryTypographyProps={{ fontWeight: 500 }} /><ChevronRight color="action" />
            </ListItemButton>)}</List>
            {needs.length > 5 && <Button component={RouterLink} to={`/migrations/${id}?tab=checks`} sx={{ m: 1 }}>See all {needs.length}</Button>}</Paper>
        : <Typography color="text.secondary">Nothing right now. Anything that needs a person will show here.</Typography>}
    </Section>}

    {!empty && !approved && view.stages.length > 0 && <Section title="Steps">
      <Box component="ol" sx={{ m: 0, p: 0, listStyle: 'none', display: 'grid', gap: 2, gridTemplateColumns: 'repeat(auto-fit, minmax(190px, 1fr))' }}>
        {view.stages.map((s) => <Box component="li" key={s.key} aria-current={s.state === 'active' ? 'step' : undefined} sx={{ display: 'flex', gap: 1.5 }}>
          {stateIcon[s.state]}<Box><Typography sx={{ fontWeight: 500 }}>{s.title}</Typography>
            <Typography variant="body2" color="text.secondary">{stateWord[s.state]}{s.total > 1 ? ` · ${n(s.done)} of ${n(s.total)}` : ''}</Typography></Box>
        </Box>)}
      </Box>
    </Section>}

    <Tasks />

    {full && view.activity.length > 0 && <Section title="Recent activity">
      <List disablePadding>{view.activity.slice(0, 8).map((a, i) => <ListItem key={i} disableGutters divider><ListItemText primary={a.text} secondary={a.at ? spokenTime(a.at) : ''} /></ListItem>)}</List>
    </Section>}
  </Stack>
}
