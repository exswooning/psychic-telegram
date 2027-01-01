export function formatDuration(ms: number): string {
  const seconds = Math.floor(ms / 1000)
  const minutes = Math.floor(seconds / 60)
  const hours = Math.floor(minutes / 60)
  const days = Math.floor(hours / 24)
  if (days > 0) return `${days}d ${hours % 24}h`
  if (hours > 0) return `${hours}h ${minutes % 60}m`
  return `${minutes}m`
}

/** How often a catch-up can run, in hours; 0 is off. */
export const CATCH_UP_EVERY = [0, 0.5, 1, 2, 4, 8, 12, 24]
export const catchUpWords = (h: number) => h === 0 ? 'Off' : h === 0.5 ? 'Every half hour' : h === 1 ? 'Every hour' : `Every ${h} hours`

/** "less than an hour", "about 3 hours", "about 2 days": an estimate never carries minutes. */
export function roughTime(hours: number): string {
  if (hours < 1) return 'less than an hour'
  const [v, unit] = hours < 36 ? [Math.round(hours), 'hour'] : [Math.round(hours / 24), 'day']
  return `about ${v} ${unit}${v === 1 ? '' : 's'}`
}

export function formatBytes(bytes: number): string {
  if (bytes === 0) return '0 B'
  const k = 1024
  const sizes = ['B', 'KB', 'MB', 'GB', 'TB']
  const i = Math.floor(Math.log(bytes) / Math.log(k))
  return parseFloat((bytes / Math.pow(k, i)).toFixed(1)) + ' ' + sizes[i]
}

export function formatSpeed(bytesPerSec: number): string {
  return formatBytes(bytesPerSec) + '/s'
}

export function formatNumber(num: number): string {
  if (num >= 1000000) return (num / 1000000).toFixed(1) + 'M'
  if (num >= 1000) return (num / 1000).toFixed(1) + 'K'
  return num.toString()
}

export function formatPercentage(value: number): string {
  return `${value.toFixed(1)}%`
}

/** What a person calls each kind of data. */
export const SERVICE_WORDS: Record<string, string> = { drive: 'Files', gmail: 'Email', mailbox: 'Email', gmail_settings: 'Email settings', calendar: 'Calendar',
  contacts: 'Contacts', tasks: 'Tasks', chat: 'Chat', permissions: 'Sharing' }

/** Where a person stands, in the words status_view.py uses, so no two pages name one state differently. */
export function statusLabel(status: string): string {
  const labels: Record<string, string> = {
    not_started: 'Not started',
    waiting: 'Waiting',
    in_progress: 'In progress',
    retrying: 'Retrying',
    completed: 'Migrated',
    failed: 'Not finished',
    needs_attention: 'Needs you',
    paused: 'Paused',
    verified: 'Verified',
    mismatch: 'Mismatch',
    pending: 'Pending',
  }
  return labels[status] || status
}

export function statusColor(status: string): 'default' | 'primary' | 'success' | 'warning' | 'error' {
  const colors: Record<string, 'default' | 'primary' | 'success' | 'warning' | 'error'> = {
    not_started: 'default',
    waiting: 'warning',
    in_progress: 'primary',
    retrying: 'warning',
    completed: 'success',
    failed: 'error',
    needs_attention: 'error',
    paused: 'default',
    verified: 'success',
    mismatch: 'warning',
    pending: 'default',
  }
  return colors[status] || 'default'
}

export function statusIcon(status: string): string {
  const icons: Record<string, string> = {
    not_started: '○',
    waiting: '◔',
    in_progress: '◔',
    retrying: '↻',
    completed: '✓',
    failed: '✗',
    needs_attention: '⚠',
    paused: '⏸',
    verified: '✓',
    mismatch: '⚠',
    pending: '○',
  }
  return icons[status] || '○'
}

/** "17 Nov 2026": for things that happened long enough ago that the year matters and the hour does not. */
export const spokenDay = (iso: string | null | undefined) => {
  const d = new Date(iso ?? NaN)
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' })
}

/** "Today, 8:12 pm", "Yesterday, 2:30 pm", "12 Dec, 9:33 pm": the reader's own time zone, no seconds. */
export const spokenTime = (iso: string | null | undefined, now: Date = new Date()) => {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const time = d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })
  const day = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime()
  const ago = Math.round((day(now) - day(d)) / 86_400_000)
  if (ago === 0) return `Today, ${time}`
  if (ago === -1) return `Tomorrow, ${time}`
  if (ago === 1) return `Yesterday, ${time}`
  const date = d.toLocaleDateString(undefined, { day: 'numeric', month: 'short',
    ...(d.getFullYear() === now.getFullYear() ? {} : { year: 'numeric' }) })
  return `${date}, ${time}`
}
