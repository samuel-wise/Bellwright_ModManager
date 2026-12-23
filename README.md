# Bellwright-inspired Steam Workshop Mod Manager

Tkinter GUI for managing Steam Workshop mods, modelled on how Bellwright
handles them. The Workshop
content folder (`steamapps\workshop\content\<game id>` under your Steam
library) is discovered automatically; a directory can also be passed as an
argument. Any other game with Workshop mods in the same content folder is
picked up too: the game dropdown in the toolbar lists every game that has
subscribed items (`steam id - title`, titles from Steam's own manifests) and
switches the whole manager to that game, Bellwright included by default.

Replaces the in-game mod menu's blunt "disable everything that overlaps"
behaviour with explicit control.

## Run

Double-click `Start Mod Manager.cmd`, or:

```
python bellwright_mm.py [content_dir] [--smoke]
```

`--smoke` prints mod/group counts and exits (no GUI). Stdlib only.

## What counts as a conflict

Normal mode reads each mod's UE IoStore `.utoc` directory index: that lists
the packages actually shipped (`.uasset`/`.umap`, grouped with their
`.ubulk`/`.uexp` chunks), not merely referenced or boilerplate entries that
`modinfo.json` lists. Each shipped asset's content fingerprint comes from the
UTOC per-chunk metadata hashes, so no hashing of `.ucas` payloads is needed.
The result is cached in `cache/utoc-assets.json` under the manager script's
folder (never inside the Steam game directory), invalidated when a mod's
`.utoc`/`.ucas` size or mtime changes. Only currently enabled mods are
compared; disabled ones just sit at the end of the load order.

- Same shipped asset path with a different content hash = hard conflict:
  whichever mod loads later wins those files (e.g. `Easier Fast Travel` vs
  `Group Fast Travel`). Same path + identical content hash is a harmless
  overlap instead.
- Paths listed only under `referencingAssets` are dependencies, not edits,
  so they no longer create false conflicts (e.g. `No Gear Research` vs
  `No Weapons Research`), nor do the modkit boilerplate dev maps
  `ThirdPersonExampleMap` / `ThirdPersonExampleMap_BuiltData` (not shipped
  in any `.utoc`).
- `deletedAssets` count as edits, but two mods deleting the same base asset
  are compatible (they agree). A hard conflict only occurs when one mod
  deletes an asset that the other actually ships/modifies.
- If a mod has no readable UTOC, normal mode falls back to
  `modifiedAssets` + `deletedAssets` from `modinfo.json` and flags shared
  paths as conflicts; `assetHashes` is not trusted for normal conflict
  decisions because it is missing for most assets and reuses the same value
  across unrelated assets.
- Tick the `Strict Rules` checkbox at the bottom to restore the old
  modinfo-based behavior: every shared edited path counts (including
  `referencingAssets`, boilerplate maps and identical overrides), plus the
  old `assetHashes`-based blueprint-family heuristic (e.g. the four
  Lingering Dawn `BP_TimeFactor_*` mods).

## Expired mods

The game's mod loader expires a mod when its `modinfo.json` `gameVersion`
(the mod's target version, e.g. 5 = April 2026) is lower than the game's
current version (e.g. 6 = November 2026); the game log reports these as
`outdated (ModVersion: N, GameVersion: M) - treating as disabled`. The
manager reads the current version from the newest Bellwright log's
`CurrentGameVersion: N` line (under
`%LOCALAPPDATA%\Bellwright\Saved\Logs`), falling back to the highest
`gameVersion` among loaded mods if no log exists yet. The status line shows
the expired count, an expired mod's description pane shows an `EXPIRED:`
line, and the `Expired Mods` checkbox at the bottom (off by default) filters
the mod list to expired mods only when ticked.

`Unsubscribe expired` (next to that checkbox) asks the running Steam client
to unsubscribe every expired mod after a confirmation listing them. It calls
`ISteamUGC::UnsubscribeItem` from the game's `steam_api64.dll` using a
temporary `steam_appid.txt` outside the game folder; Steam then removes the
downloaded mod files after Bellwright quits (often a few seconds to minutes).
Unsubscribed mods are hidden from the manager immediately and a background
poll reloads the list as Steam deletes their folders, so they disappear
without pressing Reload. Resubscribe on the Workshop to restore a mod; if
Steam is not running the manager reports the error.

## Load order

The game stores its load priority in
`%LOCALAPPDATA%\Bellwright\Saved\Config\modloadorder.json`
(a `modLoadOrder` array of `{name, steamId}`, stored in load order — the last
array entry loads last and takes precedence for overlapping assets; the
in-game mod menu writes the same file). The manager uses that file as the
source of truth
for the current order, with numeric steam ids as fallback. `modlist.txt` is
never read for ordering either — it exists only as the report the manager
writes on Apply. The left list shows and edits this order:

- Drag a row up or down to reorder the load order; a plain click toggles the
  mod. Checked rows always sit above unchecked ones, so what the list shows
  is what Apply will write.
- `Reload` / `Reset` re-read every `modinfo.json` plus the game's order file
  from disk, resync the checkboxes to the current `active` flags and drop
  unsaved edits, so mods toggled inside the game show up without restarting
  the manager.
- Mod descriptions are read from each mod's `modinfo.json`; when one is
  empty or shorter than 10 words (usually placeholder text), the text is
  taken from the item's Steam Workshop page instead. A background thread
  refreshes the Workshop title, description and update stamp for every mod
  via batched `GetPublishedFileDetails` calls on each start (so author
  renames/edits and old truncated/stale cache entries are corrected), fills
  missing creator names, and caches everything in `workshop-desc-cache.json`
  next to the manager script; offline reloads reuse the cache. A fresh cached
  Workshop description replaces the modinfo text even when modinfo's own
  description is long (stale after a Workshop-only edit). Page fallback handles the
  nested description div correctly. Creator names are
  looked up once per unique creator id. The list shows the name in its own
  `Author` column; the report shows it as part of `Title (Creator)`. The manager regenerates
  `modlist.txt` itself on Apply (built directly from the `modinfo.json`
  data); it reads mod info only from `modinfo.json` and the
  Workshop, never back from `modlist.txt`.
- `Auto-resolve all` works over what is currently checked: within each
  conflict group it keeps the checked mods that are mutually compatible
  (largest first) and drops checked ones that clash, pushing kept mods
  toward the end so their edits load last. Nothing gets switched on by
  itself: start from `Unselect all`, tick your favourites, then hit it to
  tidy up conflicts. Solo mods are untouched throughout.
- `Best fill groups` checks, per group, the largest mutually compatible set
  ignoring current checks (greedy: biggest mods first, keep it if compatible
  with everything kept). Use it after a clear to get a working baseline in
  one click; re-running it is stable.
- `Select all` ticks every mod (solo ones included), handy as a starting
  point before `Auto-resolve all` prunes clashes among them; `Unselect all`
  clears everything for a from-scratch baseline.
- Members of a group are lettered `a. b. c. ...` and the maximal compatible
  combinations are listed compactly below them, e.g. `Combo A: a,c,d (3)`,
  `Combo B: b,d (2)`. Click a combo row to apply it to that group; click a
  member row to select its description in the pane. Group numbers are stable (lowest
  steam id first) and both the panel and the description pane are recomputed
  from the fresh group state after every click, so a resolved group leaves
  no stale entries behind.

## GUI

Left: filterable mod list (the `Filter` box matches name, folder, Steam ID
and author; the `Search` box matches mod name and description) with columns
`On` / `Title` / `Author` /
`Steam ID` (click row = toggle on/off; the conflict panel refreshes with each
toggle). Top of the right column: an Authors strip — one row per creator
(steam id + name) with a checkbox that switches that whole author's mods
on/off in one click; it has its own scrollbar, and the divider below it is
draggable (clamped to half the column). Below: conflict groups; each member
row carries two checkboxes — the first is the mod's on/off switch (same as
clicking the left list). The second toggles display, drawn as an icon:
gray box `☐` off, page icon `📄` on. Every `📄` row's description shows in
the bottom pane side by side; picking rows in another group replaces the
first group's picks. With nothing ticked the pane falls back to one member.
A mod that clashes with the checked members stays listed in the group (box 1
unticked) until the group is fully resolved, so deselecting one member does
not hide it while its rivals are still live. Each member row ends with its
last-updated date and clash count, e.g. `a. Coin & Craft (Sarpendon)
(2026-11-17) [129]` — the number counts how many peers in the group it hard-
conflicts with, and rows are sorted by it, greatest offender first (ties
alphabetical). The date is the cached Workshop activity stamp when known, else
the time Steam downloaded the mod. Bottom: `Strict Rules` checkbox toggles
between normal relaxed conflict checks and the old strict flag-everything
rules; conflict groups and the pane refresh immediately when it changes.
The `Expired Mods` checkbox next to it (off by default) filters the left list
to expired mods only; `Unsubscribe expired` removes those Workshop
subscriptions through the running Steam client.
Below that is the description pane with its own scrollbar (mouse wheel works on it), showing the
chosen mod's text broken onto sentence lines, with its hard conflicts and
harmless overlaps listed (unchecked mods are ignored in these lists). The `On` column
marks each row: `✓` enabled, blank disabled, `✗` enabled at open but now
off, `🗹` off at open but now on (marks settle once Apply clears them).
`Apply` confirms the switch counts first,
then writes
`active` flags into each `modinfo.json` (inside the Workshop content dir) and
refreshes the game's `modloadorder.json`. It also regenerates the manager's
own `modlist.txt` report — one line per mod, tab-separated
(`steam id`, `True/False`, `Title (Creator)`, description) — under
`modlists\<steam id - title>\` next to the script, with older copies
rotated into that folder's `backups\` subfolder;
checked mods are written first
and unchecked ones toward the end, so the game shows disabled entries at the
bottom while enabled mods keep their relative order. Scrollbars on
both panes and on the description pane; the mouse wheel works
on the conflict panel and on the description pane. Groups are computed among checked mods only, which
is why the panel is often empty; it then shows a "No conflicts among
currently checked mods" hint. The divider between the two panes is draggable and
starts at roughly a 50/50 split; resizing the window grows/shrinks both
panes proportionally. The description pane has its own horizontal divider
above it, also draggable. Hovering any row (mod list or group member) pops
a tooltip with that mod's description, broken onto new lines after `.`,
`!`, `?` and wrapped at 70 columns. The pane mirrors each group's current
tick set: a `📄 Group N: a., c.` head, then every ticked member's text and
conflict lines, back to back for comparison.

## Files

- `bellwright_mm.py` — everything (loader, conflict logic, GUI).
- `Start Mod Manager.cmd` — launcher.
- `steam-workshop-games.txt` — cached `steam id -> title` lines for games
  with Workshop items (dropdown labels; rebuilt from Steam's own manifests).
- `modlists\` — per-game `modlist.txt` reports, backups under `backups\`.
