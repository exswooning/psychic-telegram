# The web interface

Live at `/app/` since 28 December 2026. It was built beside the earlier one from 29 October (`VITE_WORKSPACE_UI=1`, served at
`/next/`) and is now what `npm run build` makes; `VITE_WORKSPACE_UI=0` still makes the earlier one (`Layout.tsx` instead of
`WorkspaceShell.tsx`, no Home page). Deploying it and going back: [OPERATIONS.md](OPERATIONS.md), "The web page".

## How it is laid out

- **Short menu:** Home, Migrations, People; below them All tools, Settings, Help. **Full** adds Jobs, Checks, Problems, Activity.
- **Home** (`WorkspaceHome.tsx`): one migration's progress, what needs you, its steps and the next thing to do. A login with no
  migration of its own gets the list of migrations; one that was opened but not set up gets "Carry on with the setup".
- **New migration** (`NewMigrationDialog.tsx`, `?new=1` on any page): names the client and opens a migration of its own, then the
  guided setup, or two Workspaces already set up. It never writes to the client being viewed.
- **A migration's page** has four tabs: Overview, Migrate, People, Checks and problems.
- **All tools** (`workspaceFeatures.ts`): every page with one plain sentence, by role; also the search (Ctrl K / Command K).
- Words: people are told what happens, not how. "Migrated", never "copied" or "moved"; no addresses or internals on Home and Status.

## Which client a page is about

One rule (`src/api/migration.ts`): each tab is on one migration, and the address decides which (`/migrations/13` or `?account=13`).
Every request carries it. Use `switchMigration(id)` when a person picks another one (it reloads the page), and `chooseMigration(id)`
when the page itself opens one. Do not store a second "viewed account" anywhere.

## Checks

`npx tsc --noEmit`, `npm run lint`, `npx vitest run` in `migration-webui/` (the tests run with this interface on). On a phone, check for
content cut off at the page's edge, not only for sideways scrolling: the page hides what does not fit.
