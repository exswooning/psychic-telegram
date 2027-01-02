import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Alert, Box, Button, Chip, Stack, TextField, Typography, useTheme } from '@mui/material'
import { useNavigate } from 'react-router-dom'
import { fetchIdentityMap, fetchMe, IdentityPair, migrationOf, saveIdentityMap } from '@/api/controlPlane'
import { useViewedAccount } from '@/hooks/useViewedAccount'

/** Who goes where, drawn as wires in the style of a node editor. Each person on the old Workspace has
 *  two sockets: "Drive & rest" (Drive, sharing, calendar, contacts, tasks) and "Mail". Drag either onto
 *  an account on the new Workspace. Amber wires are unsaved; click a wire and press Delete, or
 *  right-click a socket, to undo it (Drive & rest: leave the person out; Mail: mail goes with the rest). */

type Pt = { x: number; y: number }
type Port = 'drive' | 'mail'
type Wire = { target: string; mail: string }        // mail '' = with the rest
const SOCKET = 14
const COLORS = { drive: '#e0a040', mail: '#59b36b' }

const wirePath = (a: Pt, b: Pt) => {
  const dx = Math.max(60, Math.abs(b.x - a.x) / 2)
  return `M ${a.x} ${a.y} C ${a.x + dx} ${a.y}, ${b.x - dx} ${b.y}, ${b.x} ${b.y}`
}
const split = (email: string) => { const [u, d] = email.split('@'); return { u, d: d ? `@${d}` : '' } }

const Socket = React.forwardRef<HTMLDivElement, { side: 'left' | 'right'; color: string; label: string; onPointerDown?: (e: React.PointerEvent) => void; onContextMenu?: (e: React.MouseEvent) => void }>(
  ({ side, color, label, onPointerDown, onContextMenu }, ref) => {
    const dark = useTheme().palette.mode === 'dark'
    return (
      <Box ref={ref} onPointerDown={onPointerDown} onContextMenu={onContextMenu} aria-label={label}
        sx={{ position: 'absolute', top: '50%', transform: 'translateY(-50%)', [side]: -SOCKET / 2 - 1,
              width: SOCKET, height: SOCKET, borderRadius: '50%', border: '2px solid', borderColor: dark ? '#111' : '#555',
              bgcolor: color, cursor: onPointerDown ? 'crosshair' : 'default', touchAction: 'none' }} />
    )
  })
Socket.displayName = 'Socket'

