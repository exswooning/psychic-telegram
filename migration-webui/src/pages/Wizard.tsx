import React, { useCallback, useEffect, useState } from 'react'
import { useSearchParams, useNavigate } from 'react-router-dom'
import {
  Box, Typography, Card, CardContent, CardActionArea,
  Chip, Button, TextField, Grid, Alert, Divider, RadioGroup, FormControlLabel,
  Radio, LinearProgress, Stack, IconButton, Tooltip, Tabs, Tab,
  InputAdornment,
} from '@mui/material'
import {
  Refresh as RefreshIcon, Grass as SeedIcon, RocketLaunch as MigrateIcon,
  ArrowBack as BackIcon,
  AddCircleOutline as NewMigrationIcon,
  Visibility as ShowIcon, VisibilityOff as HideIcon,
  CheckCircle as PickedIcon, Domain as TenantIcon,
} from '@mui/icons-material'
import {
  fetchStatus, checkStep, fetchConfig, saveConfig, setRunMode, fetchActions,
  uploadCredential, fetchDwd, checkDwdNow, diagnoseScopes, ActionSpec,
  StatusPayload, ConfigFields, ConfigPayload, DwdPayload, ScopeDiagnosis, UploadKind,
} from '@/api/client'
import { useViewedAccount } from '@/hooks/useViewedAccount'
import { fetchMe, startFullSetup, fetchFullSetupStatus, fetchAllDomains, fetchTenantConfigStatus } from '@/api/controlPlane'
import type { FullSetupStatus } from '@/api/controlPlane'
import MfaBanner from '@/components/MfaBanner'
import SeedDomainPicker from '@/components/SeedDomainPicker'
import AuthenticatorCode from '@/components/AuthenticatorCode'
import { repairConsoleSetup } from '@/api/client'
import JobRunner from '@/components/JobRunner'
import SeedWizard from '@/pages/SeedWizard'
import QuickTenantSetup from '@/components/QuickTenantSetup'
import WizardArt from '@/components/WizardArt'
import FitHeading from '@/components/FitHeading'
import type { ArtKind } from '@/components/WizardArt'
import { looksLikeDomain, domainOf, placeMigration } from './Wizard.utils'

/**
 * One doorway for both "I need a real migration set up" and "I need a test
 * tenant seeded first" -- these used to be two separate pages/nav entries
 * (Setup Wizard, Seed Wizard). Merged so the choice is the first thing you
 * see here, instead of the two purposes living behind unrelated nav items.
 * wizard.py's build_steps() still reports 9 steps (its step 7, "Source
 * seeded (test tenants only)", is how RUN_MODES tracks seed_only /
 * seed_and_migrate skip logic on the backend); the Migrate path below still
 * filters that one out of its own progress bar, since SeedWizard (rendered
 * for the Seed path) already owns that step's real UI.
 *
 * The Seed choice is gated on account.seed_enabled (opt-in per account, see
 * accounts_auth.set_seed_enabled) -- writing fabricated data into a tenant
 * is a rehearsal tool most real production accounts have no reason to want.
 *
 * Every action button in the Migrate path is the same whitelisted ACTIONS
 * entry the operator dashboard's toolbar fires; this page only arranges
 * them behind a state machine that says which one makes sense next.
 */

// wizard.py's step 7. Filtered out of the Migrate path's own progress bar
// -- SeedWizard.tsx owns that step's real UI.
const SEED_STEP_TITLE_MARKER = 'seeded'

type Purpose = 'seed' | 'migrate'
type Step = 'domain' | 'purpose' | 'counterpart' | 'run'

// A reload put an operator watching two setups back on "Let's get started". The
// migrate run step's place is kept for this tab -- addresses only, never a password.
const SAVED = 'bitport.wizard'
type Saved = { domain: string; adminEmail: string; otherDomain: string
               targetEmail: string; role: 'source' | 'target' }
const savedRun = (): Saved | null => {
  try { return JSON.parse(sessionStorage.getItem(SAVED) || 'null') } catch { return null }
}

// Two purposes, because there are two. A third option ("set it up for
// both") used to sit here and be the DEFAULT, which meant the page opened
// having already answered its own question with the one answer that is not
// a purpose -- and it granted the union of both scope sets to avoid a
// narrowing pass that might fail. That traded the source's read-only
// guarantee for a saved retry: a tenant set up "for both" holds Drive WRITE
// on the side the tool promises never to write to.

/**
 * The shell every setup step sits in.
 *
 * Modelled on Google Workspace's own signup ("Let's get started"), which is
 * the flow this one stands next to in the operator's head: one large light
 * heading, one question, a wide field, a pill button -- and a panel on the
 * right. Google fills that panel with marketing. A decorative illustration
 * here would be exactly the filler the rest of this app avoids, so it
 * carries what the wizard is about to do to the tenant, and changes as the
 * answers come in.
 *
 * Every token is the theme's own: Google Sans Flex, #1a73e8, the 999-radius
 * button, the #dadce0 divider. What changes is scale and rhythm -- the page
 * used an h4 at 1.5rem, which reads as a settings pane rather than the
 * front door of a setup.
 */
const WizardShell: React.FC<{
  heading: string
  sub: string
  onBack?: () => void
  aside: React.ReactNode
  children: React.ReactNode
}> = ({ heading, sub, onBack, aside, children }) => (
  <Box sx={{ maxWidth: 1320, mx: 'auto', pt: { xs: 2, md: 5 }, pb: 8, px: { xs: 0, md: 2 } }}>
    {onBack && (
      <Button size="small" startIcon={<BackIcon />} onClick={onBack}
              data-testid="wizard-back" sx={{ mb: 2, ml: -1 }}>
        Back
      </Button>
    )}
    <Grid container spacing={{ xs: 4, md: 8 }} alignItems="flex-start">
      <Grid item xs={12} md={5}>
        {/* Shrinks to fit rather than wrapping. The heading is often the
            tenant's own domain, and a domain is a single token -- there is
            no correct place to break one. */}
        <Box sx={{ mb: 1.5 }}>
          <FitHeading text={heading} />
        </Box>
        <Typography variant="body1" color="text.secondary"
                    sx={{ mb: 4, fontSize: '1.0625rem', lineHeight: 1.6 }}>
          {sub}
        </Typography>
        {children}
      </Grid>
      <Grid item xs={12} md={7}>
        {/* One step off the page, in whichever direction that is.
            `background.default` is the tint that lifts this off white in
            light mode -- and in dark mode it IS the page colour, so the
            panel vanished into it and only its border remained. The two
            tokens swap roles between the modes; the surface has to swap
            with them. */}
        <Box sx={{
          bgcolor: (th) => th.palette.mode === 'dark'
            ? th.palette.background.paper
            : th.palette.background.default,
          border: '1px solid', borderColor: 'divider',
          borderRadius: 6, p: { xs: 3, md: 5 },
        }}>
          {aside}
        </Box>
      </Grid>
    </Grid>
  </Box>
)

