# AnimeGo and Kinogoo Scanner extension

Cross-browser Manifest V3 extension used by Anime Catalog to fetch AnimeGo
player metadata through the user's Chrome or Safari connection. Safari 16.4+
is the declared minimum because the background service worker is an ES module.

## Local installation

Use the authenticated `/scanner-setup` page for browser-specific instructions.

- Chrome: open `chrome://extensions`, enable Developer mode, choose **Load
  unpacked**, and select this directory.
- Safari 26: enable web-developer features, then use Safari **Settings →
  Developer → Add Temporary Extension…** and select this directory or the ZIP.
  Safari removes a temporary extension after 24 hours or when Safari quits.

Reload Anime Catalog after installation. Safari also requires website access
for the catalog origin. On the first Scan in either browser, the scanner asks
for optional access only to `https://animego.me/*`; no server job is created
until the user grants it.

The scanner uses the catalog's light or dark theme when opened from the site
or when a new scan is created. Changes to the site's theme also update the open
scanner. If no catalog theme has been supplied, it uses the system appearance.

New jobs include already-known episodes so the scanner can find new playable
providers. The server preserves existing episode metadata; Partial preserves
already-playable providers, while Extended and Full may refresh their player
fields. See the [scanner guide](../../docs/guides/animego-scanner/README.md)
for the 12-hour selection rule and completion criteria.

## Explicit Kinogoo series

Version 0.5.0 also checks new episodes for explicitly imported Kinogoo titles.
It does not crawl the Kinogoo catalog. Import a single-season page into the
local database from the repository root:

```sh
.venv/bin/python kinogoo.py 'https://kinogoo.fm/4037-polden-1-sezon.html' --season 1
```

The importer saves a draft card (`needs_review`), poster, source description,
and only the requested season's playable playlist entries. For multi-season
pages, repeat the command with each explicit `--season`: each season gets its
own stable card and episode list. First-season `.fm` IDs remain compatible with
earlier imports. The `.co` site has a separate ID namespace: equal numeric IDs
on `.fm` and `.co` do not establish that the titles are the same. The supported
page/player pairs are `kinogoo.fm` / `api.nextembed.ws` and `kinogoo.co` /
`api.atomics.ws`. Blocked entries and entries without a stream are not added.
Saved iframe URLs retain the source's region restrictions and select the exact
season and episode. Stream URLs are not stored. Review the source description
before approving a card. The `.co` episode scan does not update release status;
check that metadata separately against an authoritative release schedule.

The Atomics player can restore its last episode even when its iframe URL asks
for a different one. In the catalog, select episodes inside the player; the
application waits for the player's episode-change message before recording
watch progress. If the desired episode is already selected in the player,
select another and switch back to confirm it. This does not clear or modify
the player's saved browser state.

All three scan modes can include imported Kinogoo cards. On the first
Kinogoo task, the scanner pauses and requests optional access to that card's
exact page and player pair through the access button. AnimeGo-only
scans do not request those permissions. Reload the updated extension and the
catalog tab before using this support. The existing checkpoint, replay, and
additive server-write behavior also applies to Kinogoo.

This command changes only the selected local database. Production deployment
and catalog patches follow the [operations runbook](../../docs/instructions/Operations_Runbook.md)
and require explicit authorization. Browser extension execution and playback
must be verified separately from parser and server tests.

## Recovery behavior

- After reloading/updating the extension, refresh open Anime Catalog tabs too.
  Their old content scripts lose access to the extension runtime. The bridge
  reports this as a page-refresh instruction instead of leaving Scan waiting.
- Progress is checkpointed in WebExtension local storage after every title.
- Collected results are also saved before delivery. If delivery fails, Resume resends the saved result, including after a scanner reload, without scraping the title again.
- A failed Stop can be retried; reloading during Stop restores a controllable job. The server rejects normal completion while titles remain pending.
- AnimeGo requests time out and retry; a Kinogoo timeout is recorded for that title so the scan can continue. A failed metadata request for an existing AnimeGo title does not discard collected episodes.
- Pause keeps the server job active and resume continues at the current title.
- Closing the scanner tab does not discard the checkpoint. Click the extension action, or ask Anime Catalog to reopen the scanner, to resume.
- Stop reports a terminal `stopped` result to the API and releases the scan lease.
- HTTP 403/429 and CAPTCHA-like pages halt the scan without completing the server job. After the upstream check clears, use **Продолжить**; use **Остановить** to release the job instead.

## Tests

```sh
npm test
```

The unit suite covers parser/state behavior, manifest permission boundaries,
and the Safari `browser.*` runtime bridge. A real Safari smoke is still required
for website permissions, cross-origin AnimeGo fetches, and cookies.
