import { expect, it } from 'vitest'
import type { Readiness, ReadinessCheck } from '@/api/controlPlane'
import { answerOf } from './accessAnswer'

const of = (...checks: [string, boolean | null, string?][]) =>
  answerOf({ checks: checks.map(([name, ok, detail = '']): ReadinessCheck => ({ name, ok, detail })) } as Readiness)

it('says whether Bitport still gets in, and never calls an unknown a yes', () => {
  expect(of(['read-only', false], ['service: Drive', true], ['service: Gmail', true]).word).toBe('Works')
  expect(of(['service: Directory', true], ['service: Drive', false, 'refused (401)'], ['service: Tasks', null]))
    .toEqual({ word: 'Works, except: Files, Tasks', tone: 'warning', detail: 'refused (401)' })
  expect(of(['configured', true], ['read-only', false, 'can write'], ['delegation', false, 'not delegated to this key'], ['service: Drive', false]))
    .toEqual({ word: 'Does not work any more', tone: 'error', detail: 'not delegated to this key' })
  expect(of(['key', true], ['delegation', null, 'could not ask Google'], ['service: Drive', null]).word).toBe('Could not be checked')
  expect(of(['configured', true], ['sign-ins', true, '3 signed in'])).toEqual({ word: 'Each person signs in', tone: 'default', detail: '3 signed in' })
  expect(of(['sign-ins', true, '3 signed in'], ['service: Drive', false, 'Google Drive is switched off'], ['service: Tasks', null]))
    .toEqual({ word: 'Each person signs in; switched off: Files', tone: 'warning', detail: 'Google Drive is switched off' })
})