/** The panel beside the form: artwork, a headline, a couple of lines.
 *
 *  The same three beats as the page this is modelled on, and in the same
 *  order. It was a numbered list of everything the wizard would do -- true,
 *  and far more than anyone needs before they have typed a domain. The
 *  detail belongs on the step that acts, not the step that asks. */
const Aside: React.FC<{
  art: ArtKind; title: string; body: string; note?: string
}> = ({ art, title, body, note }) => (
  <>
    <WizardArt kind={art} />
    <Typography
      sx={{
        fontSize: { xs: '1.5rem', md: '1.875rem' }, fontWeight: 400,
        lineHeight: 1.22, letterSpacing: '-0.3px', mb: 1.75,
      }}>
      {title}
    </Typography>
    <Typography color="text.secondary"
                sx={{ fontSize: '1rem', lineHeight: 1.7 }}>
      {body}
    </Typography>
    {note && (
      <Typography variant="body2" color="text.secondary"
                  sx={{ display: 'block', mt: 3, pt: 2.5, opacity: 0.85,
                        borderTop: '1px solid', borderColor: 'divider' }}>
        {note}
      </Typography>
    )}
  </>
)

const AdminSignInStep: React.FC<{
  heading: string
  sub: string
  aside: React.ReactNode
  initialEmail?: string
  /** Rejected as the answer, because it is the other side of the pair. */
  taken?: string
  /** Offer the tenants already set up on this box. One of those has its key on
   *  file, so it needs no password -- the password exists to make that key. */
  offerExisting?: boolean
  onBack?: () => void
  /** Skip this sign-in; the run step leaves that side's card to fill in. */
  later?: { label: string; onClick: () => void }
  onNext: (email: string, password: string, domain: string) => void
}> = ({ heading, sub, aside, initialEmail = '', taken, offerExisting, onBack, later, onNext }) => {
  const [email, setEmail] = useState(initialEmail)
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [existing, setExisting] = useState<{ domain: string; adminEmail: string; sides: string[] }[]>([])
  useEffect(() => {
    if (!offerExisting) return
    fetchAllDomains().then((r) => {
      const other = (taken || '').trim().toLowerCase()
      const byDomain = new Map<string, { domain: string; adminEmail: string; sides: string[] }>()
      for (const d of r.domains) {
        const key = d.domain.toLowerCase()
        if (!d.hasKey || d.superseded || !d.adminEmail || key === other) continue
        const row = byDomain.get(key) ?? { domain: key, adminEmail: d.adminEmail, sides: [] }
        if (!row.sides.includes(d.side)) row.sides.push(d.side)
        byDomain.set(key, row)
      }
      setExisting([...byDomain.values()])
    }).catch(() => setExisting([]))
  }, [offerExisting, taken])
  const domain = domainOf(email)
  const known = existing.some((d) => d.domain === domain)
  const shaped = /^[^@\s]+@[^@\s]+$/.test(email.trim()) && looksLikeDomain(domain)
  const same = !!taken && domain === taken.trim().toLowerCase()
  const error = email.trim() === '' ? ''
    : !shaped ? 'Use the full admin address, like admin@acme.com.'
    : same ? 'That is the same tenant. A migration needs two different domains.'
    : ''
  const ready = shaped && !same && (password.length > 0 || known)

  return (
    <WizardShell heading={heading} sub={sub} onBack={onBack} aside={aside}>
      <TextField
        fullWidth autoFocus label="Super admin email" value={email}
        onChange={(e) => setEmail(e.target.value)}
        error={!!error} helperText={error || ' '}
        inputProps={{ 'data-testid': 'admin-email', spellCheck: false,
                      autoCapitalize: 'none', autoCorrect: 'off',
                      autoComplete: 'username' }}
        sx={{ '& .MuiOutlinedInput-root': { height: 60 } }}
      />
      {existing.length > 0 && (
        <Box sx={{ mb: 2.5 }} data-testid="existing-tenants">
          <Typography variant="overline" color="text.secondary"
                      sx={{ display: 'block', letterSpacing: '0.08em', mb: 1 }}>
            Or pick a tenant already set up
          </Typography>
          <Box sx={{ display: 'grid', gap: 1.25,
                     gridTemplateColumns: { xs: '1fr', sm: 'repeat(2, minmax(0, 1fr))' } }}>
            {existing.map((d) => {
              const on = domain === d.domain
              return (
                <Card key={d.domain} variant="outlined"
                      sx={{ borderColor: on ? 'primary.main' : 'divider',
                            borderWidth: on ? 2 : 1,
                            bgcolor: on ? 'action.selected' : 'background.paper',
                            transition: 'border-color 120ms, background-color 120ms' }}>
                  <CardActionArea data-testid={`existing-${d.domain}`}
                                  aria-pressed={on}
                                  onClick={() => { setEmail(d.adminEmail); setPassword('') }}
                                  sx={{ p: 1.5 }}>
                    <Stack direction="row" spacing={1.25} alignItems="flex-start">
                      {on
                        ? <PickedIcon color="primary" fontSize="small" sx={{ mt: 0.25 }} />
                        : <TenantIcon color="action" fontSize="small" sx={{ mt: 0.25 }} />}
                      <Box sx={{ minWidth: 0 }}>
                        <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: 'anywhere' }}>
                          {d.domain}
                        </Typography>
                        <Typography variant="caption" color="text.secondary"
                                    sx={{ display: 'block', overflowWrap: 'anywhere' }}>
                          {d.adminEmail}
                        </Typography>
                        <Typography variant="caption" color="success.main" sx={{ display: 'block' }}>
                          Key on file · set up as {d.sides.join(' and ')}
                        </Typography>
                      </Box>
                    </Stack>
                  </CardActionArea>
                </Card>
              )
            })}
          </Box>
        </Box>
      )}
      <TextField
        fullWidth type={showPassword ? 'text' : 'password'}
        label={known ? 'Password (not needed: its key is on file)' : 'Password'}
        value={password}
        onChange={(e) => setPassword(e.target.value)}
        onKeyDown={(e) => { if (e.key === 'Enter' && ready) onNext(email.trim(), password, domain) }}
        helperText=" "
        inputProps={{ 'data-testid': 'admin-password',
                      autoComplete: 'current-password' }}
        InputProps={{
          endAdornment: (
            <InputAdornment position="end">
              <IconButton
                aria-label={showPassword ? 'Hide password' : 'Show password'}
                data-testid="toggle-password"
                onClick={() => setShowPassword((v) => !v)}
                onMouseDown={(e) => e.preventDefault()}
                edge="end">
                {showPassword ? <HideIcon /> : <ShowIcon />}
              </IconButton>
            </InputAdornment>
          ),
        }}
        sx={{ mt: 1, '& .MuiOutlinedInput-root': { height: 60 } }}
      />
      {/* The domain is derived, and shown so it can be checked before it is
          acted on -- not asked for a second time. */}
      <Box sx={{ mt: 2.5, minHeight: 28 }}>
        {domain && shaped && (
          <Stack direction="row" spacing={1} alignItems="center">
            <Typography variant="body2" color="text.secondary">
              Setting up
            </Typography>
            <Chip size="small" label={domain} data-testid="derived-domain" />
          </Stack>
        )}
      </Box>
      <Button variant="contained" size="large" sx={{ mt: 2.5, px: 5, py: 1.25 }}
              data-testid="creds-next" disabled={!ready}
              onClick={() => onNext(email.trim(), password, domain)}>
        Continue
      </Button>
      {later && (
        <Button variant="text" sx={{ mt: 2.5, ml: 1 }} data-testid="creds-later"
                onClick={later.onClick}>
          {later.label}
        </Button>
      )}
    </WizardShell>
  )
}

