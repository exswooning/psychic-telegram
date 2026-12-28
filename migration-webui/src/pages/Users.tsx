import { useMemo, useState } from 'react'
import { Link as RouterLink, useNavigate } from 'react-router-dom'
import {
  Alert, Box, Chip, InputAdornment, LinearProgress, Link, Paper, Stack, Table, TableBody, TableCell, TableContainer, TableHead,
  TablePagination, TableRow, TextField, Typography,
} from '@mui/material'
import { Search as SearchIcon } from '@mui/icons-material'
import { useMigrationStore } from '@/store'
import { spokenTime, statusColor, statusLabel } from '@/utils/formatters'

/** Whoever is stuck comes first: they are who this page gets opened for. */
const GROUPS: [label: string, states: string[]][] = [
  ['Stopped', ['needs_attention', 'failed', 'paused', 'retrying']],
  ['In progress', ['in_progress']],
  ['Waiting', ['waiting', 'not_started']],
  ['Migrated', ['completed']],
]
const groupOf = (status: string) => Math.max(0, GROUPS.findIndex(([, states]) => states.includes(status)))

const Users = () => {
  const navigate = useNavigate()
  const { users, error, lastUpdate, isLoading } = useMigrationStore()
  const [search, setSearch] = useState('')
  const [group, setGroup] = useState<number | null>(null)
  const [page, setPage] = useState(0)
  const [perPage, setPerPage] = useState(25)

  const shown = useMemo(() => {
    const text = search.trim().toLowerCase()
    return users.filter((u) => (group === null || groupOf(u.status) === group) && `${u.name} ${u.email}`.toLowerCase().includes(text))
      .sort((a, b) => groupOf(a.status) - groupOf(b.status) || a.email.localeCompare(b.email))
  }, [users, search, group])
  const choose = (g: number | null) => { setGroup(g); setPage(0) }
  const filter = (label: string, count: number, g: number | null) =>
    <Chip key={label} label={`${label} ${count.toLocaleString()}`} onClick={() => choose(g)} aria-pressed={group === g}
      color={group === g ? 'primary' : 'default'} variant={group === g ? 'filled' : 'outlined'} />

  return (
    <Box>
      <Typography variant="h4" sx={{ fontWeight: 700, mb: 0.5 }}>People</Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 3 }}>
        Everyone in this migration, and how far each one is. Open a person to see their files, email and what is left.
      </Typography>

      {error && <Alert severity="warning" sx={{ mb: 2 }}>Bitport can't be reached right now. This is how things were {spokenTime(lastUpdate)}.</Alert>}

      <Stack direction={{ xs: 'column', md: 'row' }} gap={2} alignItems={{ md: 'center' }} sx={{ mb: 2 }}>
        <TextField size="small" placeholder="Search by name or email" value={search} sx={{ minWidth: { md: 320 } }}
          inputProps={{ 'aria-label': 'Search people by name or email' }} onChange={(e) => { setSearch(e.target.value); setPage(0) }}
          InputProps={{ startAdornment: <InputAdornment position="start"><SearchIcon color="action" /></InputAdornment> }} />
        <Stack direction="row" gap={1} flexWrap="wrap" role="group" aria-label="Show">
          {filter('Everyone', users.length, null)}
          {GROUPS.map(([label], g) => [label, users.filter((u) => groupOf(u.status) === g).length, g] as const)
            .filter(([, count, g]) => count > 0 || group === g).map(([label, count, g]) => filter(label, count, g))}
        </Stack>
      </Stack>

      <TableContainer component={Paper} variant="outlined">
        <Table>
          <TableHead><TableRow><TableCell sx={{ width: '42%' }}>Person</TableCell><TableCell>Where they are</TableCell></TableRow></TableHead>
          <TableBody>
            {shown.slice(page * perPage, (page + 1) * perPage).map((u) => {
              const to = `/users/${encodeURIComponent(u.email)}`
              return <TableRow hover key={u.email} onClick={() => navigate(to)} sx={{ cursor: 'pointer' }} data-testid={`person-${u.email}`}>
                <TableCell sx={{ verticalAlign: 'top', wordBreak: 'break-word' }}>
                  <Link component={RouterLink} to={to} color="text.primary" underline="hover" fontWeight={500} onClick={(e) => e.stopPropagation()}>{u.name}</Link>
                  <Typography variant="body2" color="text.secondary">{u.email}</Typography>
                </TableCell>
                <TableCell sx={{ verticalAlign: 'top' }}>
                  <Chip label={statusLabel(u.status)} size="small" color={statusColor(u.status)} variant="outlined" />
                  <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5, maxWidth: '60ch' }}>{u.currentOperation}</Typography>
                  {u.progress > 0 && u.progress < 100 && <LinearProgress variant="determinate" value={u.progress} aria-label={`${u.progress}% of what was found for ${u.name}`}
                    sx={{ mt: 1, height: 6, borderRadius: 3, maxWidth: 320 }} />}
                </TableCell>
              </TableRow>
            })}
          </TableBody>
        </Table>
        {shown.length === 0 && <Typography color="text.secondary" sx={{ p: 3 }}>
          {isLoading ? 'Loading…' : users.length ? 'Nobody matches that.' : 'Nobody is here yet. People show up once a migration has been set up.'}
        </Typography>}
        {shown.length > 25 && <TablePagination component="div" labelRowsPerPage="People per page" rowsPerPageOptions={[25, 50, 100]} count={shown.length}
          rowsPerPage={perPage} page={page} onPageChange={(_, p) => setPage(p)} onRowsPerPageChange={(e) => { setPerPage(Number(e.target.value)); setPage(0) }} />}
      </TableContainer>
    </Box>
  )
}

export default Users
