import type { Readiness } from '@/api/controlPlane'
import { SERVICE_WORDS } from './formatters'

export interface Answer { word: string; tone: 'success' | 'warning' | 'error' | 'default'; detail: string }

/** Whether Bitport still gets in, from what Google answered: which parts work, or why none does. */
export function answerOf(r: Readiness): Answer {
  const people = r.checks.find((c) => c.name === 'sign-ins')
  if (people) return { word: people.ok ? 'Each person signs in' : 'Nobody has signed in', tone: 'default', detail: people.detail }
  const parts = r.checks.filter((c) => c.name.startsWith('service: '))
  const name = (c: { name: string }) => { const s = c.name.slice(9); return SERVICE_WORDS[s.toLowerCase()] ?? (s === 'Directory' ? 'People list' : s) }
  const out = parts.filter((c) => !c.ok)
  if (parts.length && !out.length) return { word: 'Works', tone: 'success', detail: '' }
  if (out.length < parts.length) return { word: `Works, except: ${out.map(name).join(', ')}`, tone: 'warning', detail: out[0].detail }
  const no = r.checks.find((c) => c.ok === false && /^(configured|key|delegation|service: )/.test(c.name))
  return no ? { word: 'Does not work any more', tone: 'error', detail: no.detail }
    : { word: 'Could not be checked', tone: 'default', detail: r.checks.find((c) => c.ok === null)?.detail ?? '' }
}