const Wizard: React.FC = () => {
  const viewed = useViewedAccount()
  const [params] = useSearchParams()
  const [saved] = useState(savedRun)
  const [step, setStep] = useState<Step>(saved ? 'run' : 'domain')
  // The tenant this wizard is setting up, and -- for a migration -- the one
  // it is moving into. Held here rather than inside each sub-wizard so the
  // question is asked once, at the front, instead of once per panel.
  const [domain, setDomain] = useState(saved?.domain ?? '')
  const [adminEmail, setAdminEmail] = useState(saved?.adminEmail ?? '')
  // Held in memory for exactly as long as this wizard is open, handed to the
  // server once, and never written anywhere -- not localStorage, not the
  // audit log. See startFullSetup's own note.
  const [adminPassword, setAdminPassword] = useState('')
  const [otherDomain, setOtherDomain] = useState(saved?.otherDomain ?? '')
  // The destination's admin, asked for the same way as the source's: the domain
  // comes out of the address, and the target card signs in with it.
  const [targetEmail, setTargetEmail] = useState(saved?.targetEmail ?? '')
  const [targetPassword, setTargetPassword] = useState('')
  const [role, setRole] = useState<'source' | 'target'>(saved?.role ?? (params.get('side') === 'target' ? 'target' : 'source'))
  const [purpose, setPurpose] = useState<Purpose | null>(saved ? 'migrate' : null)
  // No saved run, but a side already holds a key: open on the tenants themselves, where
  // their Ready / Not ready verdict is, not on the sign-in form. "Change" goes back to it.
  useEffect(() => {
    if (saved) return undefined
    let live = true
    Promise.all([fetchTenantConfigStatus('source', viewed), fetchTenantConfigStatus('target', viewed)])
      .then(([src, tgt]) => {
        if (!live || !(src.hasKey || tgt.hasKey)) return
        const asTarget = !src.hasKey
        const [mine, other] = asTarget ? [tgt, src] : [src, tgt]
        setRole(asTarget ? 'target' : 'source')
        setDomain(mine.domain); setAdminEmail(mine.adminEmail)
        setOtherDomain(other.domain); setTargetEmail(other.adminEmail)
        setPurpose('migrate')
        setStep((cur) => (cur === 'domain' ? 'run' : cur))
      })
      .catch(() => {})
    return () => { live = false }
  }, [saved, viewed])
  // Nothing preselected: the operator says what the domain is for.
  const [picked, setPicked] = useState<Purpose | ''>('')
  const [autoBusy, setAutoBusy] = useState(false)
  const [autoErr, setAutoErr] = useState('')
  // Live setup progress. full_setup writes a checkpoint the API already
  // serves; the wizard used to fire and forget, so "Set everything up for
  // me" looked identical to a button that had done nothing for a minute.
  const [setup, setSetup] = useState<FullSetupStatus | null>(null)

  useEffect(() => {
    if (!autoBusy && !setup?.running) return undefined
    const tick = () => fetchFullSetupStatus(role)
      .then(setSetup).catch(() => {})
    tick()
    const id = setInterval(tick, 3000)
    return () => clearInterval(id)
  }, [autoBusy, setup?.running, role])
  const [seedEnabled, setSeedEnabled] = useState(false)
  // Set when the seeder's domain picker is bypassed for a brand-new tenant,
  // which is the one seed path that really does need the Google sign-in.
  const [seedNewDomain, setSeedNewDomain] = useState(false)
  // Arrived via the Seed Wizard entry (?mode=seed), rather than by signing
  // in and then picking "seed" as a purpose. Only the first opens on the
  // domain cards -- the second already has a signed-in tenant, and going
  // Back from it must return to the form it came from, not to a picker it
  // never saw.
  const [seedDirect, setSeedDirect] = useState(false)
  // A tenant chosen from the cards is already set up, so the seed page
  // shows the seed controls rather than an offer to set it up again.
  const [seedFromPicker, setSeedFromPicker] = useState(false)
  // Set only when the domain came from the cross-account picker below --
  // undefined means "seed as whoever is signed in", which is right for
  // every OTHER path onto this page (a tenant seeding its own domain).
  const [seedAccountId, setSeedAccountId] = useState<number | undefined>(undefined)

  useEffect(() => {
    fetchMe().then((a) => setSeedEnabled(a.seed_enabled)).catch(() => {})
  }, [])

  const srcDomain = role === 'target' ? otherDomain : domain
  const tgtDomain = role === 'target' ? domain : otherDomain
  // 'ready', 'checking', or why a new migration could not be opened (its limit).
  const [slot, setSlot] = useState('ready')
  useEffect(() => {
    if (step !== 'run' || purpose !== 'migrate') return undefined
    let live = true
    setSlot('checking')
    placeMigration(srcDomain, tgtDomain)
      .then(() => { if (live) setSlot('ready') })
      .catch((e) => { if (live) setSlot(e instanceof Error ? e.message : String(e)) })
    return () => { live = false }
  }, [step, purpose, srcDomain, tgtDomain])

  useEffect(() => {
    try {
      if (step === 'run' && purpose === 'migrate') {
        sessionStorage.setItem(SAVED, JSON.stringify(
          { domain, adminEmail, otherDomain, targetEmail, role } satisfies Saved))
      } else {
        sessionStorage.removeItem(SAVED)
      }
    } catch { /* storage blocked: a reload starts over, as it always did */ }
  }, [step, purpose, domain, adminEmail, otherDomain, targetEmail, role])

  // A ?mode=seed deep link still has to answer "which domain" first, and
  // still only takes effect once seed_enabled is confirmed -- the URL is
  // client-controlled and the entitlement is not known on first render.
  useEffect(() => {
    if (seedEnabled && params.get('mode') === 'seed') {
      setPurpose('seed')
      setSeedDirect(true)
    }
  }, [seedEnabled, params])

  // Seeding opens on the tenants already set up, not on a sign-in form.
  // The seed runs on the service-account key on file; the admin password
  // exists to CREATE that key, so asking for it again to seed a tenant set
  // up weeks ago is a credential prompt with nothing behind it.
  if (step === 'domain' && purpose === 'seed' && seedEnabled && seedDirect
      && !seedNewDomain) {
    return (
      <SeedDomainPicker
        onPick={(d, email, accountId, side) => {
          setDomain(d); setAdminEmail(email); setSeedAccountId(accountId)
          // Top up needs a SOURCE key; a target-only pick opens on setup.
          setSeedFromPicker(side === 'source'); setStep('run')
        }}
        onNew={() => setSeedNewDomain(true)} />
    )
  }

  if (step === 'domain') {
    return (
      <AdminSignInStep
        heading="Let's get started"
        sub="Sign in as a super admin of the tenant you're setting up. We take
             it from there — project, credentials, delegation, the lot."
        initialEmail={adminEmail}
        aside={<Aside
          art="setup"
          title="One tenant at a time"
          body="Bitport gives this domain its own throwaway Cloud project and
                a service account that can act for its users. Nothing is
                shared with any other tenant you set up."
          note="Your password is used once to sign in to Google's consoles and is never stored." />}
        onNext={(email, password, d) => {
          setAdminEmail(email)
          setAdminPassword(password)
          setDomain(d)
          if (purpose === 'seed' && seedEnabled) { setStep('run'); return }
          setStep('purpose')
        }} />
    )
  }

  if (step === 'purpose') {
    const go = () => {
      if (!picked) return
      setPurpose(picked)
      // Narrow the delegation to what was just chosen.
      //
      // Setup grants the union so the tenant works either way immediately.
      // Choosing migrate has to REMOVE the source's write scopes: the
      // read-only source is the guarantee this tool rests on, and a grant
      // left wide makes it untrue with nothing on screen to say so.
      //
      // Fire-and-forget on purpose. It drives a browser and takes minutes,
      // the operator has work to get on with, and it reports itself on the
      // Jobs page like any other job. A failure there leaves the grant
      // WIDER than intended, never narrower, so nothing downstream breaks
      // for want of a scope.
      //
      // It must narrow the side being SET UP, not always the source. This
      // passed a literal 'source' regardless of the slot just chosen, so
      // setting a domain up as the TARGET re-granted the delegation on a
      // different tenant -- the source -- and left the target's own grant
      // untouched. The scopes it wrote were the right ones for the wrong
      // domain, which is why nothing failed loudly.
      if (adminPassword) {
        repairConsoleSetup(picked === 'seed' ? 'source' : role, adminPassword,
                           { purpose: picked, chat: false, domain })
          .catch(() => {})
      }
      setStep(picked === 'migrate' ? 'counterpart' : 'run')
    }

    // One click, no panels. full_setup already does the whole sequence --
    // project, APIs, service account, key, delegation, verify -- and the
    // only reason it was reached through a page of controls is that the
    // page was written before the wizard knew the domain and the
    // credentials. It knows both by now.
    const setUpEverything = async () => {
      if (!picked) return
      setAutoErr('')
      setAutoBusy(true)
      try {
        const r = await startFullSetup(
          'set up from the wizard', role, domain, adminEmail,
          adminPassword, { dryRun: false })
        if (!r.ok) throw new Error(r.detail || 'could not start')
        setPurpose(picked)
        // Stay here while it runs. Jumping straight on meant the progress,
        // and any 2-Step prompt waiting on somebody's phone, appeared on a
        // panel the operator had not arrived at yet.
      } catch (e) {
        setAutoErr(e instanceof Error ? e.message : String(e))
      } finally {
        setAutoBusy(false)
      }
    }
    return (
      <WizardShell
        heading={domain}
        sub="What is this domain for?"
        onBack={() => setStep('domain')}
        aside={picked === 'migrate' ? (
          <Aside art="migrate"
            title={role === 'source' ? 'It only ever reads the source'
                                     : 'The target is the written side'}
            body={role === 'source'
              ? `${domain} is opened with a read-only credential — the tool
                 physically cannot write to it. Everything lands in the
                 destination tenant you name next.`
              : `${domain} is opened with a credential that can read AND
                 write, because a migration has to create files, insert mail
                 and add events here. The source it reads stays read-only.`} />
        ) : picked === 'seed' ? (
          <Aside art="seed"
            title="A tenant full of convincing fiction"
            body={`Fabricated users, files, mail and events are written into
                   ${domain} so a migration can be rehearsed end to end. Next
                   you choose how much data, which edge cases to include, and
                   whether to keep creating accounts until the tenant is
                   full.`}
            note="Seeding writes data, so it is only offered on accounts opted in to it." />
        ) : (
          <Aside art="setup"
            title="Rehearse it, or run it"
            body="Seeding fills a sandbox tenant with fabricated data so the
                  whole migration can be practised. Migrating moves a real
                  tenant into another one." />
        )}>
        <RadioGroup value={picked} onChange={(e) => setPicked(e.target.value as Purpose)}>
          {seedEnabled && (
            <FormControlLabel value="seed" sx={{ mb: 1, alignItems: 'flex-start' }}
              control={<Radio inputProps={{ 'data-testid': 'purpose-seed' } as never}
                              sx={{ pt: 0.5 }} />}
              label={
                <Box sx={{ py: 0.5 }}>
                  <Typography variant="body1" sx={{ fontWeight: 500 }}>
                    Seed it with test data
                  </Typography>
                  <Typography variant="body2" color="text.secondary">
                    A rehearsal corpus. None of this touches real data.
                  </Typography>
                </Box>
              } />
          )}
          <FormControlLabel value="migrate" sx={{ alignItems: 'flex-start' }}
            control={<Radio inputProps={{ 'data-testid': 'purpose-migrate' } as never}
                            sx={{ pt: 0.5 }} />}
            label={
              <Box sx={{ py: 0.5 }}>
                <Typography variant="body1" sx={{ fontWeight: 500 }}>
                  Migrate it into another tenant
                </Typography>
                <Typography variant="body2" color="text.secondary">
                  gcloud, projects, credentials, delegation, and the real copy.
                </Typography>
              </Box>
            } />
        </RadioGroup>
        {/* Only a migration fills a slot. Seeding writes fabricated data
            INTO this tenant and has no counterpart, so asking which side it
            sits on is a question with no answer -- it was asked of every
            purpose, above the choice that decides whether it means
            anything, which is the wrong way round. */}
        {picked === 'migrate' && (
          <Box sx={{ mt: 2.5 }} data-testid="role-toggle">
            <Typography variant="body2" sx={{ fontWeight: 600, mb: 0.5 }}>
              Set {domain} up as your:
            </Typography>
            <RadioGroup row value={role}
                        onChange={(e) => setRole(e.target.value as 'source' | 'target')}>
              <FormControlLabel value="source"
                control={<Radio size="small" inputProps={{ 'data-testid': 'role-source' } as never} />}
                label="Source (read from)" />
              <FormControlLabel value="target"
                control={<Radio size="small" inputProps={{ 'data-testid': 'role-target' } as never} />}
                label="Target (written to)" />
            </RadioGroup>
            {/* What the slot COSTS, named on the step that picks it. The
                delegation this grants is the whole security story and it
                was described only as "read-only" / "written to" -- true,
                but it never said a grant was being written at all. */}
            <Alert severity="info" icon={false} sx={{ mt: 1, py: 0.5 }}
                   data-testid="role-scopes">
              <Typography variant="caption" sx={{ display: 'block' }}>
                {role === 'source' ? (
                  <>Delegation granted on {domain || 'this domain'}:{' '}
                  <strong>read-only</strong> by default — Drive, Gmail,
                  Calendar and the directory at their <code>.readonly</code>{' '}
                  scope, and so are Gmail settings, Chat and calendar sharing.
                  Two things widen it, because Google publishes no read-only
                  scope for them: a <strong>server-side</strong> or{' '}
                  <strong>link-flip</strong> transfer (Drive write) and{' '}
                  <strong>SSO</strong> profiles. Every run's log says which it
                  had, on its <code>SOURCE ACCESS</code> line.</>
                ) : (
                  <>Delegation granted on {domain || 'this domain'}:{' '}
                  <strong>read and write</strong>. Drive, Gmail insert/labels
                  /modify and Calendar are writable, because a migration
                  creates the copy here; the directory stays read-only.</>
                )}
              </Typography>
            </Alert>
            <Typography variant="caption" color="text.secondary">
              This is which slot it fills — not the domain name.
            </Typography>
          </Box>
        )}
        <Stack direction="row" spacing={1.5} sx={{ mt: 3, flexWrap: 'wrap' }}>
          <Button variant="contained" size="large" sx={{ px: 4 }}
                  data-testid="purpose-next" disabled={!picked || autoBusy}
                  onClick={go}>
            Continue
          </Button>
          {/* The whole sequence, unattended. Offered beside Continue rather
              than instead of it: the step-by-step route is what you want
              when a tenant is unusual or a phase has already failed once. */}
          <Button variant="outlined" size="large" sx={{ px: 4 }}
                  data-testid="purpose-auto"
                  disabled={!picked || autoBusy} onClick={setUpEverything}>
            {autoBusy ? 'Starting…' : 'Set everything up for me'}
          </Button>
        </Stack>
        <Typography variant="caption" color="text.secondary"
                    sx={{ display: 'block', mt: 1.5 }}>
          Creates the Cloud project, service account and delegation grant for
          {' '}{domain} without further prompts. Watch out for a 2-Step
          prompt on your phone — the sign-in cannot answer it.
        </Typography>
        {autoErr && (
          <Alert severity="error" sx={{ mt: 2 }} data-testid="purpose-auto-error">
            {autoErr}
          </Alert>
        )}

        {/* A 2-Step prompt is answered on a phone, so it has to be visible
            wherever the setup is being watched. */}
        <MfaBanner challenge={setup?.challenge} />
        {/* And the code itself, right underneath it. The banner could only
            ever say "go and find your phone", which is exactly what stopped
            an unattended setup from being unattended. */}
        {setup?.challenge ? (
          <Box sx={{ mt: 2 }}>
            <AuthenticatorCode email={adminEmail} />
          </Box>
        ) : null}

        {/* No narration -- see QuickTenantSetup.tsx's own comment on
            this: the bar and percentage already say a real job is
            running, and full_setup.py's step-by-step sentences added
            noise no decision depends on. */}
        {(autoBusy || setup?.running) && (
          <Box sx={{ mt: 3 }} data-testid="setup-progress">
            {typeof setup?.progressPct === 'number' ? (
              <LinearProgress variant="determinate" value={setup.progressPct} />
            ) : (
              <LinearProgress />
            )}
            <Stack direction="row" justifyContent="flex-end" sx={{ mt: 0.75 }}>
              {typeof setup?.progressPct === 'number' && (
                <Typography variant="body2" color="text.secondary"
                            sx={{ fontVariantNumeric: 'tabular-nums' }}>
                  {setup.progressPct}%
                </Typography>
              )}
            </Stack>
          </Box>
        )}

        {setup && !setup.running && setup.result && (() => {
          // How much of it worked, and which step stopped.
          //
          // This said "Setup finished with something unresolved -- the
          // detail is on the next step", which tells the reader nothing and
          // sends them somewhere else to find out. The result has carried
          // per-phase status and detail all along; it was simply thrown
          // away. Someone who has just watched a browser drive two consoles
          // for several minutes deserves to know whether it got as far as
          // the delegation grant.
          const phases = setup.result.phases || []
          const done = phases.filter((p) => /ok|done|success/i.test(p.status))
          const failed = phases.filter((p) => !/ok|done|success|skip/i.test(p.status))
          const ok = setup.result.ok
          return (
            <Alert severity={ok ? 'success' : 'warning'}
                   sx={{ mt: 3 }} data-testid="setup-done"
                   action={
                     <Button size="small" onClick={() => {
                       setPurpose(picked || null)
                       setStep(picked === 'migrate' ? 'counterpart' : 'run')
                     }}>
                       Continue
                     </Button>
                   }>
              <Typography variant="body2" sx={{ fontWeight: 600 }}>
                {ok ? `${domain} is set up.`
                    : `${domain}: ${done.length} of ${phases.length} steps finished.`}
              </Typography>
              {ok && picked === 'migrate' && (
                <Typography variant="body2" sx={{ mt: 0.5 }}
                            data-testid="setup-scopes-ready">
                  The project, service account and delegation are in place,
                  granted <strong>{role === 'source'
                    ? 'read-only' : 'read and write'}</strong> on {domain}.
                </Typography>
              )}
              {!ok && failed.length > 0 && (
                <Typography variant="body2" sx={{ mt: 0.5 }}
                            data-testid="setup-failure-detail">
                  Stopped at <strong>{failed[0].name}</strong>
                  {failed[0].detail ? ` — ${failed[0].detail}` : ''}
                </Typography>
              )}
              {phases.length > 0 && (
                <Box component="ul" data-testid="setup-phases"
                     sx={{ m: 0, mt: 1, pl: 2.5, fontSize: 13 }}>
                  {phases.map((p) => (
                    <li key={p.name}>
                      {/ok|done|success/i.test(p.status) ? '✓' :
                        /skip|wait|pending/i.test(p.status) ? '–' : '✗'}{' '}
                      {p.name}
                      {p.detail && !/ok|done|success/i.test(p.status)
                        ? ` — ${p.detail}` : ''}
                    </li>
                  ))}
                </Box>
              )}
              {setup.result.missingScopes?.length ? (
                <Typography variant="body2" sx={{ mt: 1 }}
                            data-testid="setup-missing-scopes">
                  {setup.result.missingScopes.length} scope(s) had not gone
                  live when setup finished. The grant is in — Google can take
                  up to an hour to propagate it, and Identities re-checks it.
                  Nothing needs re-running.
                </Typography>
              ) : null}
            </Alert>
          )
        })()}
      </WizardShell>
    )
  }

  if (step === 'counterpart') {
    return (
      <AdminSignInStep
        heading={role === 'target' ? 'Where is it coming from?' : 'Where is it going?'}
        sub={role === 'target'
          ? `${domain} is the destination — it is written to. Sign in as a super admin of the tenant its data comes from; that one is only read.`
          : `${domain} is the source — it is read, never written. Sign in as a super admin of the tenant its data should land in.`}
        initialEmail={targetEmail} taken={domain} offerExisting
        aside={<Aside art="migrate"
          title="Two tenants, one direction"
          body="Both sides get their own Cloud project and delegation grant.
                Users are matched and reviewed before anything copies, and the
                copy itself is resumable — it can be stopped and picked up."
          note="The source credential is read-only, so a migration cannot alter the tenant it reads." />}
        onBack={() => setStep('purpose')}
        later={{
          label: role === 'target' ? 'Choose the source later' : 'Choose the destination later',
          onClick: () => { setTargetEmail(''); setTargetPassword(''); setOtherDomain(''); setStep('run') },
        }}
        onNext={(email, password, d) => {
          setTargetEmail(email)
          setTargetPassword(password)
          setOtherDomain(d)
          setStep('run')
        }} />
    )
  }

  return (
    <Box>
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 1 }}>
        <Button size="small" startIcon={<BackIcon />}
                data-testid="wizard-change"
                onClick={() => setStep('domain')}>
          Change
        </Button>
        <Chip size="small" variant="outlined"
              label={purpose === 'migrate' && otherDomain && role === 'target' ? otherDomain : domain} />
        {purpose === 'migrate' && otherDomain && (
          <>
            <Typography variant="caption" color="text.secondary">into</Typography>
            <Chip size="small" variant="outlined" label={role === 'target' ? domain : otherDomain} />
          </>
        )}
      </Stack>
      {purpose === 'seed'
        ? <SeedWizard sourceDomain={domain} adminEmail={adminEmail}
                      adminPassword={adminPassword}
                      configured={seedFromPicker}
                      accountId={seedAccountId} />
        : slot === 'checking'
          ? <LinearProgress data-testid="placing-migration" />
          : slot !== 'ready'
            ? <Alert severity="warning" data-testid="migration-limit">
                {slot}. Nothing was set up, so the migration already here is untouched.
              </Alert>
        : role === 'target'
          ? <MigrateWizard sourceDomain={otherDomain} targetDomain={domain}
                           adminEmail={targetEmail} adminPassword={targetPassword}
                           targetEmail={adminEmail} targetPassword={adminPassword} />
          : <MigrateWizard sourceDomain={domain} targetDomain={otherDomain}
                           adminEmail={adminEmail} adminPassword={adminPassword}
                           targetEmail={targetEmail} targetPassword={targetPassword} />}
    </Box>
  )
}

