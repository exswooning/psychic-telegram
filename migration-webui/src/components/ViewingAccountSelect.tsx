import React, { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { MenuItem, TextField } from '@mui/material'
import { Account, fetchAdminAccounts, fetchMe } from '@/api/controlPlane'
import { labelFor } from '@/utils/accountLabel'
import { CHANGED, chosenMigration, switchMigration } from '@/api/migration'

/** Superadmin only: pick whose pages to look at. It is the migration this tab is on (api/migration.ts); ?account= names it
 *  too, added back on navigation, so a reload or a copied link opens the same one. */
const ViewingAccountSelect: React.FC = () => {
  const [params, setParams] = useSearchParams()
  const [accounts, setAccounts] = useState<Account[] | null>(null)
  const [chosen, setChosen] = useState(chosenMigration)
  useEffect(() => {
    fetchMe().then((m) => (m.is_superadmin ? fetchAdminAccounts() : null))
      .then(setAccounts).catch(() => setAccounts(null))
  }, [])
  useEffect(() => {
    const name = () => setParams((p) => {
      const id = chosenMigration()
      if (id) p.set('account', id); else p.delete('account')
      return p
    }, { replace: true })
    if (accounts && chosen && !params.get('account')) name()
    // The page itself can move the tab: the Setup Wizard opens a new migration for a new pair. The address still named the
    // old client, so the next load put the browser back on it with the new client's setup half done.
    const follow = () => { setChosen(chosenMigration()); name() }
    window.addEventListener(CHANGED, follow)
    return () => window.removeEventListener(CHANGED, follow)
  }, [accounts, chosen, params, setParams])
  if (!accounts) return null
  return (
    <TextField select size="small" label="Viewing account" value={Number(chosen) || ''}
               onChange={(e) => switchMigration(Number(e.target.value) || null)} sx={{ flex: '1 1 200px', minWidth: 200, maxWidth: 420 }}
               // "My own account" is the empty value: without these the box showed nothing at all.
               SelectProps={{ displayEmpty: true }} InputLabelProps={{ shrink: true }}
               inputProps={{ 'data-testid': 'viewing-account' }}>
      <MenuItem value="">My own account</MenuItem>
      {accounts.map((a) => <MenuItem key={a.id} value={a.id}>{labelFor(a, accounts)}</MenuItem>)}
    </TextField>
  )
}

export default ViewingAccountSelect
