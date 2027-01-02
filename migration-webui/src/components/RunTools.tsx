import React, { useCallback, useEffect, useState } from 'react'
import { Accordion, AccordionDetails, AccordionSummary, Box, Typography } from '@mui/material'
import ExpandMoreIcon from '@mui/icons-material/ExpandMore'
import {
  FleetNode, UserProgress, PublicShare, fetchFleet, fetchUsers, fetchPublicShares,
} from '@/api/controlPlane'
import { removeTenantSetup, repairConsoleSetup } from '@/api/client'
import EmergencyBrake from '@/components/EmergencyBrake'
import WorkingDomains from '@/components/WorkingDomains'
import type { ConfiguredTenant } from '@/components/WorkingDomains'
import DwdSetup from '@/components/DwdSetup'
import InventoryPicker from '@/components/InventoryPicker'
import CoverageAudit from '@/components/CoverageAudit'
import ProvisionUsers from '@/components/ProvisionUsers'
import LicenceReadiness from '@/components/LicenceReadiness'
import RunOptions from '@/components/RunOptions'
import JobController from '@/components/JobController'

/** What only Mission Control used to hold, moved onto Jobs when that page was removed (16 Dec 2026):
 *  the public-share brake, the tenants' setup actions, and the run tools. */
const RunTools: React.FC = () => {
  const [nodes, setNodes] = useState<FleetNode[]>([])
  const [users, setUsers] = useState<UserProgress[]>([])
  const [shares, setShares] = useState<PublicShare[]>([])
  const [tenants, setTenants] = useState<ConfiguredTenant[]>([])

  const refresh = useCallback(() => {
    fetchPublicShares().then(setShares).catch(() => {})
    fetchFleet().then(setNodes).catch(() => {})
    fetchUsers().then(setUsers).catch(() => {})
    // /api/dwd carries each side's domain, admin and client id from the engine's own config.
    fetch('/api/dwd', { credentials: 'include' })
      .then((r) => r.json())
      .then((d) => setTenants((d.tenants || []).map((t: Record<string, string>) => ({
        side: t.side as 'source' | 'target', domain: t.domain || '',
        adminEmail: t.admin, clientId: t.client_id,
      }))))
      .catch(() => setTenants([]))
  }, [])
  useEffect(() => { refresh() }, [refresh])

  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2, mb: 3 }} data-testid="run-tools">
      <EmergencyBrake shares={shares} onReverted={refresh} />
      <WorkingDomains
        tenants={tenants}
        onAct={async (t, mode, password) => {
          const r = mode === 'repair'
            ? await repairConsoleSetup(t.side, password)
            : await removeTenantSetup(t.side, t.domain, password, mode)
          if (!r.ok) throw new Error(r.error || `could not ${mode} the tenant`)
          refresh()
        }} />
      <Accordion variant="outlined" disableGutters TransitionProps={{ unmountOnExit: true }}>
        <AccordionSummary expandIcon={<ExpandMoreIcon />}>
          <Typography variant="h6">Run tools</Typography>
        </AccordionSummary>
        <AccordionDetails sx={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
          <DwdSetup />
          <InventoryPicker />
          <CoverageAudit />
          <ProvisionUsers />
          <LicenceReadiness />
          <RunOptions />
          <JobController users={users} nodes={nodes} onChanged={refresh} />
        </AccordionDetails>
      </Accordion>
    </Box>
  )
}

export default RunTools