/** Automated (Sign in with Google, drives full_setup.py end to end) vs.
 * Manual (the step-by-step flow below) -- same choice SeedWizard.tsx
 * already offers, brought here since a real migration needs the same
 * gcloud + Cloud project + domain-wide delegation work SeedWizard's
 * QuickTenantSetup already automates, just for BOTH tenants instead of
 * only the source. Manual stays the fallback for when the automated
 * sign-in stalls on 2FA/captcha, same reasoning as SeedWizard's own. */
const MigrateWizard: React.FC<{
  sourceDomain?: string
  targetDomain?: string
  adminEmail?: string
  adminPassword?: string
  targetEmail?: string
  targetPassword?: string
}> = ({ sourceDomain, targetDomain, adminEmail, adminPassword, targetEmail, targetPassword }) => {
  const viewed = useViewedAccount()
  const [route, setRoute] = useState<'automated' | 'manual'>('automated')
  const navigate = useNavigate()

  return (
    <Box>
      <Stack direction="row" alignItems="center" spacing={2} sx={{ mb: 0.5 }}>
        <Typography variant="h4" sx={{ fontWeight: 700 }}>
          {sourceDomain && targetDomain
            ? `${sourceDomain} → ${targetDomain}`
            : 'Set up for a real migration'}
        </Typography>
        <Box sx={{ flex: 1 }} />
        {/* Goes to Migrations rather than resetting this form. Wiping the
            fields would look like starting something while actually
            destroying the setup already on screen; the list is where an
            existing pair is picked or a genuinely new one begins. */}
        <Button variant="contained" startIcon={<NewMigrationIcon />}
                data-testid="start-new-migration"
                onClick={() => navigate('/migrations')}>
          Start a new migration
        </Button>
      </Stack>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 3 }}>
        Automated signs in and handles the Cloud project and delegation for
        both tenants; Manual walks through each part by hand -- use it if
        the automated sign-in stalls on 2FA or a captcha.
      </Typography>

      <Tabs value={route} onChange={(_, v) => setRoute(v)} sx={{ mb: 3, borderBottom: '1px solid', borderColor: 'divider' }}>
        <Tab value="automated" label="Automated" />
        <Tab value="manual" label="Manual" />
      </Tabs>

      {route === 'automated' && (
        <Grid container spacing={2}>
          <Grid item xs={12} md={6}>
            <QuickTenantSetup side="source" view="automated" viewedAccount={viewed}
                             initialDomain={sourceDomain}
                             initialEmail={adminEmail}
                             initialPassword={adminPassword}
                             onRequestManual={() => setRoute('manual')} />
          </Grid>
          <Grid item xs={12} md={6}>
            <QuickTenantSetup side="target" view="automated" showProvisionUsers viewedAccount={viewed}
                             initialDomain={targetDomain}
                             initialEmail={targetEmail}
                             initialPassword={targetPassword}
                             onRequestManual={() => setRoute('manual')} />
          </Grid>
        </Grid>
      )}

      {route === 'manual' && <ManualMigrateSteps />}
    </Box>
  )
}

