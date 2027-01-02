import React, { useEffect, useRef, useState } from 'react'
import {
  Box, Typography, Card, CardContent, Stack, TextField, Button, Alert,
  LinearProgress, Chip, Table, TableBody, TableCell, TableHead, TableRow,
} from '@mui/material'
import { DeleteForever as TeardownIcon } from '@mui/icons-material'
import { startTeardown, fetchTeardownStatus, fetchTeardownKnown, TeardownStatus, KnownTenant, sendTeardownNotice, sendTeardownCode } from '@/api/controlPlane'
import DeviceHandoff from '@/components/DeviceHandoff'
import ReasonCodeDialog from '@/components/ReasonCodeDialog'
import LifecycleChip from '@/components/LifecycleChip'
import GcloudHeld from '@/components/GcloudHeld'
import { chosenMigration } from '@/api/migration'

/**
 * Superadmin-only: delete a GCP project and/or revoke a domain-wide
 * delegation entry -- the reverse of Quick Setup. Built to replace the
 * manual SSH-plus-Playwright cleanup this exact cleanup work required
 * before teardown_tenant.py existed (see provision_gcp.delete_project()
 * and dwd_helper.revoke(), both new this pass). Either field can be left
 * blank to do only the other half.
 */
/** How each phase status prints in the transcript block. */
const PHASE_MARK: Record<string, string> = {
  ok: 'ok  ',
  failed: 'FAIL',
  unverified: '????',   // done, but nothing confirmed it
  skipped: 'skip',
}

