import React from 'react'
import {
  Box,
  Button,
  Typography,
  Card,
  CardContent,
  Grid,
  Chip,
  Stack,
  Avatar,
  Paper,
  Alert,
  AlertTitle,
} from '@mui/material'
import {
  CheckCircle as SuccessIcon,
  Error as ErrorIcon,
  People as PeopleIcon,
  Email as EmailIcon,
  CloudDone as DriveIcon,
  Event as CalendarIcon,
  Group as GroupIcon,
  Storage as StorageIcon,
  TaskAlt as TaskIcon,
  Forum as ChatIcon,
} from '@mui/icons-material'
import { useMigrationStore } from '@/store'
import RunReports from '@/components/RunReports'
import ApproveComplete from '@/components/ApproveComplete'
import Incidents from '@/components/Incidents'
import { setFullView, useFullView } from '@/components/WorkspaceContext'
import { useViewedAccount } from '@/hooks/useViewedAccount'
import { workspaceUI } from '@/workspace'
import { tint } from '@/theme'

const FinalReport: React.FC = () => {
  const { report } = useMigrationStore()
  const aid = useViewedAccount()
  // Simple: the totals and the approval, for this client. It opened on every client's incidents and "latest FAIL" (lesson 191).
  const full = useFullView() || !workspaceUI
  const technical = full ? <><Incidents /><RunReports accountId={aid} /></> : null

  // /api/spa/report answers with a fully ZEROED object, never null, when no
  // migration has run -- so `!report` was never once true and the honest
  // fallback below was unreachable. What rendered instead was a green
  // "Migration Complete -- 0 of 0 users migrated successfully in --", which
  // is the worst possible reading of an empty ledger: it is the same screen
  // a real completed migration produces, and this project's ledger HAS been
  // reset (see reset_drive_ledger), which zeroes a finished run's numbers.
  // "Never ran" and "ran and moved nothing" must not look alike.
  if (!report || report.totalUsers === 0) {
    return (
      <Box>
        <Typography variant="h4" sx={{ fontWeight: 700, mb: 2 }}>Final Report</Typography>
        {/* Saved reports do not depend on anything running, so they are here
            even when the live summary below has nothing to say. */}
        {technical}
        {full && <ApproveComplete />}
        <Alert severity="info" sx={{ mt: 2 }}>{full ? 'No live summary yet. Run a migration, then generate a report above.' : 'Nothing has been migrated yet, so there is nothing to report.'}</Alert>
      </Box>
    )
  }

  // Finishing is not the same as succeeding. A run that moved nobody, or
  // lost users on the way, must not be announced in success green.
  const clean = report.failedUsers === 0 && report.successfulUsers === report.totalUsers
  const left = report.totalUsers - report.successfulUsers

  const stats = [
    { label: 'People', value: report.totalUsers, icon: <PeopleIcon />, color: 'primary' },
    { label: 'Migrated', value: report.successfulUsers, icon: <SuccessIcon />, color: 'success' },
    { label: 'Not finished', value: left, icon: <ErrorIcon />, color: 'error' },
    { label: 'Data migrated', value: report.dataMigrated, icon: <StorageIcon />, color: 'secondary' },
    { label: 'Emails', value: report.emailsMigrated, icon: <EmailIcon />, color: 'info' },
    { label: 'Files', value: report.driveFilesMigrated, icon: <DriveIcon />, color: 'primary' },
    { label: 'Folders', value: report.driveFoldersMigrated ?? 0, icon: <DriveIcon />, color: 'primary' },
    { label: 'Calendar events', value: report.calendarEvents, icon: <CalendarIcon />, color: 'success' },
    { label: 'Contacts', value: report.contacts, icon: <PeopleIcon />, color: 'secondary' },
    { label: 'Tasks', value: report.tasks ?? 0, icon: <TaskIcon />, color: 'success' },
    { label: 'Chat messages', value: report.chatMessages ?? 0, icon: <ChatIcon />, color: 'info' },
    { label: 'Groups', value: report.groups, icon: <GroupIcon />, color: 'info' },
    { label: 'Shared drives', value: report.sharedDrives, icon: <DriveIcon />, color: 'warning' },
  ].filter((s, i) => full || i < 2 || Number.parseFloat(String(s.value)) > 0)

  return (
    <Box>
      <Typography variant="h4" sx={{ fontWeight: 700, mb: 0.5 }}>Final Report</Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 3 }}>{full ? 'Migration completion summary and downloadable reports' : 'What was migrated, to share with the client, and where you approve the migration as finished.'}</Typography>

      {technical}
      {full && <ApproveComplete />}

      <Alert severity={clean ? 'success' : report.failedUsers > 0 ? 'warning' : 'info'} sx={{ mb: 3 }}>
        <AlertTitle>{clean ? 'Everyone is migrated' : 'Not everyone is migrated yet'}</AlertTitle>
        {report.successfulUsers} of {report.totalUsers} people are
        migrated{report.totalDuration && report.totalDuration !== '\u2014'
          ? ` in ${report.totalDuration}`
          : ''}.
        {/* The duration comes from the job object, which a service restart
            clears -- so it is "\u2014" on any report read after one. An em
            dash is the honest unknown, but "migrated successfully in \u2014."
            reads as a broken sentence rather than a missing fact, so the
            clause is dropped instead of rendered empty. */}
        {left > 0 && ` ${left} ${left === 1 ? 'is' : 'are'} not finished${report.failedUsers > 0 ? `; for ${report.failedUsers} of them something went wrong` : ''}.`}
      </Alert>

      <Grid container spacing={2} sx={{ mb: 3 }}>
        {stats.map((stat) => (
          <Grid item xs={6} sm={4} md={2} key={stat.label}>
            <Card elevation={0} sx={{ borderRadius: 2, border: '1px solid', borderColor: 'divider', textAlign: 'center' }}>
              <CardContent sx={{ p: 2 }}>
                <Avatar sx={[{ mx: 'auto', mb: 1 }, tint(stat.color)]}>
                  {stat.icon}
                </Avatar>
                <Typography variant="h5" sx={{ fontWeight: 700 }}>{typeof stat.value === 'number' ? stat.value.toLocaleString() : stat.value}</Typography>
                <Typography variant="caption" color="text.secondary">{stat.label}</Typography>
              </CardContent>
            </Card>
          </Grid>
        ))}
      </Grid>

      {!full && <><ApproveComplete /><Button onClick={() => setFullView(true)}>Show the technical details</Button></>}
      {full && <Card elevation={0} sx={{ borderRadius: 2, border: '1px solid', borderColor: 'divider', mb: 3 }}>
        <CardContent sx={{ p: 3 }}>
          <Typography variant="h6" sx={{ fontWeight: 600, mb: 2 }}>Performance Summary</Typography>
          {report.totalDuration === '\u2014' && (
            <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
              Timing is measured from the running job, which a service restart
              clears — so it is unavailable for a run that finished before the
              last restart. The item counts above come from the ledger and are
              unaffected.
            </Typography>
          )}
          <Grid container spacing={3}>
            <Grid item xs={12} sm={4}>
              <Typography variant="caption" color="text.secondary">Total Duration</Typography>
              <Typography variant="h5" sx={{ fontWeight: 700 }}>{report.totalDuration}</Typography>
            </Grid>
            <Grid item xs={12} sm={4}>
              <Typography variant="caption" color="text.secondary">Average Throughput</Typography>
              <Typography variant="h5" sx={{ fontWeight: 700 }}>{report.averageThroughput}</Typography>
            </Grid>
            <Grid item xs={12} sm={4}>
              <Typography variant="caption" color="text.secondary">Average Speed</Typography>
              <Typography variant="h5" sx={{ fontWeight: 700 }}>{report.averageSpeed}</Typography>
            </Grid>
            <Grid item xs={12}>
              {/* Not "verification": this is the share of users the ledger has
                  not marked FAILED, and nothing was compared against the
                  target to get it. Shown as a count, like the rest of the
                  tool; the checks that do compare the tenants are the
                  fidelity benchmarks in the report above. */}
              <Typography variant="caption" color="text.secondary">Users finished without a failure</Typography>
              <Typography variant="h5" sx={{ fontWeight: 700 }} data-testid="users-clean">
                {report.totalUsers - report.failedUsers} of {report.totalUsers}
              </Typography>
              <Typography variant="caption" color="text.secondary">
                Taken from the ledger. Whether the target actually holds the data is what the fidelity
                benchmarks in a report check.
              </Typography>
            </Grid>
          </Grid>
        </CardContent>
      </Card>}

    </Box>
  )
}

export default FinalReport