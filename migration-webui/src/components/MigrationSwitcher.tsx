/**
 * Which migration every page is about, when this login has more than one.
 *
 * Each migration is its own account on the server (keys, ledger, jobs), so switching
 * reloads the app: every page then asks about the chosen one, with nothing cached
 * from the last.
 */
import React, { useEffect, useState } from 'react'
import { MenuItem, TextField } from '@mui/material'
import { fetchMe, fetchMigrations, MigrationRow } from '@/api/controlPlane'
import { CHANGED, switchMigration } from '@/api/migration'
import { ownName } from '@/utils/accountLabel'

const label = (m: MigrationRow) => {
  if (!m.sourceDomain && !m.targetDomain) return m.accountName
  const pair = `${m.sourceDomain || 'old Workspace not chosen'} → ${m.targetDomain || 'new Workspace not chosen'}`
  const own = ownName(m.accountName, m.sourceDomain, m.targetDomain)
  return own ? `${own} (${pair})` : pair
}

export const MigrationSwitcher: React.FC = () => {
  const [rows, setRows] = useState<MigrationRow[]>([])
  const [current, setCurrent] = useState<number | null>(null)
  const [login, setLogin] = useState<number | null>(null)

  useEffect(() => {
    const load = () => {
      Promise.resolve().then(() => Promise.all([fetchMigrations(), fetchMe()])).then(([m, me]) => {
        setRows(m.migrations)
        setCurrent(me.migration_id ?? me.id)
        setLogin(me.id)
      }).catch(() => {})
    }
    load()
    window.addEventListener(CHANGED, load)
    return () => window.removeEventListener(CHANGED, load)
  }, [])

  if (rows.length < 2 || current == null) return null
  const known = rows.some((r) => r.accountId === current)
  return (
    <TextField select size="small" value={known ? current : ''} label="Migration"
               data-testid="migration-switcher" sx={{ flex: '1 1 200px', minWidth: 200, maxWidth: 420 }}
               onChange={(e) => {
                 const id = Number(e.target.value)
                 switchMigration(id === login ? null : id)
               }}>
      {rows.map((r) => (
        <MenuItem key={r.accountId} value={r.accountId}>{label(r)}</MenuItem>
      ))}
    </TextField>
  )
}

export default MigrationSwitcher