const ManualMigrateSteps: React.FC = () => {
  const [status, setStatus] = useState<StatusPayload | null>(null)
  const [active, setActive] = useState(1)
  const [actions, setActions] = useState<Record<string, ActionSpec>>({})
  const [checking, setChecking] = useState(false)
  const [checkResult, setCheckResult] = useState<string | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)

  const refresh = useCallback(async () => {
    try {
      const [s, a] = await Promise.all([fetchStatus(), fetchActions()])
      if (s.error) {
        setLoadError(s.error)
      } else {
        setStatus(s)
        setLoadError(null)
      }
      setActions(a)
    } catch (e) {
      setLoadError(e instanceof Error ? e.message : String(e))
    }
  }, [])

  useEffect(() => {
    refresh()
    // Slower than the dashboard polls: this page is driven by explicit
    // clicks (Check this step / run an action), not by a live migration's
    // second-to-second progress.
    const id = setInterval(refresh, 8000)
    return () => clearInterval(id)
  }, [refresh])

  const handleCheck = async (n: number) => {
    setChecking(true)
    setCheckResult(null)
    try {
      const r = await checkStep(n)
      setCheckResult(r.msg || r.error || 'checked')
      await refresh()
    } finally {
      setChecking(false)
    }
  }

  if (loadError) {
    return (
      <Alert severity="warning">
        {loadError}. Nothing here is broken -- this page reads live state from
        the migration engine, and it has nothing to read yet.
      </Alert>
    )
  }

  if (!status) return <LinearProgress sx={{ mt: 4 }} />

  // Real migration setup only -- see the module docstring above for why
  // step 7 (sandbox seeding) is excluded here and lives in the Seed path
  // instead.
  const setupSteps = status.steps.filter(
    (s) => !s.title.toLowerCase().includes(SEED_STEP_TITLE_MARKER))
  const stepIdx = Math.max(0, setupSteps.findIndex((s) => s.n === active))
  const step = setupSteps[stepIdx] ?? setupSteps[0]
  const done = setupSteps.filter((s) => s.state === 'done').length
  const total = setupSteps.filter((s) => s.state !== 'skip').length
  const pct = total > 0 ? Math.round((done / total) * 100) : 0

  return (
    <Box>
      <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'flex-end', mb: 1 }}>
        <Typography variant="body2" color="text.secondary" sx={{ flexGrow: 1 }}>
          {done} of {total} steps satisfied
          {status.users_total > 0 && ` · ${status.users_done} of ${status.users_total} users done`}
        </Typography>
        <Tooltip title="Refresh">
          <IconButton size="small" onClick={refresh}><RefreshIcon fontSize="small" /></IconButton>
        </Tooltip>
      </Box>

      <Card elevation={0} sx={{ borderRadius: 2, border: '1px solid', borderColor: 'divider', mb: 2 }}>
        <CardContent sx={{ p: 2 }}>
          <LinearProgress variant="determinate" value={pct} sx={{ height: 8, borderRadius: 4 }} />
          <Stack direction="row" justifyContent="space-between" sx={{ mt: 0.75 }}>
            <Typography variant="body2" sx={{ fontWeight: 600 }}>
              Step {step.n} of {total}: {step.title}
              {step.skipped && (
                <Typography component="span" variant="caption" color="text.secondary" sx={{ ml: 1 }}>
                  skipped
                </Typography>
              )}
            </Typography>
            <Typography variant="body2" color="text.secondary" sx={{ fontVariantNumeric: 'tabular-nums' }}>
              {pct}%
            </Typography>
          </Stack>
        </CardContent>
      </Card>

      <Card elevation={0} sx={{ borderRadius: 2, border: '1px solid', borderColor: 'divider' }}>
        <CardContent sx={{ p: 3 }}>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mb: 0.5 }}>
            <Typography variant="h6" sx={{ fontWeight: 600 }}>
              Step {step.n} · {step.title}
            </Typography>
            <Chip
              size="small"
              label={step.state}
              color={step.state === 'done' ? 'success' : step.state === 'manual' ? 'warning' : 'default'}
            />
          </Box>
          {step.note && (
            <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
              {step.note}
            </Typography>
          )}
          {step.help.length > 0 && (
            <Box
              component="pre"
              sx={{
                whiteSpace: 'pre-wrap', fontFamily: 'inherit', fontSize: 13,
                color: 'text.secondary', bgcolor: 'background.default',
                border: '1px solid', borderColor: 'divider', borderRadius: 1,
                p: 1.5, mb: 2,
              }}
            >
              {step.help.join('\n')}
            </Box>
          )}
          {step.auto && (
            <Box
              component="pre"
              sx={{
                fontSize: 12, fontFamily: 'ui-monospace, monospace', p: 1, mb: 2,
                bgcolor: 'action.hover', borderRadius: 1, overflowX: 'auto',
              }}
            >
              {step.auto}
            </Box>
          )}

          <StepBody n={step.n} onChanged={refresh} />

          {step.actions.length > 0 && (
            <>
              <Divider sx={{ my: 2 }} />
              <Stack spacing={2}>
                {step.actions.map((key) => actions[key] && (
                  <JobRunner key={key} name={key} spec={actions[key]} onDone={refresh} />
                ))}
              </Stack>
            </>
          )}

          <Divider sx={{ my: 2 }} />
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 2 }}>
            <Button
              variant="outlined" size="small" onClick={() => handleCheck(step.n)}
              disabled={checking}
            >
              Check this step
            </Button>
            {checkResult && <Typography variant="caption">{checkResult}</Typography>}
          </Box>

          <Box sx={{ display: 'flex', justifyContent: 'space-between', mt: 3 }}>
            <Button
              disabled={stepIdx <= 0}
              onClick={() => setActive(setupSteps[stepIdx - 1].n)}
            >
              &larr; Back
            </Button>
            <Button
              variant="contained"
              disabled={stepIdx >= setupSteps.length - 1}
              onClick={() => setActive(setupSteps[stepIdx + 1].n)}
            >
              Next &rarr;
            </Button>
          </Box>
        </CardContent>
      </Card>
    </Box>
  )
}

