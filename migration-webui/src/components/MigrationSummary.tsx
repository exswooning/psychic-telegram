import { ReactNode, useState } from 'react'
import { Link as RouterLink } from 'react-router-dom'
import { Alert, Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, LinearProgress, List, ListItemButton, ListItemText, Paper, Stack, Typography } from '@mui/material'
import { CheckCircle, ChevronRight, RadioButtonUnchecked, StopCircleOutlined, Timelapse } from '@mui/icons-material'
import { Cutover, startFinalChecks, StatusView, stopJob } from '@/api/controlPlane'
import { useWorkspaceContext } from './WorkspaceContext'
import { n, names, needsYou, plural } from '@/pages/WorkspaceHome.model'
import { roughTime, spokenTime } from '@/utils/formatters'

export const Section = ({ title, children }: { title: string; children: ReactNode }) =>
  <Box component="section" aria-label={title}><Typography variant="h5" component="h2" sx={{ mb: 1.5 }}>{title}</Typography>{children}</Box>

const stateIcon = { done: <CheckCircle color="success" />, active: <Timelapse color="primary" />, next: <RadioButtonUnchecked color="disabled" /> }

/** Where one migration stands: how many people are migrated, what waits for a person, and the steps. Home and the migration's own
 *  page both show this one, so they cannot say two different things. */
export default function MigrationSummary({ view, cutover, id }: { view: StatusView; cutover: Cutover | null; id: number }) {
  const { moved, total, running } = view.accounts
  if (view.headline.state === 'empty') return null
  const approved = view.headline.state === 'approved', needs = needsYou(view, cutover, id)
  const now = [running ? `${n(running)} being migrated now` : '', view.hoursLeft != null ? `${roughTime(view.hoursLeft)} left` : '',
    view.wakeAt ? `carries on by itself, ${spokenTime(view.wakeAt)}` : ''].filter(Boolean).join(' · ')
  // "In progress" is only true of something that runs: a step that stopped halfway says so.
  const stateWord = { done: 'Done', active: view.wakeAt ? 'Paused' : view.running === false ? 'Not finished' : 'In progress', next: 'Up next' }
  return <Stack spacing={4}>
    <Paper variant="outlined" sx={{ p: 3 }}>
      <Stack direction="row" justifyContent="space-between" alignItems="baseline" flexWrap="wrap" useFlexGap gap={1}>
        <Typography variant="h5" component="h2">{approved ? '' : `${n(moved)} of `}{plural(total, 'person', 'people')}{approved ? '' : ' migrated'}</Typography>
        <Typography variant="body2" color="text.secondary">{!approved && now ? now.charAt(0).toUpperCase() + now.slice(1) : `Updated ${spokenTime(view.generatedAt)}`}</Typography>
      </Stack>
      {!approved && <LinearProgress variant="determinate" value={total ? (moved / total) * 100 : 0} aria-label={`${moved} of ${total} people migrated`} sx={{ height: 10, borderRadius: 5, my: 2 }} />}
      <Typography variant="body2" color="text.secondary">
        {plural(view.counts.files, 'file', 'files')} · {plural(view.counts.folders, 'folder', 'folders')} · {plural(view.counts.emails, 'email', 'emails')}
        {view.check ? ` · ${n(view.check.atParity)} of ${n(view.check.users)} people checked and matching` : ''}
      </Typography>
      {approved && moved < total && <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
        {plural(total - moved, 'person', 'people')} had something left when it was approved. The final report says what.
      </Typography>}
    </Paper>

    {!approved && <Section title={needs.length ? `Needs you (${needs.length})` : 'Needs you'}>
      {needs.length
        ? <Paper variant="outlined"><List disablePadding>{needs.slice(0, 5).map((x, i) =>
            <ListItemButton key={`${x.title}-${i}`} component={RouterLink} to={x.to} divider={i < Math.min(needs.length, 5) - 1} sx={{ py: 1.5, borderRadius: 0 }}>
              <ListItemText primary={x.title} secondary={x.detail} primaryTypographyProps={{ fontWeight: 500 }} /><ChevronRight color="action" />
            </ListItemButton>)}</List>
            {needs.length > 5 && <Button component={RouterLink} to={needs[5].to} sx={{ m: 1 }}>See all {needs.length}</Button>}</Paper>
        : <Typography color="text.secondary">Nothing right now. Anything that needs a person will show here.</Typography>}
    </Section>}

    {!approved && view.stages.length > 0 && <Section title="Steps">
      <Box component="ol" sx={{ m: 0, p: 0, listStyle: 'none', display: 'grid', gap: 2, gridTemplateColumns: 'repeat(auto-fit, minmax(190px, 1fr))' }}>
        {view.stages.map((s) => <Box component="li" key={s.key} aria-current={s.state === 'active' ? 'step' : undefined} sx={{ display: 'flex', gap: 1.5 }}>
          {stateIcon[s.state]}<Box><Typography sx={{ fontWeight: 500 }}>{s.title}</Typography>
            <Typography variant="body2" color="text.secondary">{stateWord[s.state]}{s.total > 1 ? ` · ${n(s.done)} of ${n(s.total)}` : ''}</Typography></Box>
        </Box>)}
      </Box>
    </Section>}
  </Stack>
}

