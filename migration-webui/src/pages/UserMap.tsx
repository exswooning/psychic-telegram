import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Alert, Box, Button, Chip, Stack, TextField, Typography, useTheme } from '@mui/material'
import { useNavigate } from 'react-router-dom'
import { fetchIdentityMap, fetchMe, IdentityPair, migrationOf, saveIdentityMap } from '@/api/controlPlane'
import { useViewedAccount } from '@/hooks/useViewedAccount'

/** Who goes where, drawn as wires in the style of a node editor: drag from a person on the old
 *  Workspace to an account on the new one. Amber wires are unsaved; click a wire and press Delete
 *  (or right-click a socket) to take someone out of the map. */

type Pt = { x: number; y: number }
const SOCKET = 14

const wirePath = (a: Pt, b: Pt) => {
  const dx = Math.max(60, Math.abs(b.x - a.x) / 2)
  return `M ${a.x} ${a.y} C ${a.x + dx} ${a.y}, ${b.x - dx} ${b.y}, ${b.x} ${b.y}`
}
const split = (email: string) => { const [u, d] = email.split('@'); return { u, d: d ? `@${d}` : '' } }

const Node: React.FC<{
  email: string; side: 'source' | 'target'; badge?: string; count?: number
  onSocketDown?: (e: React.PointerEvent) => void; onSocketContext?: (e: React.MouseEvent) => void
  socketRef: (el: HTMLDivElement | null) => void; hot?: boolean
}> = ({ email, side, badge, count, onSocketDown, onSocketContext, socketRef, hot }) => {
  const theme = useTheme()
  const dark = theme.palette.mode === 'dark'
  const head = side === 'source' ? (dark ? '#8a4b1f' : '#e8a36b') : (dark ? '#1f5a7a' : '#7cb8d8')
  const { u, d } = split(email)
  return (
    <Box data-target={side === 'target' ? email : undefined} data-testid={`${side}-${email}`}
      sx={{ position: 'relative', width: 210, borderRadius: 1.5, overflow: 'visible', mb: 1.25,
            bgcolor: dark ? '#303030' : '#fafafa', border: '1px solid', borderColor: hot ? 'warning.main' : (dark ? '#1a1a1a' : '#cfcfcf'),
            boxShadow: hot ? `0 0 0 2px ${theme.palette.warning.main}` : (dark ? '0 2px 6px #0008' : '0 1px 3px #0002') }}>
      <Box sx={{ bgcolor: head, px: 1.25, py: 0.5, borderRadius: '6px 6px 0 0', display: 'flex', alignItems: 'center', gap: 1 }}>
        <Typography variant="body2" sx={{ fontWeight: 700, color: dark ? '#fff' : '#111', flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{u}</Typography>
        {count ? <Chip size="small" label={count} sx={{ height: 18, fontSize: 11 }} /> : null}
      </Box>
      <Box sx={{ px: 1.25, py: 0.5, display: 'flex', alignItems: 'center', gap: 1 }}>
        <Typography variant="caption" color="text.secondary" sx={{ flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{d}</Typography>
        {badge && <Typography variant="caption" color="text.disabled">{badge.toLowerCase()}</Typography>}
      </Box>
      <Box ref={socketRef} onPointerDown={onSocketDown} onContextMenu={onSocketContext}
        aria-label={side === 'source' ? `drag a wire from ${email}` : `socket of ${email}`}
        sx={{ position: 'absolute', top: 12, [side === 'source' ? 'right' : 'left']: -SOCKET / 2 - 1,
              width: SOCKET, height: SOCKET, borderRadius: '50%', border: '2px solid', borderColor: dark ? '#111' : '#555',
              bgcolor: side === 'source' ? '#e0a040' : '#5aa0d0', cursor: side === 'source' ? 'crosshair' : 'default', touchAction: 'none' }} />
    </Box>
  )
}

const UserMap: React.FC = () => {
  const navigate = useNavigate()
  const theme = useTheme()
  const viewed = useViewedAccount()
  const [own, setOwn] = useState<number>()
  useEffect(() => { if (viewed === undefined) fetchMe().then((m) => setOwn(migrationOf(m))).catch(() => {}) }, [viewed])
  const aid = viewed ?? own

  const [rows, setRows] = useState<IdentityPair[] | null>(null)
  const [wires, setWires] = useState<Record<string, string>>({})
  const [extra, setExtra] = useState<string[]>([])
  const [newTarget, setNewTarget] = useState('')
  const [filter, setFilter] = useState('')
  const [selected, setSelected] = useState<string | null>(null)
  const [drag, setDrag] = useState<{ source: string; at: Pt } | null>(null)
  const [hot, setHot] = useState<string | null>(null)
  const [reason, setReason] = useState('hand-mapped on the User map')
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(() => {
    if (!aid) return
    fetchIdentityMap(aid).then((r) => {
      setRows(r.rows)
      setWires(Object.fromEntries(r.rows.map((x) => [x.source_email, x.target_email])))
      setExtra([])
    }).catch((e) => { setRows([]); setMsg({ ok: false, text: e instanceof Error ? e.message : String(e) }) })
  }, [aid])
  useEffect(load, [load])

  const original = useMemo(() => Object.fromEntries((rows ?? []).map((x) => [x.source_email, x.target_email])), [rows])
  const status = useMemo(() => Object.fromEntries((rows ?? []).map((x) => [x.source_email, x.status])), [rows])
  const sources = useMemo(() => (rows ?? []).map((x) => x.source_email), [rows])
  const targets = useMemo(() => [...new Set([...Object.values(original), ...Object.values(wires), ...extra].filter(Boolean))].sort(), [original, wires, extra])
  const f = filter.trim().toLowerCase()
  const shownSources = sources.filter((s) => !f || s.includes(f) || (wires[s] || '').includes(f))
  const shownTargets = targets.filter((t) => !f || t.includes(f) || shownSources.some((s) => wires[s] === t))
  const changes = sources.filter((s) => (wires[s] || '') !== (original[s] || ''))
  const fanIn = useMemo(() => { const c: Record<string, number> = {}; Object.values(wires).forEach((t) => { if (t) c[t] = (c[t] || 0) + 1 }); return c }, [wires])

  // Socket positions, relative to the canvas, read from the DOM after each layout.
  const canvas = useRef<HTMLDivElement>(null)
  const sockets = useRef<Record<string, HTMLDivElement | null>>({})
  const [pos, setPos] = useState<Record<string, Pt>>({})
  const measure = useCallback(() => {
    const c = canvas.current
    if (!c) return
    const o = c.getBoundingClientRect()
    const next: Record<string, Pt> = {}
    Object.entries(sockets.current).forEach(([k, el]) => {
      if (!el) return
      const r = el.getBoundingClientRect()
      next[k] = { x: r.left - o.left + r.width / 2, y: r.top - o.top + r.height / 2 }
    })
    setPos(next)
  }, [])
  useLayoutEffect(measure, [measure, rows, filter, extra, wires])
  useEffect(() => {
    const c = canvas.current
    if (!c || typeof ResizeObserver === 'undefined') return undefined
    const ro = new ResizeObserver(measure); ro.observe(c); return () => ro.disconnect()
  }, [measure])

  // Dragging a wire: follow the pointer; drop on a target node to connect.
  useEffect(() => {
    if (!drag) return undefined
    const at = (e: PointerEvent): Pt => { const o = canvas.current!.getBoundingClientRect(); return { x: e.clientX - o.left, y: e.clientY - o.top } }
    const over = (e: PointerEvent) => (document.elementFromPoint(e.clientX, e.clientY) as HTMLElement | null)?.closest('[data-target]')?.getAttribute('data-target') ?? null
    const move = (e: PointerEvent) => { setDrag((d) => (d ? { ...d, at: at(e) } : d)); setHot(over(e)) }
    const up = (e: PointerEvent) => {
      const t = over(e)
      if (t) setWires((w) => ({ ...w, [drag.source]: t }))
      setDrag(null); setHot(null)
    }
    window.addEventListener('pointermove', move); window.addEventListener('pointerup', up)
    return () => { window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up) }
  }, [drag])

  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (!selected || !['Delete', 'Backspace'].includes(e.key) || (e.target as HTMLElement)?.tagName === 'INPUT') return
      setWires((w) => ({ ...w, [selected]: '' })); setSelected(null)
    }
    window.addEventListener('keydown', key); return () => window.removeEventListener('keydown', key)
  }, [selected])

  const save = async () => {
    setBusy(true); setMsg(null)
    try {
      const r = await saveIdentityMap(reason, changes.map((s) => ({ source: s, target: wires[s] || '' })), aid)
      setMsg({ ok: r.ok, text: r.detail })
      if (r.ok) load()
    } catch (e) { setMsg({ ok: false, text: e instanceof Error ? e.message : String(e) }) } finally { setBusy(false) }
  }

  const dark = theme.palette.mode === 'dark'
  if (!aid || rows === null) return <Box sx={{ p: 3 }}><Typography color="text.secondary">Loading…</Typography></Box>

  return (
    <Box sx={{ p: { xs: 2, sm: 3 } }}>
      <Typography variant="h4" component="h1" sx={{ fontWeight: 700, mb: 0.5 }}>User map</Typography>
      <Typography color="text.secondary" sx={{ mb: 2 }}>
        Drag from a person on the old Workspace (left) to their account on the new one (right). Amber wires are not saved yet.
        Click a wire and press Delete, or right-click a person's socket, to leave them out.
      </Typography>
      {msg && <Alert severity={msg.ok ? 'success' : 'error'} sx={{ mb: 2 }} onClose={() => setMsg(null)}>{msg.text}</Alert>}
      {sources.length === 0 ? (
        <Alert severity="info" action={<Button size="small" onClick={() => navigate(`/wizard?account=${aid}`)}>Open Setup Wizard</Button>}>
          No one is mapped yet. Build the identity map in the Setup Wizard first, then adjust it here.
        </Alert>
      ) : (
        <>
          <Stack direction={{ xs: 'column', md: 'row' }} spacing={1.5} sx={{ mb: 1.5 }} alignItems={{ md: 'center' }}>
            <TextField size="small" label="Find a person" value={filter} onChange={(e) => setFilter(e.target.value)} sx={{ minWidth: 240 }} />
            <TextField size="small" label="Add an account on the new Workspace" value={newTarget} onChange={(e) => setNewTarget(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter' && newTarget.includes('@')) { setExtra((x) => [...x, newTarget.trim().toLowerCase()]); setNewTarget('') } }}
              sx={{ minWidth: 300 }} helperText="Enter adds it as a node to wire to" />
            <Box sx={{ flex: 1 }} />
            <Typography variant="body2" color="text.secondary" sx={{ whiteSpace: 'nowrap' }}>{sources.length} people · {Object.values(wires).filter(Boolean).length} wired</Typography>
          </Stack>
          <Box sx={{ position: 'relative', height: '68vh', overflow: 'auto', borderRadius: 2, border: '1px solid', borderColor: 'divider',
                     bgcolor: dark ? '#1d1d1d' : '#ececec',
                     backgroundImage: `radial-gradient(${dark ? '#2e2e2e' : '#d4d4d4'} 1px, transparent 1px)`, backgroundSize: '22px 22px' }}
            onScroll={measure} onClick={() => setSelected(null)} style={{ userSelect: 'none' }}>
            <Box ref={canvas} sx={{ position: 'relative', display: 'flex', justifyContent: 'space-between', gap: '120px', p: 2.5, minWidth: 600 }}>
              <svg style={{ position: 'absolute', inset: 0, width: '100%', height: '100%', overflow: 'visible', pointerEvents: 'none' }}>
                {shownSources.map((s) => {
                  const t = wires[s]; const a = pos[`s:${s}`]; const b = t ? pos[`t:${t}`] : undefined
                  if (!a || !b) return null
                  const changed = t !== original[s]; const sel = selected === s
                  return (
                    <g key={s} style={{ pointerEvents: 'stroke', cursor: 'pointer' }} onClick={(e) => { e.stopPropagation(); setSelected(s) }} data-testid={`wire-${s}`}>
                      <path d={wirePath(a, b)} stroke="transparent" strokeWidth={12} fill="none" />
                      <path d={wirePath(a, b)} fill="none" strokeLinecap="round"
                        stroke={sel ? (dark ? '#fff' : '#000') : changed ? theme.palette.warning.main : (dark ? '#9aa4ad' : '#6b7680')}
                        strokeWidth={sel ? 3.5 : 2.25} strokeDasharray={changed ? '7 5' : undefined} />
                    </g>
                  )
                })}
                {drag && pos[`s:${drag.source}`] && (
                  <path d={wirePath(pos[`s:${drag.source}`], drag.at)} fill="none" stroke={theme.palette.warning.main} strokeWidth={2.5} strokeDasharray="4 4" />
                )}
              </svg>
              <Box>
                <Typography variant="overline" color="text.secondary">Old Workspace</Typography>
                {shownSources.map((s) => (
                  <Node key={s} email={s} side="source" badge={(wires[s] || '') !== (original[s] || '') ? 'changed' : status[s]}
                    socketRef={(el) => { sockets.current[`s:${s}`] = el }}
                    onSocketDown={(e) => { e.preventDefault(); e.stopPropagation(); const o = canvas.current!.getBoundingClientRect(); setDrag({ source: s, at: { x: e.clientX - o.left, y: e.clientY - o.top } }) }}
                    onSocketContext={(e) => { e.preventDefault(); setWires((w) => ({ ...w, [s]: '' })) }} />
                ))}
              </Box>
              <Box>
                <Typography variant="overline" color="text.secondary">New Workspace</Typography>
                {shownTargets.map((t) => (
                  <Node key={t} email={t} side="target" count={fanIn[t] > 1 ? fanIn[t] : undefined} hot={hot === t}
                    socketRef={(el) => { sockets.current[`t:${t}`] = el }} />
                ))}
              </Box>
            </Box>
          </Box>
          <Stack direction={{ xs: 'column', sm: 'row' }} spacing={1.5} sx={{ mt: 2 }} alignItems={{ sm: 'center' }}>
            <TextField size="small" label="Reason (logged)" value={reason} onChange={(e) => setReason(e.target.value)} sx={{ minWidth: 320 }} />
            <Button variant="contained" disabled={!changes.length || busy || reason.trim().length < 3} onClick={save} data-testid="save-map">
              {changes.length ? `Save ${changes.length} change${changes.length > 1 ? 's' : ''}` : 'No changes'}
            </Button>
            <Button disabled={!changes.length || busy} onClick={() => { setWires(original); setExtra([]) }}>Discard</Button>
            {changes.some((s) => status[s] === 'DONE' || status[s] === 'RUNNING') && (
              <Typography variant="body2" color="warning.main">A person already moved will be moved again to the new account on the next run.</Typography>
            )}
          </Stack>
        </>
      )}
    </Box>
  )
}

export default UserMap
