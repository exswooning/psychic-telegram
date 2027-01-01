# The web interface

Live at `/app/` since 28 December 2026. It was built beside the earlier one from 29 October (`VITE_WORKSPACE_UI=1`, served at
`/next/`) and is now what `npm run build` makes; `VITE_WORKSPACE_UI=0` still makes the earlier one (`Layout.tsx` instead of
`WorkspaceShell.tsx`, no Home page). Deploying it and going back: [OPERATIONS.md](OPERATIONS.md), "The web page".

## How it is laid out

- **Short menu:** Home, Migrations, People; below them All tools, Settings, Help. **Full** adds Jobs, Checks, Problems, Activity. A page
  is headed by its menu name.
- **Simple or Full** (`useFullView()` / `setFullView()` in `WorkspaceContext`, also on Settings): Simple shows progress, what needs a
  person and what to do; anything about how a run works belongs behind `full`. Simple is the default.
- **Home** (`WorkspaceHome.tsx`): one migration's progress, what needs you, its steps and the next thing to do. "Needs you" comes
  from the server (`attention`: each with what to do, and the tab where), here and on the Simple page. A login with no
  migration of its own gets the list of migrations; one that was opened but not set up gets "Carry on with the setup".
- **New migration** (`NewMigrationDialog.tsx`, `?new=1` on any page): names the client and opens a migration of its own, then the
  guided setup, or two Workspaces already set up. It never writes to the client being viewed.
- **Get started** (`GetStarted.tsx`): the checklist and its approval, then the steps for the client's answer to "do you have your admin
  account". It makes the list of people by itself (`utils/peopleList.ts`) once both Workspaces are connected, and again for whoever signs
  in later; nobody is sent to another page for it. Without an administrator `SigninFile.tsx` gives the steps for the sign-in file in the
  words on Google's own buttons, and `SigninsPanel.tsx` (also on the migration's page) the message for the client's people, who signed in,
  who has not yet, who came late, what helps when Google stops somebody, and any Google service that is switched off. A step's text never names a button that is not on the page. Above
  Start it says with whom it begins where people sign in themselves, and asks how often what is new is brought over; the choices are `CATCH_UP_EVERY` in `formatters.ts`, as on Migrate.
- **Migrations** (`Migrations.tsx`): current clients, then past ones (approved as finished, nothing running): when each ran and until
  when Bitport keeps its access. **History** (`History.tsx`): every client's runs; comparisons and counts only when asked.
- **A migration's page** has five tabs: Overview, Migrate, People, Checks and problems, History and access. Its Overview and Home share
  `MigrationSummary.tsx`. The last one has its runs (`RunsTable.tsx`) and what Bitport still has in each Workspace (`AccessPanel.tsx`:
  it asks Google only when pressed, since an approved client is not watched). Migrate has "Keep the new Workspace up to date"
  (`CatchUpSchedule.tsx`): every half hour to once a day, or Catch up once, now or at a set time; what is set to start is listed
  above it. In a list of runs, catch-ups that ended clean one after another are one row ("The last of 14 since ...").
- **People** (`Users.tsx`, `UserDetail.tsx`): whoever is stuck first, with what is in their way; `ReopenUser.tsx` looks at one person again.
  Somebody whose account is gone or switched off reads "Left out", with the reason, and counts in nothing (`people_left.py`).
- **Help** (`HelpSystem.tsx`): what a person wants to do, in the words on the buttons, each with a link. Technical answers come with Full,
  or with a search. Change an answer together with what it describes.
- **All tools** (`workspaceFeatures.ts`): every page with one plain sentence, by role; also the search (Ctrl K / Command K). `also` holds
  the words people type that are not on the page ("pause", "password").

## Words

People are told what happens and what to do, not how it works. "Migrated", never "copied" or "moved"; "people", not "users" or
"accounts"; "old and new Workspace", not "source and target"; no addresses or internals on the client's page. One word per state
everywhere: Migrated, In progress, Not finished, Waiting, Needs you (`status_view.STATUS_LABEL`, `formatters.statusLabel`). The state and
the counts come from `status_view.py` alone; a known problem's plain sentence, with what to do, from `known_issues.PLAIN`.

## Which client a page is about

One rule (`src/api/migration.ts`): each tab is on one migration, and the address decides which (`/migrations/13` or `?account=13`).
Every request carries it. Use `switchMigration(id)` when a person picks another one (it reloads the page), and `chooseMigration(id)`
when the page itself opens one. Do not store a second "viewed account" anywhere.

## Checks

`npx tsc --noEmit`, `npm run lint`, `npx vitest run` in `migration-webui/` (the tests run with this interface on). On a phone, check for
content cut off at the page's edge, not only for sideways scrolling: the page hides what does not fit. Before a page goes live, do its
task as someone who knows nothing about Google Workspace, on a private copy with made-up clients: one migrating, one stopped, one
waiting for its domain, one approved, one not set up yet.
