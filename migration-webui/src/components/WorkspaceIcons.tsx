import {
  AccountTreeOutlined, AddCircleOutline, AppsOutlined, AssignmentTurnedInOutlined, BarChartOutlined, BuildOutlined, CableOutlined, CloudOffOutlined,
  CompareArrowsOutlined, DnsOutlined, ErrorOutline, FactCheckOutlined, FlagOutlined, GroupOutlined, HelpOutline, HistoryOutlined,
  HomeOutlined, ManageAccountsOutlined, PlayCircleOutline, RocketLaunchOutlined, ScienceOutlined, SettingsOutlined, SpeedOutlined,
  SummarizeOutlined, SwapHorizOutlined, SyncOutlined, TerminalOutlined, TimelineOutlined, TuneOutlined, WidgetsOutlined,
} from '@mui/icons-material'
import type { SvgIconComponent } from '@mui/icons-material'

/** One picture per tool, used by the menu, the search and All tools, so a tool looks the same wherever it is found. */
const icons: Record<string, SvgIconComponent> = {
  '?new=1': AddCircleOutline,
  '/overview': HomeOutlined, '/tools': AppsOutlined, '/start': FlagOutlined, '/wizard': CableOutlined, '/migrations': SwapHorizOutlined,
  '/jobs': PlayCircleOutline, '/mirror': SyncOutlined, '/users': GroupOutlined, '/verification': FactCheckOutlined,
  '/one-to-one': CompareArrowsOutlined, '/tally': BarChartOutlined, '/errors': ErrorOutline, '/error-resolution': BuildOutlined,
  '/benchmarks': SpeedOutlined, '/metrics': TimelineOutlined, '/activity': TimelineOutlined, '/status': BarChartOutlined,
  '/history': HistoryOutlined, '/report': SummarizeOutlined, '/scope': TuneOutlined, '/settings': SettingsOutlined, '/help': HelpOutline,
  '/map': AccountTreeOutlined, '/deploy': RocketLaunchOutlined, '/nodes': DnsOutlined, '/logs': TerminalOutlined,
  '/gcp-teardown': CloudOffOutlined, '/approvals': AssignmentTurnedInOutlined, '/admin/accounts': ManageAccountsOutlined,
  '/seed-wizard': ScienceOutlined,
}
export const ToolIcon = ({ path, size = 21 }: { path: string; size?: number }) => {
  const Icon = icons[path] || WidgetsOutlined
  return <Icon aria-hidden sx={{ fontSize: size }} />
}