/** Per-step interactive controls. Steps with nothing to fill in beyond
 * reading the help text render nothing extra here. Seeding/reset-target
 * used to live at n===7/8 -- moved to SeedWizard.tsx, see the module
 * docstring above. */
const StepBody: React.FC<{ n: number; onChanged: () => void }> = ({ n, onChanged }) => {
  switch (n) {
    case 2: return <ConfigStep onChanged={onChanged} />
    case 3: return <CredentialsStep onChanged={onChanged} />
    case 5: return <DelegationStep />
    default: return null
  }
}

const ConfigStep: React.FC<{ onChanged: () => void }> = ({ onChanged }) => {
  const [cfg, setCfg] = useState<ConfigPayload | null>(null)
  const [fields, setFields] = useState<ConfigFields>({
    source_domain: '', target_domain: '', source_admin: '', target_admin: '',
  })
  const [saving, setSaving] = useState(false)
  const [msg, setMsg] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)

  useEffect(() => {
    fetchConfig().then((c) => { setCfg(c); setFields(c.config) })
  }, [])

  const save = async () => {
    setSaving(true); setErr(null); setMsg(null)
    try {
      const r = await saveConfig(fields)
      if (r.ok) { setMsg(r.msg || 'saved'); onChanged() } else { setErr(r.error || 'save failed') }
    } finally {
      setSaving(false)
    }
  }

  const pickMode = async (mode: string) => {
    // setRunMode() only returns {ok, run_mode, msg} -- it never updates
    // this component's own `cfg` state, so the RadioGroup's `value` kept
    // reading the stale run_mode on every re-render and the click appeared
    // to do nothing (or silently reverted). Refetching is what actually
    // picks up the saved value, the same way `save()` above relies on
    // `onChanged()` to refresh the surrounding wizard's status.
    const r = await setRunMode(mode)
    if (r.ok) {
      const fresh = await fetchConfig()
      setCfg(fresh)
      onChanged()
    }
  }

  return (
    <Box sx={{ mb: 2 }}>
      <Grid container spacing={2} sx={{ mb: 2 }}>
        {(['source_domain', 'target_domain', 'source_admin', 'target_admin'] as const).map((f) => (
          <Grid item xs={12} sm={6} key={f}>
            <TextField
              fullWidth size="small" label={f.replace('_', ' ')}
              value={fields[f]}
              onChange={(e) => setFields({ ...fields, [f]: e.target.value })}
            />
          </Grid>
        ))}
      </Grid>
      <Button variant="contained" size="small" onClick={save} disabled={saving}>
        Save configuration
      </Button>
      {msg && <Alert severity="success" sx={{ mt: 1 }}>{msg}</Alert>}
      {err && <Alert severity="error" sx={{ mt: 1 }}>{err}</Alert>}

      {cfg && (
        <>
          <Divider sx={{ my: 2 }} />
          <Typography variant="subtitle2" sx={{ mb: 1 }}>Run mode</Typography>
          <RadioGroup value={cfg.run_mode} onChange={(e) => pickMode(e.target.value)}>
            {Object.entries(cfg.run_modes).map(([key, spec]) => (
              <FormControlLabel
                key={key} value={key} control={<Radio size="small" />}
                label={
                  <Box>
                    <Typography variant="body2">{spec.label}</Typography>
                    <Typography variant="caption" color="text.secondary">{spec.blurb}</Typography>
                  </Box>
                }
              />
            ))}
          </RadioGroup>
        </>
      )}
    </Box>
  )
}

