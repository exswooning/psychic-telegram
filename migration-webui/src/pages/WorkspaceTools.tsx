import { useEffect, useState } from 'react'
import { Link as RouterLink } from 'react-router-dom'
import { Box, InputAdornment, Paper, Stack, TextField, Typography } from '@mui/material'
import { Search } from '@mui/icons-material'
import { fetchMe } from '@/api/controlPlane'
import { FeatureGroup, findFeatures } from '@/workspaceFeatures'
import { useWorkspaceContext } from '@/components/WorkspaceContext'
import { ToolIcon } from '@/components/WorkspaceIcons'

const groups: [FeatureGroup, string, string][] = [
  ['Start', 'Set up', 'Connect the two Workspaces and choose who goes where'],
  ['Move', 'Migrate', 'Start, schedule and follow the work'],
  ['Review', 'Check', 'See what arrived, what is left, and why'],
  ['Manage', 'Manage', 'Settings, accounts and clean-up'],
]
export default function WorkspaceTools() {
  const ctx = useWorkspaceContext()
  const [account, setAccount] = useState(ctx?.account || null)
  const [query, setQuery] = useState('')
  useEffect(() => { if (ctx?.account) setAccount(ctx.account); else fetchMe().then(setAccount).catch(() => {}) }, [ctx?.account])
  const found = findFeatures(query, !!account?.is_superadmin, !!account?.seed_enabled).filter((f) => f.path !== '/tools')
  return <Stack spacing={4}>
    <Box><Typography variant="h2" component="h1">All tools</Typography><Typography color="text.secondary" sx={{ mt: 1 }}>Everything your account can use, grouped by what you are doing.</Typography></Box>
    <TextField value={query} onChange={(e) => setQuery(e.target.value)} label="Find a tool" placeholder="Try email, sharing or repair" InputProps={{ startAdornment: <InputAdornment position="start"><Search /></InputAdornment> }} sx={{ maxWidth: 560 }} />
    {groups.map(([group, title, about]) => {
      const tools = found.filter((f) => f.group === group)
      return tools.length > 0 && <Box component="section" key={group} aria-label={title}>
        <Typography variant="h5" component="h2">{title}</Typography><Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>{about}</Typography>
        <Box sx={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(270px, 1fr))', gap: 1.5 }}>
          {tools.map((f) => <Paper key={f.path} variant="outlined" component={RouterLink} to={f.path} sx={{ p: 2, color: 'inherit', textDecoration: 'none', display: 'flex', gap: 2, '&:hover': { bgcolor: 'action.hover' } }}>
            <Box sx={{ color: 'primary.main', pt: .25 }}><ToolIcon path={f.path} size={24} /></Box>
            <Box><Typography sx={{ fontWeight: 500 }}>{f.label}</Typography><Typography variant="body2" color="text.secondary">{f.description}</Typography></Box>
          </Paper>)}
        </Box>
      </Box>
    })}
    {!found.length && <Typography color="text.secondary">No matching tools. Try another service or task.</Typography>}
  </Stack>
}
