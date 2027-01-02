// Extends expect() with the DOM matchers (toBeInTheDocument, etc.) and
// unmounts React trees between tests so one test's render can never be
// found by the next one's query.
import '@testing-library/jest-dom/vitest'
import { cleanup, configure } from '@testing-library/react'
import { afterEach } from 'vitest'

// findBy*/waitFor give up after 1 s by default. A full parallel run renders MUI pages several at a time, and a page
// that takes 1.2 s there failed a test that passes alone in 200 ms (OneToOne, Jobs). The wait ends the moment the
// text appears, so a longer ceiling costs a passing test nothing.
configure({ asyncUtilTimeout: 5000 })

// sessionStorage too: the Setup Wizard keeps its place there across a reload.
afterEach(() => { cleanup(); sessionStorage.clear() })

// jsdom has no layout engine, so it never implemented ResizeObserver --
// recharts' ResponsiveContainer uses one to size a chart to its parent,
// and without this every test that renders one throws "ResizeObserver is
// not defined" before the component under test is even reached. A stub
// that reports nothing is correct here: no test in this suite asserts on
// a chart's pixel dimensions, only on the data and labels it renders.
class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
globalThis.ResizeObserver = ResizeObserverStub
