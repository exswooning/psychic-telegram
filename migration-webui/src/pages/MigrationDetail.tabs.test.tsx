import { describe, expect, it } from 'vitest'
import src from './MigrationDetail.tsx?raw'
/** Every panel of the migration page sits on exactly one tab: one left outside would show on every one, one nested would vanish. */
describe('migration page tabs', () => {
  it('opens and closes each part before the next, and every panel is inside one', () => {
    const body = src.slice(src.indexOf('  return (\n    <Box sx={{ p: 3 }}>'))
    let open = false, loose: string[] = []
    for (const line of body.slice(0, body.indexOf('<ReasonCodeDialog')).split('\n')) {
      if (line.includes('<Part ')) { expect(open, line).toBe(false); open = true }
      if (line.includes('</Part>')) { expect(open, line).toBe(true); open = false }
      const panel = line.match(/<(\w+(?:Panel|Card|Runs|Reports|Checklist|Schedule|Link|Summary|Verification|Metrics|Progress))\b/)
      if (panel && !open && panel[1] !== 'CircularProgress') loose = [...loose, panel[1]]
    }
    expect(open).toBe(false)
    expect(loose).toEqual([])
  })
})