const UPLOAD_KINDS: { kind: UploadKind; label: string }[] = [
  { kind: 'source_key', label: 'Source service-account key' },
  { kind: 'target_key', label: 'Target service-account key' },
  { kind: 'oauth_client', label: 'OAuth client (if using OAuth instead)' },
]

const CredentialsStep: React.FC<{ onChanged: () => void }> = ({ onChanged }) => {
  const [uploads, setUploads] = useState<ConfigPayload['uploads']>({})
  const [busy, setBusy] = useState<UploadKind | null>(null)
  const [msg, setMsg] = useState<Record<string, string>>({})

  const load = useCallback(() => {
    fetchConfig().then((c) => setUploads(c.uploads))
  }, [])
  useEffect(load, [load])

  const onFile = async (kind: UploadKind, file: File | undefined) => {
    if (!file) return
    setBusy(kind)
    try {
      const r = await uploadCredential(kind, file)
      setMsg({ ...msg, [kind]: r.ok ? (r.msg || 'saved') : (r.error || 'upload failed') })
      if (r.ok) { load(); onChanged() }
    } finally {
      setBusy(null)
    }
  }

  return (
    <Stack spacing={2} sx={{ mb: 2 }}>
      {UPLOAD_KINDS.map(({ kind, label }) => {
        const status = uploads[kind]
        return (
          <Box key={kind}>
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
              <Typography variant="body2" sx={{ flexGrow: 1 }}>{label}</Typography>
              {status?.valid && <Chip size="small" color="success" label="valid" />}
              {status?.present && !status.valid && <Chip size="small" color="error" label="invalid" />}
              <Button component="label" size="small" variant="outlined" disabled={busy === kind}>
                Upload JSON
                <input
                  type="file" accept="application/json" hidden
                  onChange={(e) => onFile(kind, e.target.files?.[0])}
                />
              </Button>
            </Box>
            {status?.warning && <Alert severity="warning" sx={{ mt: 0.5 }}>{status.warning}</Alert>}
            {msg[kind] && (
              <Typography variant="caption" color={status?.valid ? 'success.main' : 'error'}>
                {msg[kind]}
              </Typography>
            )}
          </Box>
        )
      })}
    </Stack>
  )
}

