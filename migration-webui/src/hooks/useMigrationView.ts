import { useEffect, useState } from 'react'
import { type Cutover, fetchCutover, fetchStatus, type StatusView } from '@/api/controlPlane'

export interface MigrationView {
  view: StatusView | null
  cutover: Cutover | null
  /** Nothing has run for this migration yet: not a failure (an operator's own login answers it too). */
  missing: boolean
  error: string
}
const EMPTY: MigrationView = { view: null, cutover: null, missing: false, error: '' }

/** Where one migration stands and what its domain switch still needs, every 30 seconds. Home and the migration's own page
 *  both read it here, so they cannot say two different things. */
export function useMigrationView(id: number | undefined): MigrationView {
  const [s, setS] = useState<MigrationView>(EMPTY)
  useEffect(() => {
    setS(EMPTY)
    if (!id) return undefined
    let live = true
    const put = (more: Partial<MigrationView>) => { if (live) setS((was) => ({ ...was, ...more })) }
    const load = () => {
      Promise.resolve().then(() => fetchStatus(id)).then((view) => put({ view, missing: false, error: '' }))
        .catch((e) => put(e?.status === 404 ? { missing: true, error: '' } : { error: e instanceof Error ? e.message : String(e) }))
      Promise.resolve().then(() => fetchCutover(id)).then((cutover) => put({ cutover })).catch(() => {})
    }
    load()
    const t = setInterval(load, 30_000)
    return () => { live = false; clearInterval(t) }
  }, [id])
  return s
}
