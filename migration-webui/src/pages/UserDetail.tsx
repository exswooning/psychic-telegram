import { Link as RouterLink, useNavigate, useParams } from 'react-router-dom'
import { Alert, Avatar, Box, Button, Chip, LinearProgress, List, ListItem, ListItemText, Paper, Stack, Typography } from '@mui/material'
import { ArrowBack as ArrowBackIcon } from '@mui/icons-material'
import { useMigrationStore } from '@/store'
import { SERVICE_WORDS, statusColor, statusLabel } from '@/utils/formatters'
import ReopenUser from '@/components/ReopenUser'
import { useWorkspaceContext } from '@/components/WorkspaceContext'
import { chosenMigration } from '@/api/migration'
import { tint } from '@/theme'
import type { ServiceProgress } from '@/types'

const count = (s: ServiceProgress) => s.itemsTotal > s.itemsCompleted
  ? `${s.itemsCompleted.toLocaleString()} of ${s.itemsTotal.toLocaleString()} migrated` : `${s.itemsCompleted.toLocaleString()} migrated`

const UserDetail = () => {
  const { email } = useParams<{ email: string }>()
  const navigate = useNavigate()
  const { users, isLoading } = useMigrationStore()
  const own = useWorkspaceContext()?.account?.id, id = Number(chosenMigration()) || own
  const user = users.find((u) => u.email === email)
  const back = <Button startIcon={<ArrowBackIcon />} onClick={() => navigate(-1)} variant="outlined" size="small" sx={{ mb: 3 }}>Back</Button>
  if (!user) return <Box>{back}{isLoading ? <LinearProgress aria-label="Loading" /> : <Alert severity="info"
    action={<Button component={RouterLink} to="/users" color="inherit" size="small">See everyone</Button>}>{email} is not in this migration.</Alert>}</Box>

  // The words for "verification" are the check's own, on the migration's page: here it was a zero that never moved.
  const kinds = Object.entries(user.details ?? {}).filter(([k]) => SERVICE_WORDS[k]) as [string, ServiceProgress][]
  const found = kinds.filter(([, s]) => s.itemsTotal > 0 || s.itemsCompleted > 0), none = kinds.filter((k) => !found.includes(k)).map(([k]) => SERVICE_WORDS[k])

  return (
    <Box>
      {back}
      <Stack direction="row" gap={2} alignItems="center" flexWrap="wrap" useFlexGap>
        <Avatar sx={[{ width: 56, height: 56, fontSize: 24 }, tint(statusColor(user.status))]}>{user.name.charAt(0)}</Avatar>
        <Box sx={{ minWidth: 0, wordBreak: 'break-word' }}>
          <Typography variant="h4" component="h1" sx={{ fontWeight: 700 }}>{user.name}</Typography>
          <Typography color="text.secondary">{user.email}</Typography>
        </Box>
        <Chip label={statusLabel(user.status)} color={statusColor(user.status)} variant="outlined" />
      </Stack>
      <Typography sx={{ mt: 2 }}>{user.currentOperation}</Typography>
      {user.progress > 0 && user.progress < 100 && <LinearProgress variant="determinate" value={user.progress}
        aria-label={`${user.progress}% of what was found is migrated`} sx={{ mt: 1.5, height: 10, borderRadius: 5, maxWidth: 560 }} />}
      {user.errors > 0 && <Alert severity="warning" sx={{ mt: 3 }}
        action={id ? <Button component={RouterLink} to={`/migrations/${id}?tab=checks`} color="inherit" size="small">See what is left</Button> : undefined}>
        {user.errors === 1 ? '1 item is' : `${user.errors.toLocaleString()} items are`} not migrated yet. Bitport tries again by itself in the next run.</Alert>}

      <Typography variant="h5" component="h2" sx={{ mt: 4, mb: 1.5 }}>What is migrated</Typography>
      {found.length > 0 && <Paper variant="outlined"><List disablePadding>{found.map(([k, s], i) =>
        <ListItem key={k} divider={i < found.length - 1}><ListItemText primary={SERVICE_WORDS[k]} secondary={count(s)} primaryTypographyProps={{ fontWeight: 500 }} /></ListItem>)}</List></Paper>}
      {none.length > 0 && <Typography color="text.secondary" sx={{ mt: found.length ? 1.5 : 0 }}>
        {user.status === 'completed' ? 'Nothing was found for' : 'Nothing yet for'}: {none.join(', ')}.</Typography>}

      <Box sx={{ mt: 4 }}><ReopenUser email={user.email} /></Box>
    </Box>
  )
}

export default UserDetail
