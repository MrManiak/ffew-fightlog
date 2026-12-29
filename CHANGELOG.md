# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

Entries say when the **parser** changed. After upgrading to such a version, run `python manage.py fightlog_reparse` (see [install.md](docs/install.md#upgrading)).

## [0.5.0] - 2026-12-29

The fight page shows how well shots hit, cap transfers on the timeline and totals for each side, and curators can delete a log there. Fights get the right system more often, and two people who are busy with the same fight no longer get error pages. The type catalog is unchanged: SDE build 3857798 is still the newest.

The parser is unchanged since 0.4.0, and there are no migrations. Existing fights show the new figures without a rebuild. To correct the system of existing fights, run `python manage.py fightlog_rebuild` once.

If you upgrade from 0.3.0 or older, the notes for 0.4.0 below apply too. `fightlog_reparse` also rebuilds the fights then.

### Added

- **How well shots hit.** Point at a *Hit %* in the pilot tables to see the hits, the misses, and how many of the hits were *Wrecks*, *Smashes* and so on down to *Grazes*. The pilot pop-up has the same for all weapons together, and a *Hit %* for each weapon.
- **Cap transfers on the timeline.** *Cap out* and *Cap in* have a line each. The pilot tables have a *Cap in* column beside *Cap out*.
- **Totals.** Each side's table ends with a row that adds up its pilots.
- **Logs on the fight page.** The list says from when to when each log saw the fight, by the clock of the chart. Curators can also delete a log there, for everyone and from every fight it is in. Until now they had to use the Django admin for other people's logs.

### Fixed

- **Server errors when two people were busy with the same fight.** The fight page failed when one of the fight's logs was deleted while the page loaded. A title, notes, tags, a system or a side's name failed to save when the fight was merged into another at that moment, and so did posting it to Discord. The page then says that the fight is gone, as it does for the other edits.
- When two fights with a system set by hand were merged, the one that stayed lost its system to the other's. It keeps it now, as it does its title.
- The *Clock* column in the list of logs showed the offset from another fight when a log was in several fights with different offsets.
- The README, the help page and the documents under `docs/` promised things that the plugin doesn't do, and described some others wrongly. They are corrected, except where the plugin itself has a known fault. What was planned and isn't built is listed under *Not built yet* in the [product spec](docs/product-spec.md) and the [technical plan](docs/technical-plan.md). The entry for 0.1.0 below claimed cap transfers on the timeline and hit quality in the tables, which are new in this version.
- The system of a fight without killmails could be the home of a pilot who was podded and undocked there while the others fought on. Each log now goes by the system it was in when it joined the fight. For the same reason, a wormhole that somebody took after they had left the fight no longer makes the system unknown. Existing fights get the right system the next time they are rebuilt, for example by `python manage.py fightlog_rebuild`.
- The filter *Our side involved* left out fights in which only allies took part. It finds every fight now with somebody on the friendly side.
- When somebody who only watched a fight uploaded their log first, a later log that names them made a second fight. It joins the first one now. Like any log that belongs to two fights, it can also merge two that are already there, unless one of them was edited. Fights that came apart this way before are only merged by such a new log. A re-parse leaves them as they are, except where a newer parser reads more from a log than the old one did.

## [0.4.0] - 2026-12-28

Excluding a log counts only in the fight where you do it, uploads and edits get lost less often, searches are much faster, and many figures on the fight page are more accurate. The type catalog is unchanged: SDE build 3857798 is still the newest.

The parser changed (version 3). After upgrading, run `python manage.py fightlog_reparse`, which also rebuilds the fights. This version has three database migrations. On Docker, run them before you start the new version, in the order given in [install.md](docs/install.md#upgrading).

Numbers of existing fights can change with the re-parse, because most of the fixes below take effect then.

### Changed

- **Excluding a log for everyone counts only in the fight where you do it.** It used to remove the log from every other fight it was in too, also from fights you may not edit. Logs that are excluded today stay excluded in all their fights. Merging fights keeps their exclusions, and so do both halves of a split.
- Fights can no longer be deleted in the Django admin, which left their logs behind without a fight. Use the fight's page or the fight list.
- The daily `purge_expired_logs` task now also picks up what a crash or an outage left undone: logs that never finished parsing, and fights that were still *being rebuilt*. The beat entry stays as it is.
- *Min. pilots* in the fight list counts every pilot of the fight, also when you search for a pilot, ship or alliance at the same time. It used to count only the pilots that matched the search.
- `fightlog_reparse --sync` and `fightlog_rebuild --sync` carry on when a log or fight fails, name it, and end with an error. Before, they stopped at the first one, and `fightlog_reparse` left the fights it had already touched unbuilt.

### Fixed

- **Excluded logs**
  - The number of logs, pilots per side, uploads and start and end time in the header, the fight list and Discord posts still included excluded logs. They no longer have a say in who is on which side either. Their pilots stay listed.
  - *Exclude for everyone* gave a server error when the log had two stretches in the fight.
- **Editing fights**
  - After a split, both halves counted and listed the pilots who were only in the other half, and a search for such a pilot found both.
  - A title or system set while the fight was being rebuilt or checked on zKillboard was replaced by the automatic one.
  - When two people edited the same fight at the same moment, one of them could get a server error, and the edit was lost. This happened on MariaDB and MySQL when assigning a ship to a pilot, moving a log to another fight, deleting a log or merging fights.
  - When two people split a fight at the same time and place, both got a new fight with the same events in it.
  - A title or notes that somebody saved while the fight was being merged could be replaced by the old ones.
  - A pilot attributed to an *Unknown* ship by hand couldn't be taken back. The fight page lists these now, below the unattributed actors, each with an *Undo* button.
  - A system set by hand couldn't be taken back either. Emptying the *System* field now makes it automatic again.
  - Merge and move only offered fights that overlap in time, so most splits couldn't be undone. They now offer the fights within 6 hours, the nearest first, and always the other half of a split. Any other fight up to a day away can be given by its number.
  - A merge or move that isn't possible says why on the fight page, instead of showing an error page.
  - A fight merged from two that are hours apart took in what happened in between: logs uploaded later for that time, and the kills and losses of its pilots. More than 30 minutes without any log now count as a break that isn't part of the fight.
- **Reading logs**
  - Shots that missed a pilot whom the shooter never hit were not counted, so the hit % was too high. They count now if any log of the fight shows who that pilot is.
  - A miss no longer counts as a sighting of the ship the pilot was last seen in. Pilots were shown in a pod or a new ship before they were in it.
  - Shot wrecks and containers were listed as pilots, and shooting them could even make a fight.
  - Reps, cap, neuts, jams and tackle by pilots in ships newer than the bundled type catalog were lost. They now count when the log shows who the pilot is, and the log gets a warning for each ship type that is missing from the catalog.
- **Uploading and processing**
  - A log with only damage lines was refused as *not an English client log*.
  - A log that the game was still writing to could fail with *Failed to fetch*, or drop out of the list without a word. Each file is now read once, the newest first, and exactly what was read is sent.
  - Files outside the chosen dates were skipped without saying so, and picking them again after changing the dates did nothing. The page now says how many files it skipped and why.
  - The page checked on every waiting log every 2 seconds, and gave up without a word. It now checks on all of them together, less and less often, and after 15 minutes without news it points to *My logs*.
  - An upload that the web server refused, for example because the file is too large for it, was counted as uploaded.
  - Everyone could look up the state of anybody's log by its number, also of logs without PvP. Now only its uploaders, the owner of the character and curators can.
  - The same log uploaded twice at the same moment could give a server error.
  - A log that failed, or never finished processing, stayed that way: uploading it again only answered *You already uploaded this log.* It now goes back into the queue.
  - When the database was away for a moment, or the server was very busy, a log was marked as failed, or a fight kept saying that it is being rebuilt. Both are now tried again for several minutes.
  - A failed log shows a plain message instead of a technical one. The details are in the server log.
  - Deleting a log in the Django admin left its fights unchanged, with that log's pilots and numbers. They are now rebuilt, and the deletion is in their history.
- **Sides**
  - One registered pilot in an enemy alliance made that whole alliance friendly. Now only that pilot is friendly, and the alliance is placed by who shot whom. Alliances that fought beside us still come along with their registered pilots.
- **Names, corporations and alliances**
  - When EVE's API (ESI) didn't answer while a fight was built, the fight stayed without alliances and kills for good, and the page didn't say so. It is now built again after 5 minutes, then at growing intervals for 6 hours, and after that once a day. Until then the page says that something is missing. The re-parse completes fights that were left like that.
  - Pilots first seen on a killmail had no corporation or alliance in later fights for 30 days. The title then named the wrong enemy, and a search for the alliance didn't find the fight.
- **Who did what**
  - When a pilot logged in again during a fight and uploaded both logs, part of what they did was counted twice.
  - Reps and ewar from the time between a pilot's two logs could be credited to somebody else, as if the pilot's log had covered that time.
- **Fight page**
  - On dark themes, the chart's text was hard to read and two of its lines nearly disappeared.
  - After answering *Cancel* to *Exclude for everyone* or to posting to Discord again, the button did nothing until the page was reloaded.
  - When a rebuild finished, the page reloaded and dropped what you were typing. It now offers to reload when something would be lost.
  - Clicking the chart listed everyone's events, not those of the chosen pilot, side or log. A list that is cut off now says so.
- **Fight list and My logs**
  - A search with several filters could take most of a minute when there were many large fights.
  - Searching for a corporation or alliance found it by ticker only, not by name.
  - *My logs* showed the newest 500 logs only and didn't say so. It has pages now, with the total number, and deleting a log brings you back to the same page.
- **Deleted accounts**
  - Auth couldn't delete an account that had uploaded the same log as an account deleted before. The fight page now names the uploaders whose account is gone *deleted user*.
- **Numbers on the fight page**
  - Damage that pilots took from their own side was nowhere to be found. It has its own *FF in* column in the pilot tables now, a *Friendly fire* column in Targets and a list in the pilot pop-up. *Dmg in* still counts damage from other sides only, and the *FF* column is now called *FF out*.
  - Seen from one pilot, the *Friendly fire* tile added up what the pilot dealt and took. It shows the two apart.
  - Targets marked survivors as *died* when they lost a ship after the fight or outside the selected window, and counted reps from after the last hit. It lists up to 100 pilots now instead of 50, because pilots who were only hit by their own side are in it too.
  - The pilot pop-up of a drone listed damage that the tables leave out.
- **Kills**
  - One friendly pilot in an enemy alliance brought that alliance's kills in other systems into the fight, and could even give it the wrong system. This changes new checks only: fights that were already checked keep their kills.
  - After about 25 minutes of zKillboard trouble, a fight's later kill checks were cancelled, so kills could be missing.
  - A roam before the fight was linked to it as related kills, sometimes for hours back. Related kills now reach back half an hour at most, as documented.
  - Everyone on a related kill was listed and counted as a pilot of the fight. Now only those on the fight's own kills are. The kill list still names who was lost.

## [0.3.0] - 2026-12-27

Fights can be deleted and restored, damage to missiles has its own figure, and sides, kills and who did what are worked out more reliably. Type catalog from SDE build 3857798, which adds ships such as the Oracle Navy Issue.

The parser changed (version 2). After upgrading, run `python manage.py fightlog_reparse`, which also rebuilds the fights. This version has three database migrations. On Docker, run them before you start the new version: [install.md](docs/install.md#upgrading) has the steps in the right order now.

What to expect after the re-parse:

- Numbers of existing fights can change, because most of the fixes below take effect when a fight is rebuilt.
- Each fight is checked on zKillboard once more. Fights that ended over a day ago are checked one at a time, the latest first, and after each one all other background tasks go first. The requests are spaced by `FIGHTLOG_ZKB_REQUEST_DELAY_MS`, so allow about 15 seconds per fight, or more than an hour for 300 fights.
- Moving one pilot to another side used to move their whole alliance or corporation. Where it did, the group stays on that side and is now shown as moved. Anyone who can edit the fight can undo that for the whole group.

### Added

- **Deleting fights.** Users with `curate_fights` can delete a fight from its page, with an optional reason, or tick several in the fight list and delete them at once.
  - A deleted fight disappears from the fight list at once, and its links answer *not found* for everyone but curators.
  - Curators can tick *Show deleted* in the fight list to see deleted fights, open them, and restore them exactly as they were.
  - After 7 days the daily clean-up task deletes the fight for good, with its logs. The new setting `FIGHTLOG_DELETED_FIGHT_RETENTION_DAYS` changes how long that is. A curator can also delete a deleted fight for good right away.
  - A log that another fight also uses is kept, without the deleted fight's part. Re-parsing it does not bring the fight back.
  - A log uploaded for a deleted fight joins it and stays hidden. So does a log that is re-parsed or replaced by a longer copy. *My logs* and the upload page say when a log is in a deleted fight.
- The `curate_fights` permission is now labelled "Can edit and delete any fight, delete any log and manage allies".
- **Damage to missiles is its own figure.** What smartbombs (or anything else) did to players' missiles in flight is shown on the fight page:
  - a *Dmg to missiles* column in the pilot tables
  - a *Damage to missiles* tile above the timeline, and a line on it
  - a *Missiles* column in the pilot drill-down's weapons table

  They appear only when the fight has any. Bombs and probes in flight count as missiles. Missiles fired by NPCs are not counted, like every other NPC event. Existing fights show the figure without a rebuild.
- **Moving a whole alliance or corporation to a side.** The list on the fight page now has both whole groups and single pilots. A moved group includes its pilots from later uploads, and moves can be undone.
- A log whose overview ship label can't be read says so in *My logs* and on the fight page.

### Changed

- Links to a fight carry only the logs that were switched on or off, so a shared link also shows logs uploaded after it was sent. Older links with a full list of logs still work.
- Damage to missiles never counts as *Dmg out* any more. The tick box that used to add it is now *Count damage to drones and structures* and adds only those. Links shared with the box ticked show a lower *Dmg out* than before in fights with smartbombed missiles.
- The daily `purge_expired_logs` task now also purges deleted fights. The beat entry from [install.md](docs/install.md) stays as it is.

### Fixed

- **Fight page**
  - Anyone who had opened a fight before kept seeing the logs of that first visit. Logs uploaded later and *Exclude for everyone* did not reach them, not even the curator who had excluded the log. The page now remembers only the logs you switched yourself. Choices saved by earlier versions are forgotten once.
  - Choosing a pilot, log or time window with deaths but nothing else to draw broke the page until it was reloaded.
  - With every log switched off, the page showed the numbers of all of them.
- **Sides**
  - Listing a corporation on the *Allies* page did nothing when the corporation is in an alliance.
  - Moving one pilot to another side moved their whole alliance or corporation.
  - A pilot who had changed corporation could give everyone with the new ticker the old corporation and alliance, and put enemies on our side.
- **Who did what**
  - With an overview label that shows only the ship type, one pilot could get the reps, cap, neuts, jams and tackle of everybody in the same hull. Each action now goes to the pilot whom another log names, and only the rest stays unknown.
  - Scrams and disrupts on or by an uploader were counted again when another uploader saw them.
  - Reps to a pilot, and tackle on them, could count twice after they lost their pod and came back in the same hull.
  - Overview ship labels can have their fields in any order. Labels such as `Oneiros [Pilot] [CORP]` or `[CORP] Pilot (Oneiros)` named the pilot after a ticker, or lost all reps, cap, neuts, jams and tackle.
- **Parsing a log again**
  - Replacing a log with a longer copy, or running `fightlog_reparse`, gave a fight with a single log a new link, and left its title, notes and other edits behind in an empty fight. It also undid splits. Fights now stay as they were.
- **Kills**
  - Fights uploaded more than an hour after they ended were checked on zKillboard only once, and logs added later never led to another check, so kills could be missing.
  - After a split, the original fight kept every kill, loss and ISK of the part split off. Splits made earlier are corrected when the fight is rebuilt.
- Every confirmation and error message was shown twice at the top of the page: once by Alliance Auth and once by the plugin.
- On *My logs*, declining the "Delete this log for everyone?" confirmation left that log's *Delete* button dead until the page was reloaded.
- Notes saved while a fight was being rebuilt or checked on zKillboard could be lost when that finished. Both now save only what they compute.
- A longer copy of a log, or an exclusion, that came in while that log was being parsed was undone when the parse finished.
- When two background tasks wrote to MariaDB at the same moment, one of them could fail: an uploaded log was then marked as failed, or a fight kept showing old numbers until its next change. The task now tries again.
- Lines switched off in the timeline's legend came back on whenever the chart was redrawn: on zooming, changing the perspective or bucket size, or toggling a log. They now stay off until switched back on or the page is reloaded.

## [0.2.0] - 2026-10-26

The fight page's timeline grows into the main tool for a post-mortem. The parser is unchanged (version 1), so no re-parse is needed. Type catalog from SDE build 3650286.

### Added

- **Time-window zoom.** Drag across the fight timeline to narrow the whole page to that stretch of the fight: chart, per-side tables, targets and pilot drill-downs. The window is kept in the URL (`from`/`to`), so a zoomed view can be shared. *Show the whole fight* resets it.
- **Deaths on the timeline.** Each killmail is a marker along the bottom of the chart: a circle for our losses, a diamond for theirs. Hovering a marker shows who lost what, the ISK value and a guide line through the chart; clicking it opens the killmail on zKillboard. Deaths seconds apart stack upwards, and ship names appear when zoomed in far enough to fit them.
- **Totals above the timeline:** damage, reps, neut/nos, cap transfers (when there are any), jams and tackle, out and in, plus friendly fire. They follow the perspective, the log toggles and the time window.

### Fixed

- The timeline's "Neut/nos" lines left out nosferatu drain. They now add it to the neutralized GJ, as their label says.
- **Pilot drill-down numbers now match the pilot table.** The drill-down's weapon damage, hits and misses follow the table's rules, including the drones/missiles toggle and the log view. Friendly fire, hits on drones and missiles, and hits on NPCs are shown in separate columns, with a total row.
- **Dev stack only:** characters seeded in `dev/` are no longer removed every 4 hours by Alliance Auth's ownership check.

## [0.1.0] - 2026-10-26

First release. Parser version 1, type catalog from SDE build 3646012.

### Added

- **Upload:** drag and drop gamelogs or a whole `Gamelogs` folder. The browser sends only files from the chosen date range that contain combat lines, and shows the result for each file. Identical re-uploads credit the extra uploader. A longer copy of a session replaces a shorter one.
- **Parser:**
  - Every combat line shape found in a 1.7M-line corpus: damage, misses, remote reps, cap transfers, neuts, nos, ECM, tackle and other ewar.
  - Overview label templates are learned per log.
  - The `&lt;`/`&gt;` escapes are decoded.
  - NPCs, drones, charges and structures are told apart from pilots.
- **Fights:**
  - Engagements are split on quiet gaps and grouped into fights across logs.
  - Clock offsets are estimated per log.
  - Hits seen from both ends are counted once.
  - Pilots' hulls are followed over time, and ship-only actors ("repped by Loki") are attributed to a pilot.
- **Sides:**
  - Sides are guessed from targeted hostility, reps, fleet membership and killmails. AoE hits are not counted as evidence.
  - Auth members and configured allies seed our side.
  - Groups the guesser isn't sure about go to Unknown, with a "likely friendly" hint for smartbomb-only contact.
  - Fights with none of ours are still split into sides.
- **Fight page:**
  - A timeline with damage, reps, neuts, nos, jams and tackle in and out, from any side, pilot or log.
  - Per-side tables with hit %.
  - A targets table, and a pilot drill-down with the pilot's first 300 raw events.
  - Per-viewer log filtering.
- **zKillboard:**
  - Killmails are linked to fights through character, corp and alliance queries.
  - The killmail window widens to take in related kills, and is re-checked later.
  - These fill in the system, losses and ISK.
- **Curation:**
  - Rename, notes and tags.
  - Merge and split fights (old links redirect), and move engagements between fights.
  - Fix sides and attributions. These survive rebuilds.
  - Exclude logs for everyone, set the system.
  - Every edit is recorded in the fight's history.
  - The Allies page for curators.
- **Discord:** users with `post_to_discord` post a fight summary to a webhook chosen from an admin-managed list. Nothing is posted automatically.
- **Admin and operations:**
  - A daily purge of hidden no-PvP logs.
  - The `fightlog_reparse` and `fightlog_rebuild` commands, with matching admin actions.
  - An [install guide](docs/install.md).

## Release checklist

Before the first release only:
- On pypi.org, add a pending trusted publisher: project `ffew-fightlog`, owner `MrManiak`, repository `ffew-fightlog`, workflow `ci-cd.yaml`, environment `pypi`.
- On GitHub, create the `pypi` environment in the repository settings.

Every release:

1. Rebuild the type catalog from the current SDE (`python tools/build_type_catalog.py`) and commit it. CI checks that it loads. If types were renamed, add their old names to `LEGACY_NAMES` in `fightlog/catalog.py`, because old logs still use them.
2. If Alliance Auth was upgraded, compare `ESI_COMPATIBILITY_DATE` in `fightlog/providers.py` with AA's own (`__esi_compatibility_date__` in `allianceauth/eveonline/__init__.py`).
3. If the parser changed, bump `PARSER_VERSION` in `fightlog/parser/__init__.py` and say so in this file.
4. Bump `__version__` in `fightlog/__init__.py` and date the section above. Like every change, this reaches `master` through a pull request whose `ci-passed` check is green; `master` takes no direct pushes.
5. Tag `vX.Y.Z` on `master`. CI publishes the tag to PyPI through trusted publishing.

[0.5.0]: https://github.com/MrManiak/ffew-fightlog/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/MrManiak/ffew-fightlog/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/MrManiak/ffew-fightlog/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/MrManiak/ffew-fightlog/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/MrManiak/ffew-fightlog/releases/tag/v0.1.0
