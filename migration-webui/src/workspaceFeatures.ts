export type FeatureGroup = 'Start' | 'Move' | 'Review' | 'Manage'
export interface WorkspaceFeature { path: string; label: string; description: string; group: FeatureGroup; operator?: boolean; seed?: boolean
  /** Words people type for it that are not on it. */
  also?: string }
/** Each destination renders its existing, fully connected page. No duplicate job engine. */
export const workspaceFeatures: WorkspaceFeature[] = [
  { path: '/tools', label: 'All tools', description: 'Find every tool available to your account.', group: 'Manage' },
  { path: '/overview', label: 'Home', description: 'Your migration at a glance and the next thing to do.', group: 'Start', also: 'dashboard progress how far time left' },
  { path: '/start', label: 'Get started', description: 'Guided setup for the migration you are on: one question, then only the steps you need.', group: 'Start', also: 'new client begin connect admin' },
  { path: '/wizard', label: 'Setup Wizard', description: 'Detailed setup: connect each Workspace, its access and permissions, make the accounts and match every identity.', group: 'Start' },
  { path: '/migrations', label: 'Migrations', description: 'Every migration and how far it is, its people and reports, and other services (mail, calendars, sharing, Chat).', group: 'Move', also: 'past previous old finished clients history access stop pause carry on continue resume start new client switch domain workspace' },
  { path: '/jobs', label: 'Jobs', description: 'Start, queue, resume and stop work. Drive transfer methods and hybrid email.', group: 'Move' },
  { path: '/mirror', label: 'Mirror', description: 'Keep the new Workspace in step with the old one until the domain handover (sync and deltas).', group: 'Move' },
  { path: '/users', label: 'People', description: 'Find a person and see what was migrated for them, service by service.', group: 'Review', also: 'user mailbox account employee missing' },
  { path: '/verification', label: 'Checks', description: 'Compare the old and new Workspace, fully or by sample (verification), and repair what differs.', group: 'Review' },
  { path: '/one-to-one', label: 'One-to-one', description: 'Compare one person item by item, with the evidence, and settle each difference.', group: 'Review' },
  { path: '/tally', label: 'Tally', description: 'Count what is on each side and see where the numbers differ.', group: 'Review' },
  { path: '/errors', label: 'Problems', description: 'Failures: what went wrong, what is being tried again and what still needs a repair.', group: 'Review' },
  { path: '/error-resolution', label: 'Error resolution', description: 'Job errors grouped by cause, with the fix and the check that proved it.', group: 'Review' },
  { path: '/benchmarks', label: 'Benchmarks', description: 'Which transfer and mail method is fastest and still ends one to one, with live progress and time left.', group: 'Review' },
  { path: '/metrics', label: 'Metrics', description: 'How fast it is going, and how close to Google\'s limits.', group: 'Review' },
  { path: '/activity', label: 'Activity', description: 'What is happening now, item by item.', group: 'Review' },
  { path: '/status', label: 'Status', description: 'Where the migration stands: progress, what is under way, what needs a second pass.', group: 'Review' },
  { path: '/history', label: 'History', description: 'Every run for every client, past and present, and how it ended.', group: 'Review', also: 'previous past old earlier runs log when clients' },
  { path: '/report', label: 'Final Report', description: 'Totals, checks and a report to share when it is finished.', group: 'Review', also: 'approve finish done close' },
  { path: '/scope', label: 'Scope', description: 'What Bitport can migrate, what it covers and what it can\'t.', group: 'Review', operator: true },
  { path: '/settings', label: 'Settings', description: 'Defaults, performance, connections and preferences.', group: 'Manage', also: 'dark light simple full view' },
  { path: '/help', label: 'Help', description: 'Guides, and help with the migration you are on.', group: 'Manage', also: 'how question guide password forgot stop start domain support' },
  { path: '/map', label: 'User map', description: 'Match each person on the old Workspace to their account on the new one, by hand.', group: 'Start', operator: true },
  { path: '/deploy', label: 'Deploy', description: 'Install Bitport on another machine.', group: 'Manage', operator: true },
  { path: '/nodes', label: 'Nodes', description: 'Add and manage the machines that share the work.', group: 'Manage', operator: true },
  { path: '/logs', label: 'Logs', description: 'Job output and server logs.', group: 'Manage', operator: true },
  { path: '/gcp-teardown', label: 'GCP Teardown', description: 'What Bitport has set up in each client\'s Google Cloud, and removing it when a migration is finished.', group: 'Manage', operator: true, also: 'infrastructure infra access project key permission delete remove old clients' },
  { path: '/approvals', label: 'Approvals', description: 'Approve or disapprove the consent checklists operators send before a migration.', group: 'Manage', operator: true, also: 'supervisor waiting' },
  { path: '/admin/accounts', label: 'Accounts (admin)', description: 'Bitport accounts, permissions and subscriptions.', group: 'Manage', operator: true, also: 'login password user supervisor' },
  { path: '/seed-wizard', label: 'Seed Wizard', description: 'Create made-up data in a sandbox for trial migrations.', group: 'Start', seed: true },
]
export const availableFeatures = (operator: boolean, seed: boolean) => workspaceFeatures.filter(f => (!f.operator || operator) && (!f.seed || seed))
export const findFeatures = (query: string, operator: boolean, seed: boolean) => {
  const words = query.toLowerCase().trim().split(/\s+/)
  return availableFeatures(operator, seed).filter(f => words.every(w => `${f.label} ${f.description} ${f.group} ${f.also ?? ''}`.toLowerCase().includes(w)))
}
