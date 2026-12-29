# Manual work log

Every step a person (operator or Claude) did by hand instead of Bitport doing it. Each row names the lesson in
[lessons.md](lessons.md) that makes it automatic, or why it stays manual. Add a row the moment a hand step is taken.
Times NPT (UTC+5:45).

| When (NPT) | Account | Who | Manual step | Why by hand | Lesson | Automatic now? |
|---|---|---|---|---|---|---|
| 17 Dec 7:46 pm | box | operator | Powered the box back on after ~22 h off | Nothing alerted that it was off | 85 | no |
| 17 Dec 7:59 pm | box | Claude | Deployed Get started / Approvals / consent: hand inserts into the box's api_server.py (route import, sys.modules alias) | Box runs an older single-file API | 86 | no |
| 17 Dec 8:01 pm | 11 | Claude | Delta -> mail gap -> catch-up chain started from /root/a11_delta_catchup.sh | No API action for that chain | 83 | no |
| 17 Dec ~9:00 pm | 11 | operator | Switched designz's domains in both admin consoles (old -> source.designzgenius.com, new d. -> designzgenius.com) | A domain switch is the admin's own step | 80 | stays manual (operator's) |
| 17 Dec 9:32 pm | box | Claude | Deployed the domain watch: hand insert into the box's api_server.py | Box API diverged | 86 | no |
| 17 Dec 9:33 pm | 11 | Claude | Recorded the switch (plan + customer IDs) and applied it with domain_rename.py by hand; started the final Delta by hand | The watch had no saved admin ID for the old side, so it could not find its new name | 80 | yes for the next switch (IDs now saved each sweep; final Delta owed and started by the sweep) |
| 17 Dec 11:11 pm | box | Claude | Deployed "final Delta after a switch": hand inserts into the box's api_server.py | Box API diverged | 86 | no |
| 18 Dec ~10:00 am | 11 | Claude | Copied the 13 missing info@ emails with /root/a11_copy_missing.py (engine copy, operator GO) | The 25-email cap and the count arithmetic hid them; designz was stopped, no import to follow | 81, 87 | partly: by-ID check and no cap on the final run are live; a standalone copy for a stopped account is still a script |
| 18 Dec ~10:00 am | 11 | Claude | Re-ran the copy after the reaper freed its job slot (script passed no pid) | Hand script bug | 87 | no |
| 18 Dec 1:44 pm | box | Claude | Deployed the mail check fixes by patch | Normal deploy | - | - |
| 18 Dec afternoon | 11 | Claude | Teardown dry run, then DWD revoke on designzgenius.com from /root/a11_teardown.py | API teardown could not show Google's notice | 84 | yes since 20 Dec |
| 18 Dec afternoon | 11 | operator | Acknowledged Google's account notice for info@designzgenius.com in a real browser | Google requires a person | 82 | stays manual (Google's) |
| 18 Dec afternoon + 7:58 pm | 11 | operator + Claude | Approved the Cloud SDK access page twice in chat; Claude wrote each single-use approval to the notice response file | No UI for teardown notices | 84 | yes since 20 Dec (Teardown page) |
| 18 Dec 7:55 pm | box | Claude | Deployed the teardown console-review skip by patch | Normal deploy | - | - |
| 18 Dec 8:02 pm | 11 | Claude | Project wsmig-tgt-56615 deleted; shredded keys/11/target-sa.json and the target login; tested both sides refuse the key | Part of the hand teardown | 84 | no |
| 18 Dec 10:59 pm | box | Claude | Brought the box's API to HEAD (30 files copied whole, operator GO), fixed the completed-jobs 500 the smoke test found | One-time catch-up so later deploys need no hand inserts | 86 | yes (done) |
| open | 11 | operator | Delete the dead delegation entry for client 118106808594117404087 in source.designzgenius.com's admin console | Bitport no longer has access there | 82 | stays manual |
| 20-21 Dec | 11 | operator + Claude | Source reconnect: phone prompts (72, 21, 99), then I finished Google's handed-off sign-in in BrowserOS with the password the operator pasted in chat; accepted the Google Cloud Terms of Service for creative@source (operator yes) | Google re-challenged the box's sign-in; terms need a person | 60, 88 | no |
| 21 Dec | 11 | operator + Claude | Phone taps (75, then 33 after a resend) so I could open source.designzgenius.com's admin console in BrowserOS and fit the console app reader to the live pages | Google asks the admin's phone for every new console sign-in | 60, 90 | no |
| 21 Dec | 11 | Claude (operator approved the call) | Granted read-only delegation on source.designzgenius.com to the sandbox project's client 101008343632481500584 in BrowserOS, saved Other contacts and signatures; read creative@'s named signature off Gmail's settings page | designz's own new project cannot switch Gmail on (lesson 88); named signatures are invisible to the API (92) | 88, 92 | no |
| 21 Dec | 11 | Claude (operator's login and "automate") | Signed in to designzgenius.com's console in BrowserOS, granted client 101008343632481500584 (contacts, contacts.other.readonly, gmail.settings.basic, directory read), then from the box: 2,070 Other contacts into creative@ and 1,853 into info@ (group "Other contacts (old account)"; undo list logs/11/other-contacts-created-20261221.json), creative@'s "Genius Designs" signature set on creative@designzgenius.com | contacts_engine's Other contacts pass needs a configured account side; the signature is invisible to the API (92) | 89, 92 | no: the grants on both Workspaces stay until the operator says to remove them |
| 28 Dec 9:45 am | 11 | Claude | Opened every saved app login and reset link in BrowserOS, corrected two and added Vecteezy's | Sites change their addresses and refuse scripted checks | 192 | no |
| 28 Dec 11:33-11:41 am | 11 | Claude (operator's yes) | Added gmail.insert to client 101008343632481500584 on designzgenius.com in BrowserOS, migrated the 4 emails info@ sent from the old mailbox after the switch with a script on the box, removed the permission again | Bitport does not look at the old mailboxes after a switch, and its own access to designz was removed on 18 Dec | 194 | no |
| 28 Dec 1:28 pm | 13 | Claude (operator's word) | Started one catch-up half an hour after it was asked for, with a script and a timer on the box (/root/a13_delta_once.py) | The page could not start a single catch-up at a chosen time | 197 | yes: Catch up once, on the client's Migrate tab |
| 29 Dec 3:12 pm | 11 | Claude (operator, 24 Dec: "close the incidents") | Closed designz's seven settled problems (11-25 Dec) with a script on the box, each with what settled it | It is not approved, and they were still listed as open | 198 | yes once it is approved; before that on the Problems page |
