import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { fetchMe } from '@/api/controlPlane'
import { chosenMigration } from '@/api/migration'

/** Which account a superadmin is looking at: ?account=<id>, else the migration this tab is on.
 *  undefined = their own. Anyone who is not a superadmin always gets undefined. */
export function useViewedAccount(): number | undefined {
  const [params] = useSearchParams()
  const [isSuper, setIsSuper] = useState(false)
  useEffect(() => {
    let live = true
    fetchMe().then((m) => { if (live) setIsSuper(!!m.is_superadmin) }).catch(() => {})
    return () => { live = false }
  }, [])
  if (!isSuper) return undefined
  return Number(params.get('account')) || Number(chosenMigration()) || undefined
}