/** One plain question before something that changes a running migration. `doIt` answers with what happened. */
const Ask = ({ button, title, text, yes, no, tone, icon, doIt }: { button: string; title: string; text: string; yes: string; no: string
  tone?: 'error'; icon?: ReactNode; doIt: () => Promise<unknown> }) => {
  const [open, setOpen] = useState(false), [busy, setBusy] = useState(false), [error, setError] = useState(''), [done, setDone] = useState(false)
  const go = async () => {
    setBusy(true); setError('')
    try { await doIt(); setOpen(false); setDone(true) } catch (e) { setError(e instanceof Error ? e.message : String(e)) } finally { setBusy(false) }
  }
  return <>
    <Button variant="outlined" color={tone} startIcon={icon} disabled={done} onClick={() => setOpen(true)}>{done ? 'Asked, this can take a minute' : button}</Button>
    <Dialog open={open} onClose={() => !busy && setOpen(false)} maxWidth="xs" fullWidth>
      <DialogTitle>{title}</DialogTitle>
      <DialogContent><Typography>{text}</Typography>{error && <Alert severity="error" sx={{ mt: 2 }}>{error}</Alert>}</DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button disabled={busy} onClick={() => setOpen(false)}>{no}</Button>
        <Button variant="contained" color={tone} disabled={busy} onClick={go}>{busy ? 'Working…' : yes}</Button>
      </DialogActions>
    </Dialog>
  </>
}

/** Stop what this migration is doing. Every job of it: "stop" that leaves a second one running is not what was asked for. */
export const StopMigration = ({ pids, onStopped }: { pids: number[]; onStopped: () => void }) => pids.length === 0 ? null :
  <Ask key={pids.join()} button="Stop" title="Stop this migration?" yes="Stop it" no="Keep going" tone="error" icon={<StopCircleOutlined />}
    text="It finishes what it is doing right now, then stops. Nothing already migrated is lost, and Carry on migrating picks up where it left off."
    doIt={async () => {
      for (const pid of pids) { const r = await stopJob(pid, 'Stopped from the migration page'); if (!r.ok) throw new Error(r.detail || 'It could not be stopped.') }
      onStopped()
    }} />

/** What the comparison of both sides still has open, for a person: what it is, whose, and what to do. */
export const WhatIsLeft = ({ view, id, onStarted }: { view: StatusView; id: number; onStarted: () => void }) => {
  const { check, headline: { state } } = view
  const yours = check?.left.filter((l) => l.who === 'Needs you') ?? [], ours = check?.left.filter((l) => l.who !== 'Needs you') ?? []
  const ourItems = ours.reduce((sum, l) => sum + l.items, 0)
  const owed = useWorkspaceContext()?.owed.find((o) => o.accountId === id && o.shares > 0)
  const again = state === 'all_moved' && !view.running && <Box sx={{ mt: 2 }}><Ask button={check ? 'Compare again' : 'Compare both sides now'}
    title="Compare the old and the new Workspace?" yes="Start" no="Not now"
    text="Bitport brings over anything new, compares every item for every person, and repairs what it can by itself. It can take a few hours. Nothing in the old Workspace is changed."
    doIt={async () => { const r = await startFinalChecks('Started from the migration page', id); if (!r.ok) throw new Error(r.detail || 'It could not start.'); onStarted() }} /></Box>
  return <Section title="Do both sides match?">
    {!check ? <Typography color="text.secondary">Not compared yet. Once everyone is migrated, every item is compared on both sides, person by person.</Typography>
      : <Typography>{check.atParity === check.users ? (check.users === 1 ? 'Yes, for the one person in it.' : `Yes, for all ${n(check.users)} people.`)
          : `${n(check.atParity)} of ${n(check.users)} people match.`} <Typography component="span" color="text.secondary">Compared {spokenTime(check.asOf)}.</Typography></Typography>}
    {yours.map((l) => <Paper key={l.kind} variant="outlined" sx={{ p: 2, mt: 2 }}>
      <Typography sx={{ fontWeight: 500 }}>{l.title}</Typography>
      <Typography variant="body2" color="text.secondary">{plural(l.items, 'item', 'items')} · {names(l.accounts)}</Typography>
      {l.todo && <Typography sx={{ mt: 1 }}>{l.todo}</Typography>}
    </Paper>)}
    {ours.length > 0 && <Typography color="text.secondary" sx={{ mt: 2 }}>Bitport is still working on {plural(ourItems, 'more item', 'more items')} by itself: {ours.map((l) => l.title.charAt(0).toLowerCase() + l.title.slice(1)).join('; ')}.</Typography>}
    {owed && <Typography color="text.secondary" sx={{ mt: 2 }}>{plural(owed.shares, 'share waits', 'shares wait')} for {plural(owed.colleagues, 'colleague', 'colleagues')} with no account in the new Workspace yet ({names(owed.examples)}). They are shared by themselves once the account exists.</Typography>}
    {again}
  </Section>
}