const GcpTeardown: React.FC = () => {
  const [project, setProject] = useState('')
  const [clientId, setClientId] = useState('')
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [ask, setAsk] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [status, setStatus] = useState<TeardownStatus | null>(null)
  const [known, setKnown] = useState<KnownTenant[]>([])
  // The client chosen at the top first; every client when it has nothing on file, or when asked.
  const [everyone, setEveryone] = useState(false)
  const mine = known.filter((t) => String(t.accountId) === chosenMigration())
  const shown = everyone || !mine.length ? known : mine
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null)

  const poll = () => {
    return fetchTeardownStatus().then(setStatus).catch(() => {})
  }

  useEffect(() => {
    poll()
    fetchTeardownKnown().then((r) => setKnown(r.tenants || [])).catch(() => {})
    return () => { if (pollRef.current) clearInterval(pollRef.current) }
  }, [])

  useEffect(() => {
    if (status?.running && !pollRef.current) {
      pollRef.current = setInterval(poll, 3000)
    } else if (!status?.running && pollRef.current) {
      clearInterval(pollRef.current)
      pollRef.current = null
    }
  }, [status?.running])

  const canLaunch = (project.trim() || clientId.trim()) && email.trim() && password && !status?.running

  const launch = async (reason: string) => {
    setBusy(true); setError(null)
    try {
      const r = await startTeardown(reason, email.trim(), password, {
        project: project.trim(), clientId: clientId.trim(),
      })
      if (!r.ok) throw new Error(r.detail || 'could not start')
      setAsk(false)
      await poll()
    } catch (e: unknown) {
      setError((e instanceof Error ? e.message : String(e)))
    } finally {
      setPassword('')
      setBusy(false)
    }
  }

  const result = status?.result
  // "not ok" covers both a real failure and a check that could not run, and
  // they need different words: one sends someone to fix something, the other
  // to re-run a verification.
  const anyFailed = !!result?.phases.some((p) => p.status === 'failed')

  return (
    <Box>
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 0.5 }}>
        <TeardownIcon color="action" />
        <Typography variant="h4" sx={{ fontWeight: 700 }}>GCP Teardown</Typography>
      </Stack>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
        Delete a throwaway GCP project and/or revoke its domain-wide
        delegation entry by hand. The project delete is soft (30-day recovery); the
        delegation revoke is not. A migrated pair is torn down on its own only 30 days
        after someone clicks <strong>Approve as complete</strong> on its Final Report —
        never without that click. Its state is in the Lifecycle column below.
      </Typography>
      <GcloudHeld />

      {known.length > 0 && (
        <Card elevation={0} sx={{ borderRadius: 2, border: '1px solid', borderColor: 'divider', mb: 3 }}>
          <CardContent>
            <Typography variant="h6" sx={{ fontWeight: 600, mb: 0.5 }}>On file</Typography>
            <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
              The project and client id below are read out of each tenant's
              service-account key -- the form needs one of them and cannot
              find it on its own. Use fills the form; nothing runs until you
              confirm.
            </Typography>
            <Box sx={{ overflowX: 'auto' }}>
              <Table size="small" data-testid="teardown-known">
                <TableHead>
                  <TableRow>
                    <TableCell>Client</TableCell>
                    <TableCell>Lifecycle</TableCell>
                    <TableCell>Side</TableCell>
                    <TableCell>Domain</TableCell>
                    <TableCell>Admin</TableCell>
                    <TableCell>GCP project</TableCell>
                    <TableCell>DWD client id</TableCell>
                    <TableCell />
                  </TableRow>
                </TableHead>
                <TableBody>
                  {shown.map((t) => (
                    <TableRow key={`${t.accountId}-${t.side}`} hover>
                      <TableCell>{t.accountName || t.accountEmail || t.accountId}</TableCell>
                      <TableCell><LifecycleChip accountId={t.accountId} /></TableCell>
                      <TableCell><Chip size="small" label={t.side} /></TableCell>
                      <TableCell>{t.domain || '--'}</TableCell>
                      <TableCell>{t.adminEmail || '--'}</TableCell>
                      <TableCell sx={{ fontFamily: 'monospace', fontSize: 12 }}>
                        {t.projectId || (t.keyPresent ? '--' : 'no key on disk')}
                      </TableCell>
                      <TableCell sx={{ fontFamily: 'monospace', fontSize: 12 }}>
                        {t.clientId || '--'}
                      </TableCell>
                      <TableCell>
                        <Button
                          size="small"
                          disabled={!t.projectId && !t.clientId}
                          onClick={() => {
                            setProject(t.projectId)
                            setClientId(t.clientId)
                            setEmail(t.adminEmail)
                          }}
                        >Use</Button>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </Box>
            {shown.length < known.length && <Button size="small" sx={{ mt: 1 }} onClick={() => setEveryone(true)}>Show every client</Button>}
          </CardContent>
        </Card>
      )}

      <Card elevation={0} sx={{ borderRadius: 2, border: '1px solid', borderColor: 'divider' }}>
        <CardContent>
          <Stack spacing={2} sx={{ maxWidth: 480 }}>
            <TextField size="small" label="GCP project ID (optional)"
                       placeholder="wsmig-src-12345"
                       value={project} onChange={(e) => setProject(e.target.value)} />
            <TextField size="small" label="DWD client ID (optional)"
                       placeholder="107479933434636662752"
                       value={clientId} onChange={(e) => setClientId(e.target.value)} />
            <TextField size="small" label="Super admin email"
                       value={email} onChange={(e) => setEmail(e.target.value)} />
            <TextField size="small" label="Super admin password" type="password"
                       value={password} onChange={(e) => setPassword(e.target.value)} />
            <Button variant="outlined" color="error" disabled={!canLaunch}
                    onClick={() => setAsk(true)}>
              {status?.running ? 'Running…' : 'Tear down'}
            </Button>
          </Stack>

          {status?.running && status.handoff && (
            <Box sx={{ mt: 3, maxWidth: 640 }}>
              <DeviceHandoff side="teardown" handoff={status.handoff}
                             sendNotice={sendTeardownNotice} sendCode={sendTeardownCode} />
            </Box>
          )}

          {status?.running && (
            <Box sx={{ mt: 3, maxWidth: 480 }}>
              {typeof status.progressPct === 'number' ? (
                <LinearProgress variant="determinate" value={status.progressPct} />
              ) : (
                <LinearProgress />
              )}
              {/* No narration -- see QuickTenantSetup.tsx's own comment
                  on this pattern. */}
              <Stack direction="row" justifyContent="flex-end" sx={{ mt: 0.5 }}>
                {typeof status.progressPct === 'number' && (
                  <Typography variant="caption" color="text.secondary"
                              sx={{ fontVariantNumeric: 'tabular-nums' }}>
                    {status.progressPct}%
                  </Typography>
                )}
              </Stack>
            </Box>
          )}

          {error && <Alert severity="error" sx={{ mt: 2 }}>{error}</Alert>}

          {result && (
            <Box sx={{ mt: 3 }}>
              <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 0.5 }}>
                <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>Result</Typography>
                {/* Three outcomes, not two. A phase whose ACTION succeeded
                    and whose CHECK could not run is not a failure: the DWD
                    revoke reported FAIL for a delegation it had already
                    deleted, and an operator went looking in Admin Console
                    for a row that was not there. Nor is it "ok" -- nothing
                    confirmed it. */}
                <Chip size="small"
                      label={result.ok ? 'ok'
                        : anyFailed ? 'failed' : 'unverified'}
                      color={result.ok ? 'success'
                        : anyFailed ? 'error' : 'warning'}
                      variant={result.ok ? 'outlined' : 'filled'} />
              </Stack>
              {!result.ok && !anyFailed && (
                <Alert severity="warning" sx={{ mb: 1 }}>
                  Every action was performed and confirmed; one of the checks
                  that it landed could not run. Re-running is the check —
                  revoking a grant that is already gone reports success and
                  changes nothing.
                </Alert>
              )}
              <Box component="pre" sx={{
                fontSize: 11, p: 1.5, bgcolor: 'action.hover', borderRadius: 1,
                overflowX: 'auto', maxHeight: 260, whiteSpace: 'pre-wrap', m: 0,
              }}>
                {result.phases.map((p) =>
                  `${PHASE_MARK[p.status] ?? '..  '} `
                  + `${p.name}${p.detail ? '  ' + p.detail : ''}`
                ).join('\n')}
              </Box>
            </Box>
          )}
        </CardContent>
      </Card>

      <ReasonCodeDialog
        open={ask} busy={busy} error={error}
        destructive confirmPhrase="TEARDOWN"
        title="Tear down GCP project / DWD delegation"
        description={
          <>
            {project.trim() && <>Deletes project <strong>{project.trim()}</strong> (soft-deleted, recoverable for 30 days). </>}
            {clientId.trim() && <>Revokes client ID <strong>{clientId.trim()}</strong>'s domain-wide delegation entry (not undoable). </>}
            Opens a browser and signs in as <strong>{email || 'the admin'}</strong> to do it. The password is used once and never stored.
          </>
        }
        onCancel={() => { setAsk(false); setError(null) }}
        onConfirm={launch}
      />
    </Box>
  )
}

export default GcpTeardown
