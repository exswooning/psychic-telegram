import { Link as RouterLink } from 'react-router-dom'
import { Box, Button, FormControlLabel, Radio, RadioGroup, Stack, Switch, Typography } from '@mui/material'
import { useMigrationStore } from '@/store'
import { Section } from '@/components/MigrationSummary'
import { setFullView, useFullView, useWorkspaceContext } from '@/components/WorkspaceContext'

/** Only what really does something. A page of switches that were wired to nothing used to live here. */
const Settings = () => {
  const { darkMode, toggleDarkMode } = useMigrationStore()
  const full = useFullView()
  const supervisor = !!useWorkspaceContext()?.account?.is_superadmin
  const view = (value: string, name: string, what: string) => <FormControlLabel value={value} control={<Radio />} sx={{ alignItems: 'flex-start', mb: 1 }}
    label={<Box sx={{ pt: 1 }}><Typography fontWeight={500}>{name}</Typography><Typography variant="body2" color="text.secondary">{what}</Typography></Box>} />
  return (
    <Stack spacing={4} sx={{ maxWidth: 720 }}>
      <Typography variant="h4" sx={{ fontWeight: 700 }}>Settings</Typography>
      <Section title="How much to show">
        <RadioGroup value={full ? 'full' : 'simple'} onChange={(e) => setFullView(e.target.value === 'full')} aria-label="How much to show">
          {view('simple', 'Simple', 'What you need from day to day: how far each migration is, what needs you, and its people.')}
          {view('full', 'Full', 'Adds the technical tools to the menu, and how each run works to its page.')}
        </RadioGroup>
      </Section>
      <Section title="Colours"><FormControlLabel control={<Switch checked={darkMode} onChange={toggleDarkMode} />} label="Dark" /></Section>
      <Section title="Password and sign-ins">
        <Typography>To change your password, ask whoever runs Bitport for you. A supervisor can add someone new.</Typography>
        {supervisor && <Button component={RouterLink} to="/admin/accounts" sx={{ mt: 1, ml: -2 }}>Open Accounts</Button>}
      </Section>
      {full && <Section title="Access to this server">
        <Typography color="text.secondary">webui.py and api_server.py listen on 127.0.0.1 only. What lets a browser in is the SSH tunnel or the web server in front of them, not a setting on this page.
          The Deploy page says how to reach them from your own machine.</Typography>
      </Section>}
    </Stack>
  )
}

export default Settings