const DelegationStep: React.FC = () => {
  const [dwd, setDwd] = useState<DwdPayload | null>(null)
  const [checking, setChecking] = useState(false)
  const [result, setResult] = useState<string | null>(null)
  const [diagnosing, setDiagnosing] = useState<'source' | 'target' | null>(null)
  const [diagnosis, setDiagnosis] = useState<Record<string, ScopeDiagnosis>>({})
  const [showFull, setShowFull] = useState<Record<string, boolean>>({})

  useEffect(() => { fetchDwd().then(setDwd) }, [])

  const check = async () => {
    setChecking(true)
    try {
      const r = await checkDwdNow()
      const failed = r.status.steps.filter((s) => s.n === 5)[0]
      setResult(failed?.note || (r.ok ? 'checked' : 'not yet authorised'))
    } finally {
      setChecking(false)
    }
  }

  const diagnose = async (tenant: 'source' | 'target') => {
    setDiagnosing(tenant)
    try {
      const r = await diagnoseScopes(tenant)
      if (r.ok) setDiagnosis((prev) => ({ ...prev, [tenant]: r.diagnosis }))
    } finally {
      setDiagnosing(null)
    }
  }

  const copy = (text: string) => navigator.clipboard?.writeText(text)

  return (
    <Box sx={{ mb: 2 }}>
      {dwd?.tenants.map((t) => {
        const diag = diagnosis[t.side]
        return (
          <Box sx={{ mb: 2 }} key={t.side}>
            <Typography variant="caption" color="text.secondary">
              {t.side.toUpperCase()} client ID ({t.client_id}) -- paste the whole
              line into {t.domain}'s Admin Console; it replaces what is there:
            </Typography>
            <Box
              component="pre"
              sx={{ fontSize: 11, p: 1, bgcolor: 'action.hover', borderRadius: 1,
                   overflowX: 'auto', cursor: 'pointer' }}
              onClick={() => copy(t.scopes)}
              title="Click to copy"
            >
              {t.scopes}
            </Box>
            <Button
              size="small" sx={{ mt: 0.5 }}
              onClick={() => diagnose(t.side as 'source' | 'target')}
              disabled={diagnosing === t.side}
            >
              {diagnosing === t.side ? 'Checking each scope…' : 'Diagnose scopes'}
            </Button>
            {diag && (
              <Box sx={{ mt: 1 }}>
                {diag.error && !diag.combined_ok && (
                  <Alert severity="warning" sx={{ mb: 1, fontSize: 12 }}>
                    Combined request failed: {diag.error}
                  </Alert>
                )}
                {diag.combined_ok ? (
                  <Alert severity="success" sx={{ fontSize: 12 }}>
                    All {diag.scopes.length} scope(s) authorised.
                  </Alert>
                ) : (
                  <Stack spacing={0.5}>
                    {diag.scopes.map((s) => (
                      <Box key={s.scope} sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                        <Chip
                          size="small" label={s.ok ? 'OK' : 'FAIL'}
                          color={s.ok ? 'success' : 'error'}
                        />
                        <Typography variant="caption" sx={{ fontFamily: 'ui-monospace, monospace' }}>
                          {s.scope}
                        </Typography>
                      </Box>
                    ))}
                  </Stack>
                )}
              </Box>
            )}
            {(() => {
              const full = t.side === 'source' ? dwd.migrate_source_full : dwd.migrate_target_full
              if (!full || !full.length) return null
              const open = !!showFull[t.side]
              const line = full.join(',')
              return (
                <Box sx={{ mt: 1 }}>
                  <Button
                    size="small"
                    onClick={() => setShowFull((prev) => ({ ...prev, [t.side]: !prev[t.side] }))}
                  >
                    {open ? 'Hide' : 'Show'} MIGRATE {t.side.toUpperCase()} full key
                    ({full.length} scopes, every feature toggle, paste once)
                  </Button>
                  {open && (
                    <Box
                      component="pre"
                      sx={{ fontSize: 11, p: 1, mt: 0.5, bgcolor: 'action.hover',
                           borderRadius: 1, overflowX: 'auto', cursor: 'pointer' }}
                      onClick={() => copy(line)}
                      title="Click to copy"
                    >
                      {line}
                    </Box>
                  )}
                </Box>
              )
            })()}
          </Box>
        )
      })}
      <Button size="small" variant="outlined" onClick={check} disabled={checking}>
        Check delegation now
      </Button>
      {result && <Typography variant="caption" sx={{ ml: 1 }}>{result}</Typography>}
    </Box>
  )
}

export default Wizard
