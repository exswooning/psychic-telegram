import { useState } from 'react'
import { Link as RouterLink } from 'react-router-dom'
import { Accordion, AccordionDetails, AccordionSummary, Box, Button, InputAdornment, TextField, Typography } from '@mui/material'
import { ExpandMore as ExpandMoreIcon, Search as SearchIcon } from '@mui/icons-material'
import { Section } from '@/components/MigrationSummary'
import { useFullView } from '@/components/WorkspaceContext'

interface Topic { q: string; a: string; go?: [label: string, path: string] }

/** What a person wants to do, in the words on the buttons. Every answer is how Bitport really behaves: change one with the other. */
const HOW: Topic[] = [
  { q: 'How do I start a migration for a new client?', go: ['Open Migrations', '/migrations'],
    a: 'Press New migration in the menu. You go through a checklist with the client first, and another supervisor approves it. Then the steps open: '
      + 'an admin signs in once for the old Workspace and once for the new one. If nobody at the client is an admin of the old one, each person signs in once through their own link instead. '
      + 'Above Start, choose how often Bitport brings over what is new until the domain switches: every half hour suits most.' },
  { q: 'Nobody at the client is an administrator of the old Workspace. Can they still be migrated?', go: ['Open Get started', '/start'],
    a: 'Yes. Answer "No, they don\'t" in the first step of Get started. It shows how to make the small sign-in file this needs, in about 10 minutes with any work account of the client, and gives you a message for the client\'s people. '
      + 'Each person opens one link and clicks Allow; whoever doesn\'t is left out. Google Keep notes, profile photos, meeting rooms and shared contacts are not migrated this way, and email takes longer. '
      + 'The domain stays with the old Workspace until its administrator, or Google, lets go of it.' },
  { q: 'Google says access is blocked when somebody opens their sign-in link.', go: ['Open Get started', '/start'],
    a: 'Most often they chose a private account, or the link opened inside a chat app: they open it in Chrome or Safari and choose their work account. '
      + 'If it still says so, ask for a picture of the page. A code stands at its foot, and the list of sign-ins says for each code what helps.' },
  { q: 'How do I see how far it is?', go: ['Open Home', '/overview'],
    a: 'Home shows how many people are migrated, about how long is left, and anything that needs you. It keeps going when you close the page.' },
  { q: 'How do I stop it?', go: ['Open Migrations', '/migrations'],
    a: 'Open the migration and press Stop. It finishes what it is doing at that moment, then stops. Nothing already migrated is lost.' },
  { q: 'It stopped, or it is paused. How do I carry on?', go: ['Open Migrations', '/migrations'],
    a: 'If it says Paused, it carries on by itself: Google allows only so much a day. If it stopped, open the migration and press Carry on migrating. It starts where it left off, and nothing is migrated twice.' },
  { q: 'It says something needs me. What do I do?', go: ['Open Home', '/overview'],
    a: 'Open it from Home: it says what is in the way and what to do. Most often a person\'s account is switched off or has no licence, in the old or the new Workspace. Sort that out with the client: the next time Bitport brings over what is new, it goes on with them by itself. To have it at once, press Carry on migrating.' },
  { q: 'How do I know everything is really there?', go: ['Open Migrations', '/migrations'],
    a: 'Once everyone is migrated, Bitport compares every item on both sides and repairs what it can by itself. The Checks tab of the migration says whether both sides match, and what is left for a person to do. What people change or delete themselves in their new accounts is no mistake: it is counted apart and stays as they made it.' },
  { q: 'Someone says an email or a file is missing.', go: ['Open People', '/users'],
    a: 'Find them under People. Their page says what is migrated and what is not. Press Look at everything again, then start the next run from the migration\'s page.' },
  { q: 'People still work in the old Workspace. How do I bring over what is new?', go: ['Open Migrations', '/migrations'],
    a: 'Open the migration, then Migrate. Under Keep the new Workspace up to date, choose how often Bitport brings over what is new, from every half hour to once a day, or press Catch up once and pick a time, or start it now. Changes to what was already migrated come along too: files, shared drives and who is in them, email labels and filters, calendars and who they are shared with, contacts and to-do lists, and once a day new groups and who was added to one. What somebody outside shares later on reaches the new account too. What someone deletes in the old Workspace stays in the new one, and once someone has started using their new account, what they change or remove there stays as they made it. A file edited in both Workspaces keeps the new one\'s version, and is listed under Checks and problems for a person to look at.' },
  { q: 'Can the same people open the same files afterwards?',
    a: 'Yes, colleagues from their new accounts and people outside from the ones they have. Everyone keeps the rights they had: to read, comment or edit. '
      + 'A folder that only chosen people may open stays closed to everyone else, and a shared drive keeps its members and its rules. Nobody gets an email about it. '
      + 'Somebody who has no account in the new Workspace yet gets their access once they have one.' },
  { q: 'Do links inside emails and documents still work afterwards?',
    a: 'Yes. In emails, documents, meetings, to-do lists and comments a link to a colleague\'s file opens the new one, also when that colleague is migrated later. '
      + 'Links that people outside have in their own emails still open the old file, and stop working once the old Workspace is closed.' },
  { q: 'Somebody leaves the client while the migration goes on. What now?', go: ['Open People', '/users'],
    a: 'Nothing stops. When an account is switched off or deleted, or has no licence, Bitport leaves that person out, goes on for everyone else, and tells you once. What was already migrated for them stays. '
      + 'If it was a mistake, have the account switched on again, or give it a licence: Bitport goes on with them by itself. Somebody who only gets another address is followed.' },
  { q: 'Are Google Chat conversations migrated?', go: ['Open Jobs', '/jobs'],
    a: 'Only when the client asks for them; everything else is migrated by itself. Ask the client before the old Workspace is closed, because the conversations are lost with it. '
      + 'To migrate them, open the client\'s old domain on the Jobs page, tick Chat under Migrate and press Start migration. That also works after everything else is finished. Messages that are only an attachment are left out.' },
  { q: 'How does the client get their domain on the new Workspace?', go: ['Open Migrations', '/migrations'],
    a: 'Once everyone is migrated, the migration\'s page lists the steps in order. The old Workspace has to let go of the domain before the new one can have it. Google can take up to two days for that, and up to seven if the old Workspace was bought from a reseller. Emails sent to the domain may not arrive until then, so pick a quiet time. Who may write to a group is not migrated: before the switch, check in the new Workspace that people outside may write to groups like sales@. An account that Bitport made has a password nobody knows: the list names everyone who has never opened theirs, so give each of them a first password. Google deletes the sites somebody built on the domain when the old Workspace lets go of it: the list names who has one, so that they migrate it first. If nobody at the client has the old administrator account, the list says what to ask whoever runs the old Workspace. When the new Workspace has the domain, one click on that page gives each person and group their address on it, extra addresses too. After the switch, Bitport brings over whatever arrived in the meantime.' },
  { q: 'When is a migration finished?', go: ['Open the final report', '/report'],
    a: 'When you approve it on the final report, once the client is happy. From then on Bitport changes nothing in either Workspace, and its access is removed 30 days later. Until then you can undo the approval. The report also says when Bitport last changed something there.' },
  { q: 'Where are past clients?', go: ['Open Migrations', '/migrations'],
    a: 'On Migrations, under Past clients, with when each one ran. History and access, on a client, lists everything Bitport did there and says whether it can still open their Workspaces.' },
  { q: 'Does anything change in the old Workspace?',
    a: 'No data in it is changed or deleted, and people keep working in it until the domain switches.' },
  { q: 'I forgot my password.',
    a: 'Ask whoever runs Bitport for you to set a new one. Nobody can look up the old one.' },
  { q: 'Where are the other tools?', go: ['See all tools', '/tools'],
    a: 'You are in the simple view. Full, at the bottom of the menu, adds the technical tools to it. All tools lists every one.' },
]

