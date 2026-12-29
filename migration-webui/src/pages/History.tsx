/**
 * History: every run of every client this login may open, newest first, as far back as the record goes. One client's own
 * are on its page, under "History and access". It used to show the client picked at the top, or, with none picked, the
 * login's own runs, which are none: past migrations looked lost (28 Dec 2026).
 *
 * Distinct from Jobs (what is running right now) and from any one run's own report (what that run did in detail).
 */
import React from 'react'
import { Box, Typography } from '@mui/material'
import RunsTable from '@/components/RunsTable'

export const History: React.FC = () => (
  <Box>
    <Typography variant="h5" component="h1" sx={{ fontWeight: 700, mb: 0.5 }}>History</Typography>
    <Typography variant="body2" color="text.secondary" sx={{ mb: 1, maxWidth: 780 }}>
      Everything Bitport has run, for current and past clients, newest first.
    </Typography>
    <RunsTable />
  </Box>
)

export default History
