import React, { useEffect, useState } from 'react'
import { Link as RouterLink } from 'react-router-dom'
import { Alert, Box, Button, Chip, Link, Paper, Stack, Typography } from '@mui/material'
import { fetchLifecycle, fetchReadiness, type LifecycleView, type TeardownSide } from '@/api/controlPlane'
import { answerOf, type Answer } from '@/utils/accessAnswer'
import { spokenDay } from '@/utils/formatters'
import { useFullView, useWorkspaceContext } from './WorkspaceContext'

const Side: React.FC<{ s: TeardownSide; answer?: Answer; full: boolean }> = ({ s, answer, full }) => {
  const key = s.keyPresent ?? !!s.project, left = !key && !!(s.project || s.clientId)
  const state = key ? 'Access is set up' : s.signIns ? `${s.signIns} ${s.signIns === 1 ? 'person has' : 'people have'} signed in`
    : left ? 'Partly removed' : 'Nothing is set up'
  const removal = !key && !left ? (s.signIns ? 'Their sign-ins are deleted when Bitport removes its access.'
    : s.loginKept ? `Bitport still has the sign-in of ${s.adminEmail} saved. It is deleted when Bitport removes its access.` : '')
    : s.leftBecause ? 'Another client uses the same access, so it stays when this one is removed.'
    : `${left ? 'Bitport cannot get in any more, but what it set up there is not removed yet. ' : ''}${s.loginKept
      ? `Bitport can remove it by itself, with the sign-in it kept for ${s.adminEmail}.`
      : 'To remove it, an admin of this Workspace has to sign in: Bitport has no sign-in saved.'}`
  return (
    <Box data-testid={`access-${s.side}`}>
      <Stack direction="row" alignItems="center" useFlexGap flexWrap="wrap" sx={{ gap: 1 }}>
        <Typography sx={{ fontWeight: 600 }}>{s.side === 'source' ? 'Old Workspace' : 'New Workspace'}</Typography>
        <Typography color="text.secondary">{s.domain}</Typography>
        <Chip size="small" variant="outlined" label={state} />
        {answer && <Chip size="small" color={answer.tone} label={answer.word} />}
      </Stack>
      {removal && <Typography variant="body2" color="text.secondary" sx={{ maxWidth: '75ch' }}>{removal}</Typography>}
      {full && [['Google Cloud project', s.project], ['Permission (client ID)', s.clientId], ['Key file', s.keyFile], ['Shared with', s.leftBecause],
        ['Google answered', answer?.detail]].filter(([, v]) => v).map(([k, v]) => (
        <Typography key={k} variant="caption" color="text.secondary" sx={{ display: 'block', overflowWrap: 'anywhere' }}>{k}: {v}</Typography>
      ))}
    </Box>
  )
}

/** What Bitport still has at this client, whether it still works, and when it goes. It asks Google only when pressed: an
 *  approved client is not watched any more. */
const AccessPanel: React.FC<{ accountId: number }> = ({ accountId }) => {
  const full = useFullView(), operator = !!useWorkspaceContext()?.account?.is_superadmin
  const [v, setV] = useState<LifecycleView | null>(null)
  const [answers, setAnswers] = useState<Record<string, Answer>>({})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    // The server answers about the login's own migration when it may not open the one asked for.
    fetchLifecycle(accountId).then((l) => (l.accountId === accountId ? setV(l) : setError('This login may not open this client.')))
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
  }, [accountId])
  const plan = v?.plan ?? []
  const st = v?.state ?? {}
  const open = plan.filter((s) => (s.keyPresent ?? !!s.project) || s.signIns)
  const there = plan.some((s) => s.keyPresent || s.project || s.clientId)

  const check = async () => {
    setBusy(true); setAnswers({})
    await Promise.all(open.map((s) => fetchReadiness(s.side as 'source' | 'target', 'migrate', accountId).then(answerOf)
      .catch((e) => ({ word: 'Could not be checked', tone: 'default' as const, detail: e instanceof Error ? e.message : String(e) }))
      .then((a) => setAnswers((all) => ({ ...all, [s.side]: a })))))
    setBusy(false)
  }
  return (
    <Paper variant="outlined" sx={{ p: 2, mb: 3 }} data-testid="access">
      <Typography variant="subtitle2" component="h2" sx={{ fontWeight: 700 }}>What Bitport still has in each Workspace</Typography>
      {error && <Alert severity="error" sx={{ mt: 1 }}>{error}</Alert>}
      {!v && !error && <Typography variant="body2" color="text.secondary">Loading…</Typography>}
      {v && <>
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5, maxWidth: '75ch' }}>
          {st.torn_down_at ? `Bitport removed its access on ${spokenDay(st.torn_down_at)}. The history below stays.`
            : st.approved_at ? <>Approved on {spokenDay(st.approved_at)}. Bitport removes its access on {spokenDay(st.teardown_due_at)}; the history below stays.
              To keep the access longer, take the approval back on the <Link component={RouterLink} to={`/report?account=${accountId}`}>final report</Link>.</>
            : 'Bitport keeps its access until this migration is approved as finished.'}
        </Typography>
        <Stack spacing={1.5}>{plan.map((s) => <Side key={s.side} s={s} answer={answers[s.side]} full={full} />)}</Stack>
        {!plan.length && <Typography variant="body2" color="text.secondary">Neither Workspace is connected yet.</Typography>}
        <Stack direction="row" useFlexGap flexWrap="wrap" sx={{ gap: 1, mt: 2 }}>
          {open.length > 0 && <Button size="small" variant="outlined" disabled={busy} onClick={check}>{busy ? 'Asking Google…' : 'Check it still works'}</Button>}
          {operator && there && <Button size="small" component={RouterLink} to={`/gcp-teardown?account=${accountId}`}>Remove it now…</Button>}
        </Stack>
      </>}
    </Paper>
  )
}

export default AccessPanel
