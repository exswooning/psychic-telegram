/**
 * The migration map (api_server /api/v2/migration-map): who is in the move, what each person brings, what is shared and
 * through whom, and what waits on whom. Ledger and sign-ins only, so it is current after every sign-in and run.
 */
import React, { useEffect, useState } from 'react'
import { Accordion, AccordionDetails, AccordionSummary, Chip, Stack, Table, TableBody, TableCell, TableHead, TableRow,
  Typography } from '@mui/material'
import { ExpandMore as ExpandIcon } from '@mui/icons-material'
import { fetchMigrationMap, MigrationMap } from '@/api/signins'

const n = (o: Record<string, number> | undefined, k: string) => (o?.[k] ?? 0).toLocaleString()
const listOf = (o: Record<string, number>) => Object.entries(o).map(([k, v]) => `${v} ${k}`).join(', ')

export const MigrationMapPanel: React.FC<{ accountId: number }> = ({ accountId }) => {
  const [m, setM] = useState<MigrationMap | null>(null)
  useEffect(() => { fetchMigrationMap(accountId).then(setM).catch(() => setM(null)) }, [accountId])
  if (!m) return null
  // The people worth a row: everyone moving, and anyone something waits on. The rest are counted, not listed.
  const rows = m.people.filter((p) => Object.keys(p.moved).length || p.waitingTotal || p.status === 'signed in')
  const s = m.summary
  return (
    <Accordion variant="outlined" sx={{ mb: 2 }} data-testid="migration-map">
      <AccordionSummary expandIcon={<ExpandIcon />}>
        <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap" useFlexGap>
          <Typography variant="subtitle1" fontWeight={600}>Migration map</Typography>
          {Object.entries(s.byStatus).map(([k, v]) => <Chip key={k} size="small" label={`${v} ${k}`} />)}
          {s.waitingItems > 0 && <Chip size="small" color="warning"
            label={`${s.waitingItems} item(s) wait on ${s.waitingOnPeople} people`} />}
        </Stack>
      </AccordionSummary>
      <AccordionDetails>
        <Table size="small">
          <TableHead><TableRow>
            <TableCell>Person</TableCell><TableCell>Goes to</TableCell><TableCell>Status</TableCell>
            <TableCell align="right">Files</TableCell><TableCell align="right">Emails</TableCell>
            <TableCell align="right">Events</TableCell><TableCell>Waiting on them</TableCell>
          </TableRow></TableHead>
          <TableBody>
            {rows.map((p) => (
              <TableRow key={p.source}>
                <TableCell>{p.source}</TableCell><TableCell>{p.target ?? 'no address yet'}</TableCell>
                <TableCell>{p.status}</TableCell>
                <TableCell align="right">{n(p.moved, 'file')}</TableCell>
                <TableCell align="right">{n(p.moved, 'message')}</TableCell>
                <TableCell align="right">{n(p.moved, 'event')}</TableCell>
                <TableCell>{p.waitingTotal ? `${listOf(p.waitingOnThem)} (${p.waitingLands === 'owed'
                  ? 'owed until they have an account' : 'lands on the next run'})` : ''}</TableCell>
              </TableRow>))}
          </TableBody>
        </Table>
        {m.shared.length > 0 && <>
          <Typography variant="subtitle2" sx={{ mt: 2 }}>Shared drives and groups</Typography>
          {m.shared.map((x) => (
            <Typography key={x.source} variant="body2">
              {x.kind}: {x.detail ?? x.source}{x.via ? `, read through ${x.via}` : ''}{x.target ? '' : ' (not moved yet)'}
            </Typography>))}
        </>}
        {m.cannotMove.length > 0 && <>
          <Typography variant="subtitle2" sx={{ mt: 2 }}>Not moved without an admin</Typography>
          {m.cannotMove.map((c) => <Typography key={c} variant="body2">{c}</Typography>)}
        </>}
      </AccordionDetails>
    </Accordion>
  )
}

export default MigrationMapPanel