const INSIDE: Topic[] = [
  { q: 'Setup finished green, but Checks still says "Propagating". Is something wrong?',
    a: 'No. Google accepts a domain-wide delegation grant in seconds, but handing out tokens for its scopes can take from a few minutes to, rarely, much longer. '
      + 'Setup waits a bounded time and gives up; the grant was still accepted. Look again in a few minutes instead of running setup again, which starts a new wait from zero.' },
  { q: 'Why is Drive so much slower than everything else?',
    a: 'Google allows about 3 Drive writes a second for each account it writes to, and will not raise that on request. Bitport already migrates several files at once for each person to use all of it; '
      + 'more workers past that point only bring more refusals (429), which is slower. Reading is not held back: it has its own, far larger allowance. Refusals are retried by themselves.' },
  { q: 'A job was refused with a message about capacity. Why?',
    a: 'This machine runs only as many large jobs at a time as it has memory and processors for, across every client on it. One more would slow all of them down, so it is refused. Wait for one to finish, or queue it on the Jobs page.' },
  { q: 'What is the difference between a dry run and a real run?',
    a: 'A dry run says what would happen, every step and every file, and writes nothing: no Cloud project, no browser, no data. A real setup takes several minutes, most of it switching on Google\'s APIs one at a time and waiting for the grant to work.' },
  { q: 'Why does the coverage audit say "Unprobed" instead of 0%?',
    a: '0% would mean somebody looked and found nothing of that kind. Unprobed means nobody has looked yet, so the answer is not known. Run the audit to turn each one into ABSENT or COVERED.' },
]

const Topics = ({ list }: { list: Topic[] }) => <>{list.map(({ q, a, go }) =>
  <Accordion key={q} variant="outlined" disableGutters sx={{ '&:not(:last-of-type)': { borderBottom: 0 } }}>
    <AccordionSummary expandIcon={<ExpandMoreIcon />}><Typography fontWeight={500}>{q}</Typography></AccordionSummary>
    <AccordionDetails><Typography sx={{ maxWidth: '70ch' }}>{a}</Typography>
      {go && <Button component={RouterLink} to={go[1]} size="small" sx={{ mt: 1 }}>{go[0]}</Button>}</AccordionDetails>
  </Accordion>)}</>

const HelpSystem = () => {
  const full = useFullView()
  const [search, setSearch] = useState('')
  const words = search.toLowerCase().trim().split(/\s+/)
  const match = (t: Topic) => words.every((w) => `${t.q} ${t.a}`.toLowerCase().includes(w))
  // A search looks everywhere: whoever types "429" wants the answer, whichever view they are in.
  const how = HOW.filter(match), inside = full || search.trim() ? INSIDE.filter(match) : []

  return (
    <Box>
      <Typography variant="h4" sx={{ fontWeight: 700, mb: 0.5 }}>Help</Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 3 }}>What do you want to do?</Typography>
      <TextField fullWidth size="small" placeholder="Search help" inputProps={{ 'aria-label': 'Search help' }} value={search} onChange={(e) => setSearch(e.target.value)}
        InputProps={{ startAdornment: <InputAdornment position="start"><SearchIcon color="action" /></InputAdornment> }} sx={{ mb: 3, maxWidth: 560 }} />
      <Topics list={how} />
      {inside.length > 0 && <Box sx={{ mt: how.length ? 4 : 0 }}><Section title="How it works inside"><Topics list={inside} /></Section></Box>}
      {!how.length && !inside.length && <Typography color="text.secondary">Nothing matches “{search}”.</Typography>}
    </Box>
  )
}

export default HelpSystem
