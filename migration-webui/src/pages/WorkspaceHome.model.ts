import type { Cutover, MigrationRow, StatusView } from '@/api/controlPlane'
import { spokenTime } from '@/utils/formatters'

export const n = (v: number) => v.toLocaleString()
export const plural = (v: number, one: string, many: string) => `${n(v)} ${v === 1 ? one : many}`
export const names = (who: string[]) => `${who.slice(0, 3).join(', ')}${who.length > 3 ? ` and ${n(who.length - 3)} more` : ''}`

export interface Need { title: string; detail: string; to: string }
/** What a person has to do now, in the order to do it. What Bitport does by itself never lands here, and an approved
 *  migration asks for nothing more. Preparing the domain switch becomes a job once everyone is migrated, not before. */
export function needsYou(v: StatusView, cutover: Cutover | null, id: number): Need[] {
  const { state } = v.headline, page = `/migrations/${id}`, { total, moved } = v.accounts
  if (state === 'approved' || state === 'empty') return []
  const stopped = state === 'attention' ? [{ title: moved ? 'Carry on migrating' : 'Start migrating', to: `${page}?run=full`,
    detail: `Nothing is running, and ${plural(total - moved, 'person is', 'people are')} not finished. Nothing is migrated twice.` }] : []
  const people = v.attention.filter((a) => a.who !== 'Bitport').map((a) => ({ title: a.user, detail: a.note, to: `${page}?tab=${a.tab ?? 'people'}` }))
  const found = (v.check?.left ?? []).filter((l) => l.who === 'Needs you').map((l) => ({ title: l.title, to: `${page}?tab=checks`,
    detail: `${plural(l.items, 'item', 'items')} · ${names(l.accounts)}${l.todo ? `. ${l.todo}` : ''}` }))
  const switching = state === 'all_moved' || !!cutover?.switch
  const before = (cutover?.items ?? []).filter((i) => switching && i.key !== 'parity' && (i.status === 'action' || i.status === 'error'))
    .map((i) => ({ title: i.title, detail: i.detail, to: i.key === 'approval' ? '/report' : page }))
  return [...stopped, ...people, ...found, ...before]
}

/** The one thing to do next, so nobody has to know which page that is on. */
export function nextStep(v: StatusView, needs: Need[], id: number): { label: string; to: string } {
  const { state } = v.headline, page = `/migrations/${id}`
  if (state === 'empty') return { label: 'Start guided setup', to: '/start' }
  if (state === 'approved') return { label: 'Open the final report', to: '/report' }
  if (state === 'attention') return { label: needs[0]?.title ?? 'Carry on migrating', to: `${page}?run=full` }
  if (needs.length) return { label: 'See what needs you', to: needs[0].to }
  if (state !== 'all_moved' || v.running) return { label: 'See how it is going', to: page }
  if (!v.check) return { label: 'Compare both sides', to: `${page}?tab=checks` }
  if (v.stages.some((s) => s.key === 'switch' && s.state !== 'done')) return { label: 'Prepare the domain switch', to: page }
  return { label: 'Read the report and approve', to: '/report' }
}

/** Where a migration stands, in a few words, for a list of them. */
export function rowState(m: MigrationRow): { word: string; tone: 'success' | 'primary' | 'warning' | 'default' } {
  const p = m.progress, left = p.users - p.done
  if (m.running) return { word: m.jobs.some((j) => /^(migrate|delta|dms|mirror)/.test(j)) ? 'Migrating now' : 'Checking now', tone: 'primary' }
  if (m.approvedAt) return { word: 'Finished', tone: 'success' }
  if (p.wakeAt && left > 0) return { word: `Paused, carries on ${spokenTime(p.wakeAt)}`, tone: 'default' }
  if (!p.items && !p.done) return { word: 'Not started', tone: 'default' }
  return left > 0 ? { word: `Stopped, ${plural(left, 'person', 'people')} left`, tone: 'warning' } : { word: 'Everyone is migrated', tone: 'success' }
}
