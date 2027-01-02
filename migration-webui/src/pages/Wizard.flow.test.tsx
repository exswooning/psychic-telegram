/**
 * The Setup Wizard's front door.
 *
 * It used to open on "Seed a test tenant / Set up for a real migration" --
 * a choice about MODE, before anyone had said which tenant they meant. So
 * the domain got asked for later, separately, inside whichever panel the
 * mode led to, and a migration asked for its two domains in two different
 * places that never mentioned each other.
 *
 * Now the tenant is the first question and the purpose is the second, and
 * a migration is told up front that it needs a second domain.
 */
import { act, render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import Wizard from './Wizard'
import ViewingAccountSelect from '@/components/ViewingAccountSelect'
import { chosenMigration } from '@/api/migration'
import { looksLikeDomain, domainOf, placeMigration } from './Wizard.utils'

const seedEnabled = vi.fn()
const fullSetup = vi.fn()
const setupStatus = vi.fn().mockResolvedValue({ running: false, result: null })
const allDomains = vi.fn(() => Promise.resolve(
  { superadmin: true, domains: [] as import('@/api/controlPlane').ConfiguredDomain[] }))
const migrations = vi.fn(() => Promise.resolve({ migrations: [] as import('@/api/controlPlane').MigrationRow[] }))
const openMig = vi.fn()
const tenantConfig = vi.fn((side: string) => Promise.resolve(
  { side, domain: '', adminEmail: '', hasKey: false, clientId: '', scopes: [] as string[] }))
vi.mock('@/api/controlPlane', () => ({
  fetchMe: () => seedEnabled(),
  fetchMigrations: () => migrations(),
  fetchAdminAccounts: () => Promise.resolve([3, 9].map((id) => ({ id, email: `m${id}@x`, source_domain: null, target_domain: null }))),
  openMigration: (...a: unknown[]) => openMig(...a),
  startFullSetup: (...a: unknown[]) => fullSetup(...a),
  fetchFullSetupStatus: (...a: unknown[]) => setupStatus(...a),
  // AuthenticatorCode renders beside the 2-Step banner. Every export a
  // CHILD reaches for has to be here: an unmocked one throws inside render
  // and takes the parent's assertions with it -- which is how this file
  // started failing to find the banner itself.
  fetchMfaCode: () => Promise.resolve({
    accounts: [], email: '', code: '', secondsRemaining: 0 }),
  storeMfaSecret: () => Promise.resolve({ ok: true }),
  // SeedDomainPicker reads this to list the tenants already set up, so the
  // seed path renders cards instead of a sign-in form.
  fetchAllDomains: () => allDomains(),
  fetchTenantConfigStatus: (side: string) => tenantConfig(side),
}))
vi.mock('@/pages/SeedWizard', () => ({
  default: ({ sourceDomain }: { sourceDomain?: string }) =>
    <div data-testid="seed-wizard">seeding {sourceDomain}</div>,
}))
vi.mock('@/components/QuickTenantSetup', () => ({
  default: ({ side, initialDomain, initialEmail }:
             { side: string; initialDomain?: string; initialEmail?: string }) =>
    <div data-testid={`qts-${side}`}>{initialDomain} {initialEmail}</div>,
}))
const narrowScopes = vi.fn().mockResolvedValue({ ok: true })
const removeTenant = vi.fn().mockResolvedValue({ ok: true })
vi.mock('@/components/JobRunner', () => ({ default: () => null }))
// ONE factory for this module. There were two, and the second silently
// replaced the first -- so repairConsoleSetup was declared in a mock that
// never took effect, and every test using it failed with "no export
// defined" while pointing at the wrong line.
vi.mock('@/api/client', () => ({
  fetchStatus: () => Promise.resolve({ steps: [] }),
  fetchActions: () => Promise.resolve({}),
  fetchConfig: () => Promise.resolve({ fields: {} }),
  fetchDwd: () => Promise.resolve({}),
  saveConfig: () => Promise.resolve({ ok: true }),
  setRunMode: () => Promise.resolve({ ok: true }),
  checkStep: () => Promise.resolve({ ok: true }),
  uploadCredential: () => Promise.resolve({ ok: true }),
  checkDwdNow: () => Promise.resolve({}),
  diagnoseScopes: () => Promise.resolve({}),
  removeTenantSetup: (...a: unknown[]) => removeTenant(...a),
  repairConsoleSetup: (...a: unknown[]) => narrowScopes(...a),
}))

beforeEach(() => {
  seedEnabled.mockResolvedValue({ seed_enabled: true })
})

describe('an account whose tenants already have keys', () => {
  it('opens on them, not on the sign-in form, and Change goes back', async () => {
    tenantConfig.mockImplementation((side: string) => Promise.resolve(
      side === 'source'
        ? { side, domain: 'src.com', adminEmail: 'a@src.com', hasKey: true, clientId: '1', scopes: [] }
        : { side, domain: 'tgt.com', adminEmail: 'a@tgt.com', hasKey: false, clientId: '', scopes: [] }))
    view()
    expect(await screen.findByTestId('wizard-change')).toBeInTheDocument()
    expect(screen.queryByTestId('admin-email')).toBeNull()
    expect(screen.getByText('src.com')).toBeInTheDocument()
    fireEvent.click(screen.getByTestId('wizard-change'))
    expect(await screen.findByTestId('admin-email')).toBeInTheDocument()
    tenantConfig.mockImplementation((side: string) => Promise.resolve(
      { side, domain: '', adminEmail: '', hasKey: false, clientId: '', scopes: [] }))
  })
})

const view = () => render(<MemoryRouter><Wizard /></MemoryRouter>)

/** Step one is a sign-in now: the domain comes out of the email. */
const signIn = async (email: string, password = 'hunter22222') => {
  fireEvent.change(await screen.findByTestId('admin-email'),
                   { target: { value: email } })
  fireEvent.change(screen.getByTestId('admin-password'),
                   { target: { value: password } })
  fireEvent.click(screen.getByTestId('creds-next'))
}

/** The destination is a sign-in too: its domain comes out of its admin's address. */
const enterDomain = async (d: string) => signIn(`admin@${d}`)

/** Radio, then Continue -- the same two beats as Google Workspace signup's
 *  "Number of employees" step, which this flow is modelled on. */
const choose = async (purpose: 'seed' | 'migrate') => {
  fireEvent.click(await screen.findByTestId(`purpose-${purpose}`))
  fireEvent.click(screen.getByTestId('purpose-next'))
}

describe('the credential is the first question', () => {
  /* It asked for a domain, then asked for the admin address on a later
     panel -- which contains the domain. Two questions, one fact, and a
     disagreement to handle when they differ. */
  it('opens asking to sign in, not for a mode', async () => {
    view()
    expect(await screen.findByTestId('admin-email')).toBeInTheDocument()
    expect(screen.queryByTestId('purpose-seed')).toBeNull()
  })

  it('will not continue on an empty form', async () => {
    view()
    await screen.findByTestId('admin-email')
    expect(screen.getByTestId('creds-next')).toBeDisabled()
  })

  it('will not continue on an address that is not one', async () => {
    view()
    fireEvent.change(await screen.findByTestId('admin-email'),
                     { target: { value: 'admin' } })
    fireEvent.change(screen.getByTestId('admin-password'),
                     { target: { value: 'x' } })
    expect(screen.getByTestId('creds-next')).toBeDisabled()
  })

  it('will not continue without a password', async () => {
    view()
    fireEvent.change(await screen.findByTestId('admin-email'),
                     { target: { value: 'admin@acme.com' } })
    expect(screen.getByTestId('creds-next')).toBeDisabled()
  })

  it('hides the password by default and reveals it on the eye', async () => {
    /* A tenant super-admin password typed blind is a support ticket waiting
       to happen; the field is masked until asked otherwise. */
    view()
    const pw = await screen.findByTestId('admin-password')
    expect(pw).toHaveAttribute('type', 'password')
    fireEvent.click(screen.getByTestId('toggle-password'))
    expect(pw).toHaveAttribute('type', 'text')
    fireEvent.click(screen.getByTestId('toggle-password'))
    expect(pw).toHaveAttribute('type', 'password')
  })

  it('says why, rather than just staying disabled', async () => {
    view()
    fireEvent.change(await screen.findByTestId('admin-email'),
                     { target: { value: 'admin' } })
    expect(screen.getByText(/full admin address/i)).toBeInTheDocument()
  })

  it('does not complain before anything has been typed', async () => {
    view()
    await screen.findByTestId('admin-email')
    expect(screen.queryByText(/full admin address/i)).toBeNull()
  })

  it('says the password is kept, who can read it and until when', async () => {
    /* It said "never stored" while setup kept the login for the teardown by default. Handing a super-admin password to a
       web form is the moment someone hesitates: what it says there has to be true. */
    view()
    await screen.findByTestId('admin-email')
    expect(screen.getByText(/keeps it on the server.*administrator can read it, and deletes it at the teardown/i)).toBeInTheDocument()
    expect(screen.queryByText(/never stored/i)).toBeNull()
  })
})

describe('the domain comes out of the address', () => {
  it('derives it rather than asking twice', async () => {
    view()
    fireEvent.change(await screen.findByTestId('admin-email'),
                     { target: { value: 'admin@acme.com' } })
    expect(await screen.findByTestId('derived-domain')).toHaveTextContent('acme.com')
  })

  it('shows it before it is acted on, so a typo is visible', async () => {
    view()
    fireEvent.change(await screen.findByTestId('admin-email'),
                     { target: { value: 'admin@acme.co.uk' } })
    expect(await screen.findByTestId('derived-domain')).toHaveTextContent('acme.co.uk')
  })

  it('carries it into the purpose step', async () => {
    view()
    await signIn('admin@acme.com')
    expect(await screen.findByRole('heading', { name: 'acme.com' }))
      .toBeInTheDocument()
  })

  it('domainOf takes the last @, so a quoted local part cannot fool it', () => {
    expect(domainOf('a@b@acme.com')).toBe('acme.com')
    expect(domainOf('ADMIN@ACME.COM')).toBe('acme.com')
    expect(domainOf('nope')).toBe('')
  })
})

describe('then what the tenant is for', () => {
  it('offers seed and migrate once a domain is known', async () => {
    view()
    await signIn('admin@acme.com')
    expect(await screen.findByTestId('purpose-seed')).toBeInTheDocument()
    expect(screen.getByTestId('purpose-migrate')).toBeInTheDocument()
  })

  it('names the tenant being decided about', async () => {
    view()
    await signIn('admin@acme.com')
    expect(await screen.findByRole('heading', { name: 'acme.com' }))
      .toBeInTheDocument()
  })

  it('hides seeding from an account not entitled to it', async () => {
    seedEnabled.mockResolvedValue({ seed_enabled: false })
    view()
    await signIn('admin@acme.com')
    await screen.findByTestId('purpose-migrate')
    expect(screen.queryByTestId('purpose-seed')).toBeNull()
  })
})

describe('seeding goes straight to work', () => {
  it('does not ask for a second domain', async () => {
    view()
    await signIn('admin@acme.com')
    await choose('seed')
    expect(await screen.findByTestId('seed-wizard')).toBeInTheDocument()
  })

  it('carries the domain into the setup panel', async () => {
    view()
    await signIn('admin@acme.com')
    await choose('seed')
    expect(await screen.findByTestId('seed-wizard'))
      .toHaveTextContent('seeding acme.com')
  })
})

describe('migrating asks where it is going', () => {
  it("asks for the destination's admin, not a bare domain", async () => {
    view()
    await signIn('admin@acme.com')
    await choose('migrate')
    expect(await screen.findByRole('heading', { name: /where is it going/i }))
      .toBeInTheDocument()
    expect(screen.getByTestId('admin-email')).toHaveValue('')
    fireEvent.change(screen.getByTestId('admin-email'),
                     { target: { value: 'info@newco.com' } })
    expect(screen.getByTestId('derived-domain')).toHaveTextContent('newco.com')
  })

  it('still names the source it is migrating away from', async () => {
    view()
    await signIn('admin@acme.com')
    await choose('migrate')
    expect(await screen.findByText(/acme\.com is the source/)).toBeInTheDocument()
  })

  it('refuses the same domain on both sides', async () => {
    view()
    await signIn('admin@acme.com')
    await choose('migrate')
    await screen.findByRole('heading', { name: /where is it going/i })
    fireEvent.change(screen.getByTestId('admin-email'),
                     { target: { value: 'other@acme.com' } })
    fireEvent.change(screen.getByTestId('admin-password'),
                     { target: { value: 'hunter22222' } })
    expect(screen.getByTestId('creds-next')).toBeDisabled()
    expect(screen.getByText(/same tenant/)).toBeInTheDocument()
  })

  it('says which side is read and which is written', async () => {
    view()
    await signIn('admin@acme.com')
    await choose('migrate')
    expect(await screen.findByText(/read, never written/)).toBeInTheDocument()
  })

  it('hands each domain to its own side', async () => {
    view()
    await signIn('admin@acme.com')
    await choose('migrate')
    await enterDomain('newco.com')
    await waitFor(() =>
      expect(screen.getByTestId('qts-source')).toHaveTextContent('acme.com'))
    expect(screen.getByTestId('qts-target')).toHaveTextContent('newco.com')
  })

  it("signs the target card in as the destination admin, not a second Google sign-in", async () => {
    view()
    await signIn('admin@acme.com')
    await choose('migrate')
    await enterDomain('newco.com')
    await waitFor(() =>
      expect(screen.getByTestId('qts-target')).toHaveTextContent('admin@newco.com'))
  })
})

describe('the destination can be a tenant already set up', () => {
  const row = (domain: string, side: 'source' | 'target', extra = {}) => ({
    accountId: 3, accountEmail: 'a@x', side, domain, adminEmail: `info@${domain}`,
    hasKey: true, clientId: '1', superseded: false, ...extra })

  it('offers them, not the source itself, nor one with no key or one replaced', async () => {
    allDomains.mockResolvedValueOnce({ superadmin: true, domains: [
      row('acme.com', 'source'), row('newco.com', 'target'), row('newco.com', 'source'),
      row('nokey.com', 'target', { hasKey: false }), row('old.com', 'target', { superseded: true }),
    ] })
    view()
    await signIn('admin@acme.com')
    await choose('migrate')
    const box = await screen.findByTestId('existing-tenants')
    expect(box).toHaveTextContent('newco.com')
    expect(box).not.toHaveTextContent('acme.com')
    expect(box).not.toHaveTextContent('nokey.com')
    expect(box).not.toHaveTextContent('old.com')
    expect(screen.getAllByTestId('existing-newco.com')).toHaveLength(1)
  })

  it('fills its admin and continues without a password', async () => {
    allDomains.mockResolvedValueOnce({ superadmin: true, domains: [row('newco.com', 'target')] })
    view()
    await signIn('admin@acme.com')
    await choose('migrate')
    fireEvent.click(await screen.findByTestId('existing-newco.com'))
    expect(screen.getByTestId('admin-email')).toHaveValue('info@newco.com')
    expect(screen.getByTestId('creds-next')).toBeEnabled()
    fireEvent.click(screen.getByTestId('creds-next'))
    await waitFor(() =>
      expect(screen.getByTestId('qts-target')).toHaveTextContent('newco.com'))
  })
})

describe('the first tenant set up as the destination', () => {
  it('asks where the data comes from, and hands each domain to its side', async () => {
    view()
    await signIn('nestnepal@mdharan.com')
    fireEvent.click(await screen.findByTestId('purpose-migrate'))
    fireEvent.click(await screen.findByTestId('role-target'))
    fireEvent.click(screen.getByTestId('purpose-next'))
    expect(await screen.findByRole('heading', { name: /where is it coming from/i })).toBeInTheDocument()
    expect(screen.getByText(/mdharan\.com is the destination/)).toBeInTheDocument()
    await enterDomain('gorkhatweed.com')
    await waitFor(() =>
      expect(screen.getByTestId('qts-source')).toHaveTextContent('gorkhatweed.com admin@gorkhatweed.com'))
    expect(screen.getByTestId('qts-target')).toHaveTextContent('mdharan.com nestnepal@mdharan.com')
  })

  it('can leave the source to choose later', async () => {
    view()
    await signIn('nestnepal@mdharan.com')
    fireEvent.click(await screen.findByTestId('purpose-migrate'))
    fireEvent.click(await screen.findByTestId('role-target'))
    fireEvent.click(screen.getByTestId('purpose-next'))
    fireEvent.click(await screen.findByRole('button', { name: /choose the source later/i }))
    await waitFor(() =>
      expect(screen.getByTestId('qts-target')).toHaveTextContent('mdharan.com nestnepal@mdharan.com'))
    expect(screen.getByTestId('qts-source')).not.toHaveTextContent(/@/)
  })
})

describe('a reload', () => {
  it('keeps the setup page it was on, without the passwords', async () => {
    const first = view()
    await signIn('nestnepal@mdharan.com')
    fireEvent.click(await screen.findByTestId('purpose-migrate'))
    fireEvent.click(await screen.findByTestId('role-target'))
    fireEvent.click(screen.getByTestId('purpose-next'))
    await enterDomain('dharan.gov.np')
    await waitFor(() => expect(screen.getByTestId('qts-source')).toBeInTheDocument())
    first.unmount()
    expect(sessionStorage.getItem('bitport.wizard')).not.toContain('hunter22222')
    view()
    await waitFor(() =>
      expect(screen.getByTestId('qts-source')).toHaveTextContent('dharan.gov.np admin@dharan.gov.np'))
    expect(screen.getByTestId('qts-target')).toHaveTextContent('mdharan.com nestnepal@mdharan.com')
  })
})

describe('going back', () => {
  it('can change the tenant after choosing a purpose', async () => {
    view()
    await signIn('admin@acme.com')
    await choose('seed')
    fireEvent.click(await screen.findByTestId('wizard-change'))
    expect(await screen.findByTestId('admin-email')).toBeInTheDocument()
  })

  it('remembers the address rather than making it be retyped', async () => {
    view()
    await signIn('admin@acme.com')
    await choose('seed')
    fireEvent.click(await screen.findByTestId('wizard-change'))
    expect(await screen.findByTestId('admin-email')).toHaveValue('admin@acme.com')
  })
})

describe('looksLikeDomain', () => {
  it('accepts real ones', () => {
    for (const d of ['acme.com', 'source.rohitrokaya.com.np', 'a-b.co.uk'])
      expect(looksLikeDomain(d)).toBe(true)
  })
  it('rejects the near misses people actually type', () => {
    for (const d of ['acme', 'admin@acme.com', 'acme.', '.acme.com',
                     'two words.com', 'https://acme.com', ''])
      expect(looksLikeDomain(d)).toBe(false)
  })
})


describe('it reads like the Google Workspace signup it sits beside', () => {
  it('leads with one large heading, not a section title', async () => {
    /* The page used an h4 at 1.5rem, which reads as a settings pane rather
       than the front door of a setup. */
    view()
    const h = await screen.findByRole('heading', { name: /let's get started/i })
    expect(h.tagName).toBe('H1')
  })

  it('asks for one thing at a time -- a sign-in is one thing', async () => {
    view()
    await screen.findByTestId('admin-email')
    // The password is type=password, so it is not a "textbox" role.
    expect(screen.getAllByRole('textbox')).toHaveLength(1)
  })

  it('offers exactly two purposes, because there are two', async () => {
    /* A third option ("set it up for both") used to sit here and be the
       DEFAULT, so the page opened having already answered its own question
       with the one answer that is not a purpose. */
    view()
    await signIn('admin@acme.com')
    expect(await screen.findByTestId('purpose-seed')).toBeInTheDocument()
    expect(screen.getByTestId('purpose-migrate')).toBeInTheDocument()
    expect(screen.queryByTestId('purpose-later')).toBeNull()
  })

  it('preselects neither, so the operator actually chooses', async () => {
    view()
    await signIn('admin@acme.com')
    expect(await screen.findByTestId('purpose-seed')).not.toBeChecked()
    expect(screen.getByTestId('purpose-migrate')).not.toBeChecked()
    expect(screen.getByTestId('purpose-next')).toBeDisabled()
  })

  it('lets the domain be set up as source or target', async () => {
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-migrate'))
    expect(await screen.findByTestId('role-source')).toBeChecked()
    expect(screen.getByTestId('role-target')).toBeInTheDocument()
  })

  it('stops asking which slot a SEED fills', async () => {
    // Seeding writes fabricated data into this tenant and has no
    // counterpart, so "source or target" is a question with no answer.
    // It used to be asked of every purpose, and asked ABOVE the choice
    // that decides whether it means anything.
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-seed'))
    expect(screen.queryByTestId('role-toggle')).toBeNull()
  })

  it('still asks which slot a MIGRATION fills', async () => {
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-migrate'))
    expect(await screen.findByTestId('role-toggle')).toBeInTheDocument()
    expect(screen.getByTestId('role-source')).toBeInTheDocument()
  })

  it('says a SOURCE is read-only, and owns up to the one exception', async () => {
    /* "No write scope is requested" is what this said first, and it is not
       true: source_scopes() swaps drive.readonly for the WRITE scope under
       server_side and link_flip, because files.copy is a create call. A
       promise the config contradicts is worse than no promise. */
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-migrate'))
    fireEvent.click(screen.getByTestId('role-source'))
    const box = await screen.findByTestId('role-scopes')
    expect(box).toHaveTextContent(/read-only/i)
    expect(box).toHaveTextContent(/server-side or link-flip/i)
  })

  it('says a TARGET is granted read AND write', async () => {
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-migrate'))
    fireEvent.click(screen.getByTestId('role-target'))
    expect(await screen.findByTestId('role-scopes'))
      .toHaveTextContent(/read and write/i)
  })
})

describe('the panel beside the form says something true', () => {
  /* Google puts marketing there. This carries what the wizard is about to
     do -- and has to actually change with the answer, or it is just a
     differently-shaped ornament. */
  it('says what setting up a domain gets you', async () => {
    view()
    expect(await screen.findByText(/own throwaway Cloud project/i))
      .toBeInTheDocument()
  })

  it('explains what the password is for, where it is asked for', async () => {
    view()
    await screen.findByTestId('admin-email')
    expect(screen.getByText(/signs in to Google's consoles/i)).toBeInTheDocument()
  })

  it('changes when the purpose is picked', async () => {
    view()
    await signIn('admin@acme.com')
    // Back to the undecided panel first -- 'later' is preselected now, so
    // the neutral copy is not what the page opens on.
    fireEvent.click(await screen.findByTestId('purpose-seed'))
    expect(await screen.findByText(/written into\s+acme\.com/i)).toBeInTheDocument()
    fireEvent.click(screen.getByTestId('purpose-migrate'))
    expect(await screen.findByText(/only ever reads the source/i))
      .toBeInTheDocument()
  })

  it('names the tenant it is talking about', async () => {
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-seed'))
    expect(await screen.findByText(/written into\s+acme\.com/i)).toBeInTheDocument()
  })

  it('states the read-only guarantee on the migrate path', async () => {
    /* The single most important fact about pointing this at a real tenant.
       The artwork carries direction; this sentence carries the promise. */
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-migrate'))
    expect(await screen.findByText(/physically cannot write to it/i))
      .toBeInTheDocument()
  })
})

describe('the panel is designed, not annotated', () => {
  /* It began as a labelled schematic -- tenant boxes, arrows, captions --
     which read as a figure lifted out of documentation on the first screen
     of a setup. The meaning lives in the composition now; the words live
     under it. */
  const art = () => document.querySelector('svg[role="img"]')

  it('shows artwork on the first step', async () => {
    view()
    await screen.findByTestId('admin-email')
    expect(art()).toBeTruthy()
  })

  it('carries no labels inside the drawing', async () => {
    view()
    await screen.findByTestId('admin-email')
    expect(art()!.querySelectorAll('text')).toHaveLength(0)
  })

  it('still describes itself for a reader who cannot see it', async () => {
    view()
    await screen.findByTestId('admin-email')
    expect(art()!.getAttribute('aria-label')).toMatch(/tenant/i)
  })

  it('changes with the choice rather than being one static picture', async () => {
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-migrate'))
    await waitFor(() =>
      expect(art()!.getAttribute('aria-label')).toMatch(/one direction only/i))
    fireEvent.click(screen.getByTestId('purpose-seed'))
    await waitFor(() =>
      expect(art()!.getAttribute('aria-label')).toMatch(/falling into a single tenant/i))
  })

  it('scales with its column instead of overflowing it', async () => {
    view()
    await screen.findByTestId('admin-email')
    expect(art()!.getAttribute('viewBox')).toBeTruthy()
    expect(art()!.getAttribute('width')).toBe('100%')
  })

  it('gives its gradients unique ids per variant, so two cannot collide', async () => {
    /* Every SVG on a page shares one id namespace: a fixed "grad" would
       mean the second illustration silently renders with the first one's
       fill. */
    view()
    await screen.findByTestId('admin-email')
    const ids = [...art()!.querySelectorAll('[id]')].map((n) => n.id)
    expect(ids.every((i) => i.startsWith('wa-setup'))).toBe(true)
  })
})


describe('the illustration fills its frame', () => {
  /* The first version drew inside about 70% of the viewBox width and half
     its height. Scaled to the column, that rendered small with a dead band
     above the headline -- empty space that read as a mistake rather than as
     air. */
  const art = () => document.querySelector('svg[role="img"]')!

  const bounds = () => {
    const vb = art().getAttribute('viewBox')!.split(' ').map(Number)
    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity
    for (const r of art().querySelectorAll('rect')) {
      // Only rects that actually declare a position. The full-bleed texture
      // rect omits x/y -- and Number(null) is 0, not NaN, so the obvious
      // guard let it through and it became the bounds. These tests then
      // measured the background and passed with the artwork shrunk back to
      // its original size, which is precisely the bug they exist to catch.
      const ax = r.getAttribute('x'), ay = r.getAttribute('y')
      if (ax === null || ay === null) continue
      const x = Number(ax), y = Number(ay)
      const w = Number(r.getAttribute('width')), h = Number(r.getAttribute('height'))
      if ([x, y, w, h].some(Number.isNaN)) continue
      minX = Math.min(minX, x); maxX = Math.max(maxX, x + w)
      minY = Math.min(minY, y); maxY = Math.max(maxY, y + h)
    }
    return { vw: vb[2], vh: vb[3], w: maxX - minX, h: maxY - minY, minX, maxX }
  }

  it('uses most of the width it is given', async () => {
    view()
    await screen.findByTestId('admin-email')
    const b = bounds()
    expect(b.w / b.vw).toBeGreaterThan(0.85)
  })

  it('and most of the height, so there is no dead band under it', async () => {
    view()
    await screen.findByTestId('admin-email')
    const b = bounds()
    expect(b.h / b.vh).toBeGreaterThan(0.65)
  })

  it('sits roughly centred rather than drifting to one side', async () => {
    view()
    await screen.findByTestId('admin-email')
    const b = bounds()
    const leftGap = b.minX
    const rightGap = b.vw - b.maxX
    expect(Math.abs(leftGap - rightGap)).toBeLessThan(b.vw * 0.12)
  })

  it('lights the top edge of every card, so none reads as a hole', async () => {
    /* Dark mode specifically: a flat rectangle with no lit edge looks
       punched out of the panel rather than resting on it. */
    view()
    await screen.findByTestId('admin-email')
    const cards = art().querySelectorAll('rect[rx="18"], rect[rx="16"]')
    const edges = art().querySelectorAll('path[stroke-width="1"]')
    expect(edges.length).toBeGreaterThanOrEqual(cards.length)
  })
})


describe('setting everything up in one go', () => {
  /* full_setup already does the whole sequence -- project, APIs, service
     account, key, delegation, verify. It was only ever reached through a
     page of controls because that page predates the wizard knowing the
     domain and the credentials. It knows both by the time this button
     exists. */
  beforeEach(() => { fullSetup.mockReset(); fullSetup.mockResolvedValue({ ok: true }) })

  it('is offered once a purpose is picked', async () => {
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-seed'))
    expect(screen.getByTestId('purpose-auto')).toBeEnabled()
  })

  it('waits for a purpose, because the grant depends on it', async () => {
    /* It used to be enabled on arrival, because a third option granting
       BOTH scope sets was preselected. Running the whole setup before
       anyone said what the tenant was for is what made that grant wide. */
    view()
    await signIn('admin@acme.com')
    expect(await screen.findByTestId('purpose-auto')).toBeDisabled()
    fireEvent.click(screen.getByTestId('purpose-migrate'))
    expect(screen.getByTestId('purpose-auto')).toBeEnabled()
  })

  it('sends the domain and credentials it already has', async () => {
    view()
    await signIn('admin@acme.com', 'sekrit123')
    fireEvent.click(await screen.findByTestId('purpose-seed'))
    fireEvent.click(screen.getByTestId('purpose-auto'))
    await waitFor(() => expect(fullSetup).toHaveBeenCalled())
    const [, side, domain, email, password] = fullSetup.mock.calls[0]
    expect(side).toBe('source')
    expect(domain).toBe('acme.com')
    expect(email).toBe('admin@acme.com')
    expect(password).toBe('sekrit123')
  })

  it('runs for real, not as a dry run', async () => {
    /* dryRun defaults to true on the API. A "set everything up" that
       quietly did nothing would be the worst possible default here. */
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-seed'))
    fireEvent.click(screen.getByTestId('purpose-auto'))
    await waitFor(() => expect(fullSetup).toHaveBeenCalled())
    expect(fullSetup.mock.calls[0][5]).toMatchObject({ dryRun: false })
  })

  it('warns that a 2-Step prompt cannot be answered for you', async () => {
    view()
    await signIn('admin@acme.com')
    expect(await screen.findByText(/2-Step prompt on your phone/i))
      .toBeInTheDocument()
  })

  it('surfaces a refusal instead of moving on as if it worked', async () => {
    fullSetup.mockResolvedValue({ ok: false, detail: 'capacity is full' })
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-seed'))
    fireEvent.click(screen.getByTestId('purpose-auto'))
    expect(await screen.findByTestId('purpose-auto-error'))
      .toHaveTextContent(/capacity is full/)
  })

  it('stays on the choice when it failed, so it can be retried', async () => {
    fullSetup.mockResolvedValue({ ok: false, detail: 'nope' })
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-seed'))
    fireEvent.click(screen.getByTestId('purpose-auto'))
    await screen.findByTestId('purpose-auto-error')
    expect(screen.getByTestId('purpose-auto')).toBeInTheDocument()
  })

  it('the step-by-step route is still there beside it', async () => {
    /* Which is what you want when a tenant is unusual, or a phase has
       already failed once. */
    view()
    await signIn('admin@acme.com')
    expect(await screen.findByTestId('purpose-next')).toBeInTheDocument()
  })
})


describe('choosing a purpose narrows the delegation', () => {
  /* Setup grants the union so the tenant works either way immediately.
     Choosing migrate has to REMOVE the source's write scopes: the
     read-only source is the guarantee this tool rests on, and a grant left
     wide makes it untrue with nothing on screen to say so. Live, the source
     held 25 scopes including full Gmail and admin.directory.user. */
  beforeEach(() => { narrowScopes.mockClear() })

  it('asks for the migrate scope set when migrating', async () => {
    view()
    await signIn('admin@acme.com', 'pw123456')
    await choose('migrate')
    await waitFor(() => expect(narrowScopes).toHaveBeenCalled())
    const [side, , opts] = narrowScopes.mock.calls[0]
    expect(side).toBe('source')
    expect(opts).toMatchObject({ purpose: 'migrate' })
  })

  it('asks for the seed scope set when seeding', async () => {
    view()
    await signIn('admin@acme.com', 'pw123456')
    await choose('seed')
    await waitFor(() => expect(narrowScopes).toHaveBeenCalled())
    expect(narrowScopes.mock.calls[0][2]).toMatchObject({ purpose: 'seed' })
  })

  it('narrows the side being SET UP, not always the source', async () => {
    /* This passed a literal 'source' whatever slot had just been chosen,
       so setting a domain up as the TARGET re-granted the delegation on a
       different tenant and left the target's own grant untouched. The
       scopes were right; the domain they landed on was not, which is why
       nothing failed loudly. */
    view()
    await signIn('admin@acme.com', 'pw123456')
    fireEvent.click(await screen.findByTestId('purpose-migrate'))
    fireEvent.click(screen.getByTestId('role-target'))
    fireEvent.click(screen.getByTestId('purpose-next'))
    await waitFor(() => expect(narrowScopes).toHaveBeenCalled())
    expect(narrowScopes.mock.calls[0][0]).toBe('target')
  })

  it('does not touch the Chat app while narrowing', async () => {
    /* Re-running the console Chat step on every purpose choice would drive
       a browser for minutes to redo something already done. */
    view()
    await signIn('admin@acme.com', 'pw123456')
    await choose('migrate')
    await waitFor(() => expect(narrowScopes).toHaveBeenCalled())
    expect(narrowScopes.mock.calls[0][2]).toMatchObject({ chat: false })
  })
})


describe('the setup reports itself while it runs', () => {
  /* "Set everything up for me" fired and forgot: it jumped straight on, so
     a minute of provisioning looked identical to a button that had done
     nothing -- and any 2-Step prompt waiting on somebody's phone appeared
     on a panel they had not arrived at. */
  beforeEach(() => {
    fullSetup.mockResolvedValue({ ok: true })
    setupStatus.mockResolvedValue({ running: false, result: null })
  })

  it('shows a progress bar once it is running', async () => {
    setupStatus.mockResolvedValue({
      running: true, result: null, progressPct: 42,
      progressLabel: 'enabling APIs' })
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-seed'))
    fireEvent.click(screen.getByTestId('purpose-auto'))
    expect(await screen.findByTestId('setup-progress')).toBeInTheDocument()
  })

  it('shows the percent while it runs, not the step-by-step narration',
     async () => {
    /* full_setup.py's own step sentences ("signing in to Google Cloud as
       ...") used to render verbatim here. The bar and percentage already
       say a real job is running; the sentence-by-sentence account added
       noise no decision depended on, and it named the admin email on
       screen for no reason a viewer needed. */
    setupStatus.mockResolvedValue({
      running: true, result: null, progressPct: 42,
      progressLabel: 'enabling APIs' })
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-seed'))
    fireEvent.click(screen.getByTestId('purpose-auto'))
    expect(await screen.findByText('42%')).toBeInTheDocument()
    expect(screen.queryByText(/enabling APIs/)).toBeNull()
  })

  it('stays on the step instead of jumping away', async () => {
    setupStatus.mockResolvedValue({ running: true, result: null })
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-seed'))
    fireEvent.click(screen.getByTestId('purpose-auto'))
    await screen.findByTestId('setup-progress')
    expect(screen.getByTestId('purpose-seed')).toBeInTheDocument()
  })

  it('surfaces a 2-Step prompt where the setup is being watched', async () => {
    /* The browser doing the signing in is headless on the server. */
    setupStatus.mockResolvedValue({
      running: true, result: null,
      challenge: 'Check your phone / tap 47 / Pixel 7' })
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-seed'))
    fireEvent.click(screen.getByTestId('purpose-auto'))
    expect(await screen.findByTestId('mfa-banner')).toHaveTextContent('47')
  })

  it('offers a way on once it has finished', async () => {
    setupStatus.mockResolvedValue({
      running: false, result: { side: 'source', ok: true, phases: [] } })
    view()
    await signIn('admin@acme.com')
    fireEvent.click(await screen.findByTestId('purpose-seed'))
    fireEvent.click(screen.getByTestId('purpose-auto'))
    expect(await screen.findByTestId('setup-done')).toBeInTheDocument()
  })
})


/** Live: setting up dharan.gov.np -> mdharan.com on the account holding
 *  gorkhatweed.com -> s.sarafgloabalexim.com moved gorkhatweed's keys aside. */
describe('where a pair is set up', () => {
  const row = (accountId: number, sourceDomain: string, targetDomain: string) =>
    ({ accountId, accountName: '', sourceDomain, targetDomain, running: false, jobs: [],
       progress: {} as import('@/api/controlPlane').MigrationProgress })
  beforeEach(() => {
    // This Node shadows jsdom's localStorage with an undefined one.
    const store = new Map<string, string>()
    vi.stubGlobal('localStorage', {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => { store.set(k, String(v)) },
      removeItem: (k: string) => { store.delete(k) },
      clear: () => store.clear(),
    })
    sessionStorage.clear()
    openMig.mockReset()
    seedEnabled.mockResolvedValue({ id: 3, seed_enabled: true, migration_id: 3 })
  })

  it('a different pair gets its own migration, never the one in hand', async () => {
    migrations.mockResolvedValue({ migrations: [row(3, 'gorkhatweed.com', 's.sarafgloabalexim.com')] })
    openMig.mockResolvedValue({ ok: true, accountId: 9, actionId: 1, detail: '' })
    await placeMigration('dharan.gov.np', 'mdharan.com')
    expect(openMig).toHaveBeenCalledWith('dharan.gov.np → mdharan.com')
    expect(chosenMigration()).toBe('9')
  })

  /* The address kept naming the client that had been on screen, and the address leads: a reload in the middle of the new
     pair's setup put the browser, and so the rest of that setup, back on the old client. */
  it('takes the address with it, so a reload stays on the new migration', async () => {
    seedEnabled.mockResolvedValue({ id: 3, is_superadmin: true, migration_id: 3 })
    migrations.mockResolvedValue({ migrations: [row(3, 'gorkhatweed.com', 's.sarafgloabalexim.com')] })
    openMig.mockResolvedValue({ ok: true, accountId: 9, actionId: 1, detail: '' })
    let at = ''
    const Where = () => { const l = useLocation(); at = l.pathname + l.search; return null }
    render(<MemoryRouter initialEntries={['/wizard?account=3']}><ViewingAccountSelect /><Where /></MemoryRouter>)
    await screen.findByTestId('viewing-account')
    await act(() => placeMigration('dharan.gov.np', 'mdharan.com'))
    expect(chosenMigration()).toBe('9')
    expect(at).toBe('/wizard?account=9')
  })

  it('trying again after a failed setup reuses the empty migration it left', async () => {
    migrations.mockResolvedValue({ migrations: [row(3, 'gorkhatweed.com', 's.sarafgloabalexim.com'),
                                                { ...row(6, '', ''), ownerId: 3 }] })
    await placeMigration('s.sarafgloabalexim.com', 't.sarafgloabalexim.com')
    expect(openMig).not.toHaveBeenCalled()
    expect(chosenMigration()).toBe('6')
  })

  it('a pair half set up goes back to its own, not a new one', async () => {
    migrations.mockResolvedValue({ migrations: [row(3, 'gorkhatweed.com', 's.sarafgloabalexim.com'),
                                                { ...row(6, 's.sarafgloabalexim.com', ''), ownerId: 3 }] })
    await placeMigration('s.sarafgloabalexim.com', 't.sarafgloabalexim.com')
    expect(openMig).not.toHaveBeenCalled()
    expect(chosenMigration()).toBe('6')
  })

  it('the same pair goes back to its own', async () => {
    migrations.mockResolvedValue({ migrations: [row(3, 'gorkhatweed.com', 's.sarafgloabalexim.com'),
                                                row(9, 'dharan.gov.np', 'mdharan.com')] })
    await placeMigration('dharan.gov.np', 'mdharan.com')
    expect(openMig).not.toHaveBeenCalled()
    expect(chosenMigration()).toBe('9')
  })

  it('a login with nothing set up uses its own', async () => {
    migrations.mockResolvedValue({ migrations: [] })
    await placeMigration('dharan.gov.np', '')
    expect(openMig).not.toHaveBeenCalled()
    expect(chosenMigration()).toBe('')
  })

  it('stops, and says why, at the login\'s limit -- touching nothing', async () => {
    migrations.mockResolvedValue({ migrations: [row(3, 'gorkhatweed.com', 's.sarafgloabalexim.com')] })
    openMig.mockResolvedValue({ ok: false, accountId: null, actionId: 1,
                                detail: 'this login may hold 1 migration(s) and holds 1' })
    await expect(placeMigration('dharan.gov.np', 'mdharan.com')).rejects.toThrow(/may hold 1/)
    expect(chosenMigration()).toBe('')
  })
})
