import type { Cutover, StatusView } from '@/api/controlPlane'

export const n = (v: number) => v.toLocaleString()
export const plural = (v: number, one: string, many: string) => `${n(v)} ${v === 1 ? one : many}`

export interface Need { title: string; detail: string; to: string }
/** Everything waiting for a person, worst first. Differences Bitport repairs by itself never land here. */
export function needsYou(v: StatusView, cutover: Cutover | null, id: number): Need[] {
  const found = (v.check?.left ?? []).filter((l) => l.who === 'Needs you')
    .map((l) => ({ title: l.title, detail: `${plural(l.items, 'item', 'items')} · ${l.accounts.slice(0, 3).join(', ')}${l.accounts.length > 3 ? ` and ${l.accounts.length - 3} more` : ''}`, to: `/migrations/${id}?tab=checks` }))
  const people = v.attention.map((a) => ({ title: a.user, detail: a.note, to: `/migrations/${id}?tab=people` }))
  const before = (cutover?.items ?? []).filter((i) => i.status === 'action' || i.status === 'error')
    .map((i) => ({ title: i.title, detail: i.detail, to: `/migrations/${id}` }))
  return [...found, ...people, ...before]
}

/** The one thing to do next, so nobody has to know which tool that is. */
export function nextStep(v: StatusView, needs: number, id: number): { label: string; to: string } {
  if (v.headline.state === 'empty') return { label: 'Start guided setup', to: '/start' }
  if (v.headline.state === 'approved') return { label: 'Open the final report', to: '/report' }
  if (needs) return { label: 'Open the migration', to: `/migrations/${id}?tab=checks` }
  if (v.headline.state === 'all_moved') return { label: 'Prepare the domain switch', to: `/migrations/${id}` }
  return { label: 'Open the migration', to: `/migrations/${id}` }
}
