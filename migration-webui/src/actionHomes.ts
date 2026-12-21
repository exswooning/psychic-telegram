/**
 * Which page renders which action, and a catch-all for everything else.
 *
 * The lists on each page were hardcoded, so an action added to the backend
 * appeared nowhere until someone remembered to name it here too. Audited
 * live: 43 actions offered, 27 with a visible label, 16 reachable only by
 * typing a URL or using the legacy wizard -- including five wired that same
 * afternoon.
 *
 * The reachability test on the Python side did not catch it, because it
 * checks STEP_ACTIONS, which drives the old webui wizard rather than this
 * app. Two lists, one of them silently authoritative.
 *
 * So the fix is not a longer list. `unclaimed()` returns every action no
 * page has spoken for, and Maintenance renders those -- a new action shows
 * up somewhere by default, and the worst case is that it appears in a
 * slightly odd place rather than nowhere at all.
 */

/** Actions Verification renders: the read-only "is this right?" family. */
export const VERIFICATION_KEYS = [
  'cutover_readiness', 'reconnect_sheet', 'reconnect_notices',
  'third_party_scan', 'third_party_compare', 'console_apps',
  'remove_tenant_setup_dry',
  'verify', 'acl_audit', 'verify_ledger', 'ui_check',
  'verify_scopes_source', 'verify_scopes_target',
  'external_shares', 'external_shares_notify',
  'check_seed_accounts', 'check_seed_scopes',
  'link_check', 'contract_probe',
]

/** Actions Maintenance renders explicitly, in a deliberate order. */
export const MAINTENANCE_KEYS = [
  'backup_now', 'backup_list',
  'audit_prune_dry', 'audit_prune',
  'resolve_dry', 'resolve',
  'repair_modified_times_dry', 'repair_modified_times', 'backfill_drive',
  'restore_direct_grants',
  'calendar_links_dry', 'calendar_links',
  'link_dupes_dry', 'link_dupes',
  'undo_dry', 'undo', 'move_back_dry', 'move_back',
  'acl_reconcile_dry', 'acl_reconcile', 'acl_repair_dry', 'acl_repair', 'syncacls',
]

/** Keys other pages own, so the catch-all does not duplicate them. */
export const CLAIMED_ELSEWHERE = [
  // Services
  'shared_drives_inventory', 'shared_drives_migrate', 'staging_drives_cleanup',
  'sso_inventory', 'sso_migrate', 'reconcile', 'dms_import',
  'groups_inventory', 'groups_migrate_dry', 'groups_migrate',
  'configuration_check', 'configuration_apply_groups',
  // Mission Control / Wizard / Scope / Identities
  //
  // NOT 'migrate'. Mission Control's button launches through api_server,
  // which never reads _RUN_STATE -- so it cannot honour the mail transport,
  // and a split-mode run started from it silently migrates all mail with no
  // rewriting. webui's own `migrate` action is the one that reads those
  // toggles, and claiming the key here left it with no control at all: the
  // product could run a split DELTA and not a split MIGRATION.
  'scope', 'export_scope', 'separate_credentials',
  'init_db', 'init_db_auto', 'phased_migrate', 'phased_count_only',
  'ab_transfer', 'regression',
]

// Audited live after this list was written, and three of its entries were
// wrong in the way that matters most: claiming a key here removes it from
// unclaimed(), so a mistake hides the action rather than duplicating it.
//
//   reconcile, reset_drive_ledger   not ACTIONS keys at all -- stale names
//   inventory                       a real action, claimed by nobody, and
//                                   therefore rendered nowhere
//   report                          appeared "visible" only because the
//                                   audit matched the label substring
//                                   "Report" in unrelated page text
//
// Which is why the check that guards this now looks for JobRunner's own
// data-testid rather than reading labels out of body text.

/**
 * Every action with no home. Rendered by Maintenance under "Everything else",
 * so a capability can never again exist on the server and nowhere on screen.
 */
export function unclaimed(keys: string[]): string[] {
  const spoken = new Set([
    ...VERIFICATION_KEYS, ...MAINTENANCE_KEYS, ...CLAIMED_ELSEWHERE,
  ])
  return keys.filter((k) => !spoken.has(k)).sort()
}