const Card: React.FC<{ email: string; side: 'source' | 'target'; hot?: boolean; count?: number; children: React.ReactNode }> = ({ email, side, hot, count, children }) => {
  const theme = useTheme()
  const dark = theme.palette.mode === 'dark'
  const head = side === 'source' ? (dark ? '#8a4b1f' : '#e8a36b') : (dark ? '#1f5a7a' : '#7cb8d8')
  const { u, d } = split(email)
  return (
    <Box data-target={side === 'target' ? email : undefined} data-testid={`${side}-${email}`}
      sx={{ position: 'relative', width: 210, borderRadius: 1.5, mb: 1.25, bgcolor: dark ? '#303030' : '#fafafa',
            border: '1px solid', borderColor: hot ? 'warning.main' : (dark ? '#1a1a1a' : '#cfcfcf'),
            boxShadow: hot ? `0 0 0 2px ${theme.palette.warning.main}` : (dark ? '0 2px 6px #0008' : '0 1px 3px #0002') }}>
      <Box sx={{ bgcolor: head, px: 1.25, py: 0.5, borderRadius: '6px 6px 0 0', display: 'flex', alignItems: 'center', gap: 1 }}>
        <Typography variant="body2" sx={{ fontWeight: 700, color: dark ? '#fff' : '#111', flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{u}</Typography>
        {count ? <Chip size="small" label={count} sx={{ height: 18, fontSize: 11 }} /> : null}
      </Box>
      <Typography variant="caption" color="text.secondary" component="div" sx={{ px: 1.25, pt: 0.25 }}>{d}</Typography>
      {children}
    </Box>
  )
}

const Row: React.FC<{ label: string; note?: string; children: React.ReactNode }> = ({ label, note, children }) => (
  <Box sx={{ position: 'relative', px: 1.25, py: 0.4, display: 'flex', gap: 1 }}>
    <Typography variant="caption" sx={{ flex: 1 }}>{label}</Typography>
    {note && <Typography variant="caption" color="text.disabled">{note}</Typography>}
    {children}
  </Box>
)

const fromRows = (r: IdentityPair[]): Record<string, Wire> =>
  Object.fromEntries(r.map((x) => [x.source_email, { target: x.target_email, mail: x.mail_email || '' }]))

const UserMap: React.FC = () => {
  const navigate = useNavigate()
  const theme = useTheme()
  const viewed = useViewedAccount()
  const [own, setOwn] = useState<number>()
  useEffect(() => { if (viewed === undefined) fetchMe().then((m) => setOwn(migrationOf(m))).catch(() => {}) }, [viewed])
  const aid = viewed ?? own

  const [rows, setRows] = useState<IdentityPair[] | null>(null)
  const [wires, setWires] = useState<Record<string, Wire>>({})
  const [extra, setExtra] = useState<string[]>([])
  const [newTarget, setNewTarget] = useState('')
  const [filter, setFilter] = useState('')
  const [selected, setSelected] = useState<string | null>(null)      // `${source}|${port}`
  const [drag, setDrag] = useState<{ source: string; port: Port; at: Pt } | null>(null)
  const [hot, setHot] = useState<string | null>(null)
  const [reason, setReason] = useState('hand-mapped on the User map')
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(() => {
    if (!aid) return
    fetchIdentityMap(aid).then((r) => { setRows(r.rows); setWires(fromRows(r.rows)); setExtra([]) })
      .catch((e) => { setRows([]); setMsg({ ok: false, text: e instanceof Error ? e.message : String(e) }) })
  }, [aid])
  useEffect(load, [load])

  const original = useMemo(() => fromRows(rows ?? []), [rows])
  const status = useMemo(() => Object.fromEntries((rows ?? []).map((x) => [x.source_email, x.status])), [rows])
  const sources = useMemo(() => (rows ?? []).map((x) => x.source_email), [rows])
  const w = (s: string): Wire => wires[s] ?? { target: '', mail: '' }
  const mailTo = (s: string) => w(s).mail || w(s).target
  const targets = useMemo(() => [...new Set([
    ...Object.values(original).flatMap((x) => [x.target, x.mail]), ...Object.values(wires).flatMap((x) => [x.target, x.mail]), ...extra,
  ].filter(Boolean))].sort(), [original, wires, extra])
  const f = filter.trim().toLowerCase()
  const shownSources = sources.filter((s) => !f || s.includes(f) || w(s).target.includes(f) || w(s).mail.includes(f))
  const shownTargets = targets.filter((t) => !f || t.includes(f) || shownSources.some((s) => w(s).target === t || w(s).mail === t))
  const same = (a?: Wire, b?: Wire) => (a?.target || '') === (b?.target || '') && ((a?.target && a?.mail) || '') === ((b?.target && b?.mail) || '')
  const changes = sources.filter((s) => !same(wires[s], original[s]))
  const out = sources.filter((s) => !original[s]?.target).length
  const fanIn = useMemo(() => {
    const c: Record<string, Set<string>> = {}
    Object.entries(wires).forEach(([s, x]) => [x.target, x.mail || x.target].forEach((t) => { if (t) (c[t] ||= new Set()).add(s) }))
    return Object.fromEntries(Object.entries(c).map(([t, v]) => [t, v.size]))
  }, [wires])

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

  const connect = useCallback((s: string, port: Port, t: string) => setWires((all) => {
    const cur = all[s] ?? { target: '', mail: '' }
    if (port === 'drive') return { ...all, [s]: { target: t, mail: cur.mail === t ? '' : cur.mail } }
    if (!cur.target) return { ...all, [s]: { target: t, mail: '' } }           // mail alone: the person goes there too
    return { ...all, [s]: { ...cur, mail: t === cur.target ? '' : t } }
  }), [])
  const cut = useCallback((s: string, port: Port) => setWires((all) => ({
    ...all, [s]: port === 'drive' ? { target: '', mail: '' } : { ...(all[s] ?? { target: '', mail: '' }), mail: '' },
  })), [])

  // Dragging a wire: follow the pointer; drop on a target node to connect.
  useEffect(() => {
    if (!drag) return undefined
    const at = (e: PointerEvent): Pt => { const o = canvas.current!.getBoundingClientRect(); return { x: e.clientX - o.left, y: e.clientY - o.top } }
    const over = (e: PointerEvent) => (document.elementFromPoint(e.clientX, e.clientY) as HTMLElement | null)?.closest('[data-target]')?.getAttribute('data-target') ?? null
    const move = (e: PointerEvent) => { setDrag((d) => (d ? { ...d, at: at(e) } : d)); setHot(over(e)) }
    const up = (e: PointerEvent) => { const t = over(e); if (t) connect(drag.source, drag.port, t); setDrag(null); setHot(null) }
    window.addEventListener('pointermove', move); window.addEventListener('pointerup', up)
    return () => { window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up) }
  }, [drag, connect])

  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (!selected || !['Delete', 'Backspace'].includes(e.key) || (e.target as HTMLElement)?.tagName === 'INPUT') return
      const [s, port] = selected.split('|') as [string, Port]
      cut(s, port); setSelected(null)
    }
    window.addEventListener('keydown', key); return () => window.removeEventListener('keydown', key)
  }, [selected, cut])

  const save = async () => {
    setBusy(true); setMsg(null)
    try {
      const r = await saveIdentityMap(reason, changes.map((s) => ({ source: s, target: w(s).target, mail: w(s).target ? w(s).mail : '' })), aid)
      setMsg({ ok: r.ok, text: r.detail })
      if (r.ok) load()
    } catch (e) { setMsg({ ok: false, text: e instanceof Error ? e.message : String(e) }) } finally { setBusy(false) }
  }

  const startDrag = (s: string, port: Port) => (e: React.PointerEvent) => {
    e.preventDefault(); e.stopPropagation()
    const o = canvas.current!.getBoundingClientRect()
    setDrag({ source: s, port, at: { x: e.clientX - o.left, y: e.clientY - o.top } })
  }

  const dark = theme.palette.mode === 'dark'
  if (!aid || rows === null) return <Box sx={{ p: 3 }}><Typography color="text.secondary">Loading…</Typography></Box>

  const wireEls = shownSources.flatMap((s) => (['drive', 'mail'] as Port[]).map((port) => {
    const t = port === 'drive' ? w(s).target : mailTo(s)
    const a = pos[`${port}:${s}`]; const b = t ? pos[`t:${t}`] : undefined
    if (!a || !b) return null
    const was = port === 'drive' ? original[s]?.target : (original[s]?.mail || original[s]?.target)
    const changed = (t || '') !== (was || ''); const key = `${s}|${port}`; const sel = selected === key
    const follows = port === 'mail' && !w(s).mail
    return (
      <g key={key} style={{ pointerEvents: 'stroke', cursor: 'pointer' }} onClick={(e) => { e.stopPropagation(); setSelected(key) }} data-testid={`wire-${key}`}>
        <path d={wirePath(a, b)} stroke="transparent" strokeWidth={12} fill="none" />
        <path d={wirePath(a, b)} fill="none" strokeLinecap="round"
          stroke={sel ? (dark ? '#fff' : '#000') : changed ? theme.palette.warning.main : COLORS[port]}
          strokeOpacity={follows && !changed && !sel ? 0.45 : 0.95}
          strokeWidth={sel ? 3.5 : 2.25} strokeDasharray={changed ? '7 5' : undefined} />
      </g>
    )
  }))

  return (
    <Box sx={{ p: { xs: 2, sm: 3 } }}>
      <Typography variant="h4" component="h1" sx={{ fontWeight: 700, mb: 0.5 }}>User map</Typography>
      <Typography color="text.secondary" sx={{ mb: 2 }}>
        Drag a person's <b style={{ color: COLORS.drive }}>Drive &amp; rest</b> socket or <b style={{ color: COLORS.mail }}>Mail</b> socket
        onto an account on the new Workspace: mail can go to a different account from everything else. Amber wires are not
        saved yet. Click a wire and press Delete, or right-click a socket, to undo it. Someone without a wire is not migrated.
      </Typography>
      {msg && <Alert severity={msg.ok ? 'success' : 'error'} sx={{ mb: 2 }} onClose={() => setMsg(null)}>{msg.text}</Alert>}
      {sources.length === 0 ? (
        <Alert severity="info" action={<Button size="small" onClick={() => navigate(`/start?account=${aid}`)}>Get started</Button>}>
          Nobody is on it yet. Get started makes the list once both Workspaces are connected; then adjust it here.
        </Alert>
      ) : (
        <>
          <Stack direction={{ xs: 'column', md: 'row' }} spacing={1.5} sx={{ mb: 1.5 }} alignItems={{ md: 'center' }}>
            <TextField size="small" label="Find a person" value={filter} onChange={(e) => setFilter(e.target.value)} sx={{ minWidth: 220 }} />
            <TextField size="small" label="Add an account on the new Workspace" value={newTarget} onChange={(e) => setNewTarget(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter' && newTarget.includes('@')) { setExtra((x) => [...x, newTarget.trim().toLowerCase()]); setNewTarget('') } }}
              sx={{ minWidth: 280 }} helperText="Enter adds it as a node to wire to" />
            <Box sx={{ flex: 1 }} />
            <Typography variant="body2" color="text.secondary" sx={{ whiteSpace: 'nowrap' }}>
              {sources.length} people · {sources.filter((s) => w(s).mail && w(s).target).length} with mail apart{out ? ` · ${out} not in this migration` : ''}
            </Typography>
          </Stack>
          <Box sx={{ position: 'relative', height: '68vh', overflow: 'auto', borderRadius: 2, border: '1px solid', borderColor: 'divider',
                     bgcolor: dark ? '#1d1d1d' : '#ececec',
                     backgroundImage: `radial-gradient(${dark ? '#2e2e2e' : '#d4d4d4'} 1px, transparent 1px)`, backgroundSize: '22px 22px' }}
            onScroll={measure} onClick={() => setSelected(null)} style={{ userSelect: 'none' }}>
            <Box ref={canvas} sx={{ position: 'relative', display: 'flex', justifyContent: 'space-between', gap: '120px', p: 2.5, minWidth: 600 }}>
              <svg style={{ position: 'absolute', inset: 0, width: '100%', height: '100%', overflow: 'visible', pointerEvents: 'none' }}>
                {wireEls}
                {drag && pos[`${drag.port}:${drag.source}`] && (
                  <path d={wirePath(pos[`${drag.port}:${drag.source}`], drag.at)} fill="none" stroke={COLORS[drag.port]} strokeWidth={2.5} strokeDasharray="4 4" />
                )}
              </svg>
              <Box>
                <Typography variant="overline" color="text.secondary">Old Workspace</Typography>
                {shownSources.map((s) => (
                  <Card key={s} email={s} side="source">
                    <Row label="Drive & rest" note={w(s).target !== (original[s]?.target || '') ? 'changed' : status[s]?.toLowerCase()}>
                      <Socket side="right" color={COLORS.drive} label={`drag Drive & rest of ${s}`} ref={(el) => { sockets.current[`drive:${s}`] = el }}
                        onPointerDown={startDrag(s, 'drive')} onContextMenu={(e) => { e.preventDefault(); cut(s, 'drive') }} />
                    </Row>
                    <Row label="Mail" note={w(s).mail && w(s).target ? `→ ${split(w(s).mail).u}` : undefined}>
                      <Socket side="right" color={COLORS.mail} label={`drag Mail of ${s}`} ref={(el) => { sockets.current[`mail:${s}`] = el }}
                        onPointerDown={startDrag(s, 'mail')} onContextMenu={(e) => { e.preventDefault(); cut(s, 'mail') }} />
                    </Row>
                  </Card>
                ))}
              </Box>
              <Box>
                <Typography variant="overline" color="text.secondary">New Workspace</Typography>
                {shownTargets.map((t) => (
                  <Card key={t} email={t} side="target" count={fanIn[t] > 1 ? fanIn[t] : undefined} hot={hot === t}>
                    <Box sx={{ position: 'absolute', left: 0, top: 0, bottom: 0 }}>
                      <Socket side="left" color="#5aa0d0" label={`socket of ${t}`} ref={(el) => { sockets.current[`t:${t}`] = el }} />
                    </Box>
                    <Box sx={{ height: 8 }} />
                  </Card>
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
            <Typography variant="body2" color="text.secondary">Someone already migrated cannot be re-pointed until they are undone or reset, unless their new account was deleted.</Typography>
          </Stack>
        </>
      )}
    </Box>
  )
}

export default UserMap
