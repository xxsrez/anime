# Architecture

## Runtime Stack

- Python standard library HTTP server.
- SQLite for catalog, episodes, player metadata, auth sessions, and per-user
  local state.
- Google Identity Services ID tokens, verified server-side with `google-auth`.
- `beautifulsoup4` and `lxml` for scraping/parsing.
- Plain HTML, CSS, and JavaScript for the frontend.
- No frontend build step.
- No Python web framework.

## Main Components

- `server.py` serves static assets and JSON API endpoints from SQLite.
- `franchise_catalog.py` validates checked-in franchise cards and connects
  their releases to the canonical catalog using stable upstream IDs.
- `scripts/generate_franchise_catalog.py` materializes the curated top-franchise
  manifest as static cards and supplements missing mainline continuations from
  the relation graph; `scripts/check_franchise_data.py` audits local coverage,
  one-to-one canonical ownership, and an editorial inbox of high-rated
  uncovered titles.
- `animego_scans.py` selects Partial/Extended/Full user scan jobs, validates
  job-token results, records additions and attribution, refreshes existing
  player fields in Extended/Full, and packages the cross-browser WebExtension.
- `scrape_animego.py` owns the base SQLite schema and the AnimeGO scraper.
- `scrape_yummyanime.py` imports selected YummyAnime/YummyAni titles into the
  same schema.
- `sync_videos.py` is the periodic video-first updater for hourly/daily/full
  runs. It skips metadata-only rows by default and only rewrites known video
  sources when `--refresh-known` is passed.
- `scripts/db_migrate.py` preflights and atomically applies ordered tracked and
  private migrations behind the shared database-operation lock.
- `update_backup.py` publishes a verified SQLite snapshot and complete
  title/episode/watch-event state export through an atomic directory swap.
- `static/index.html` defines the local app shell.
- `static/app.js` owns client state, rendering, filtering, sorting, player
  source selection, recommendations, player controls, and user-state PATCH
  calls.
- `static/app.css` owns the compact dark UI.
- `browser-extension/animego-scanner/` reads assigned AnimeGo player endpoints
  through an authenticated user's Chrome or Safari network path, checkpoints
  progress, and submits title results back to the web service.
- `test_app.py` contains the current regression tests.

## Local Server

Run the dev/test server:

```bash
.venv/bin/python server.py --host 127.0.0.1 --port 8765
```

The default database is `db/animego.sqlite`. Override it with:

```bash
.venv/bin/python server.py --db /path/to/animego.sqlite
```

or with the `ANIMEGO_DB` environment variable for internal helper calls.

Authentication uses Sign in with Google. After checking for an existing
session, the login page starts a direct OpenID Connect sign-in; on a recognized
non-Safari iPhone browser it first offers Safari and an explicit choice to
continue here. The Google Identity Services button remains a manual fallback.
Both paths verify a browser-bound state and ID-token nonce before a one-time
handoff and top-level session-cookie completion page. Google requires a public
OAuth client ID:

```bash
cp .env.example .env
printf 'GOOGLE_CLIENT_ID=%s\n' '...apps.googleusercontent.com' > .env
```

`server.py` loads `.env` by default. Exported environment variables still win
over values from `.env`.

Optional restrictions:

```bash
export ANIME_AUTH_ALLOWED_EMAILS="one@example.com,two@example.com"
export ANIME_AUTH_ALLOWED_DOMAINS="example.com"
```

Admin access is separate from the general login allowlist:

```bash
export ANIME_ADMIN_EMAIL="one@example.com"
```

Only that one Google email can open `/admin` or `/api/admin/users`. If
`ANIME_AUTH_ALLOWED_EMAILS` is set, include the same email there so the admin
account can pass the normal login gate.

Sessions use an opaque `HttpOnly` cookie and are stored as SHA-256 hashes in
SQLite. Set `ANIME_SESSION_SECURE=1` only when serving over HTTPS.
Google callback state is HMAC-signed and bound to an `HttpOnly`, `SameSite=Lax`
browser cookie. Both JSON credential submission and the completion URL require
the initiating browser. A cross-site Google form callback can omit the cookie,
but its handoff still requires that cookie on the top-level completion GET.
Handoff codes are stored as hashes salted with the browser binding hash, and
access logs omit query strings. Set a durable, random, at-least-32-byte
`ANIME_GOOGLE_AUTH_STATE_SECRET` in production so callbacks survive restarts
and work across replicas; the local fallback is intentionally process-scoped.

Production runs on Railway at `https://anime-srez.up.railway.app`.
Do not use it for development, scraping, indexing, or performance work. See
`instructions/Environment_Rules.md` and
`guides/deployment/railway-production.md` for the environment map and release
workflow.

## Logging

The local server writes rotating log files with Python standard-library
`logging`.

Default location:

```bash
data/logs/
```

The whole `data/` directory is ignored by git.

Override the location for a run or test with:

```bash
export ANIME_LOG_DIR="/path/to/logs"
```

Files:

- `server.log` - server startup, HTTP access lines, and unexpected backend
  exceptions with tracebacks.
- `client-errors.log` - one JSON object per line from browser-side error
  reports.

`POST /api/client-errors` accepts browser error reports without requiring an
authenticated session, so login-page errors can be captured. The endpoint caps
the request body, stores sanitized fields only, and redacts obvious credentials,
tokens, cookies, and third-party player/embed URLs before writing the log.
The reporter loads before other page scripts and captures uncaught errors,
unhandled promise rejections, CSP violations, and explicit login-session
recovery timeouts. CSP reports omit blocked script contents and the full policy.

## Health Checks

- `scripts/check_repo_hygiene.py` rejects tracked or historical local data,
  SQLite databases, logs, env files, caches, and unexpectedly large tracked
  files.
- `scripts/check_data_health.py` validates the ignored local SQLite database,
  the current local backup snapshot, checksums, and the playable-catalog
  invariant.
- `scripts/smoke_dev_app.py` starts the HTTP app on a temporary copy of the
  local database and checks login, auth guards, catalog, and recommendations.

`GET /api/health` verifies the essential schema, a bounded SQLite quick check,
and foreign-key integrity. Successful results are cached for 60 seconds by
default; failures for only 2 seconds so recovery is observed quickly.

## Catalog Cache

Catalog tables have revision triggers backed by `catalog_cache_revision`.
Writers mark the revision dirty, including same-size in-place updates. Request
connections read the token without opening another SQLite connection; one
thread rebuilds a snapshot while peers wait, and a writer racing the snapshot
forces a bounded retry. User/session writes do not invalidate immutable catalog
data. A snapshot also expires when its earliest visible recent-update event
leaves the seven-day window, so old badges disappear on the next catalog or
detail request even without another database write.

The authenticated app polls `/api/catalog-version` every 30 seconds while its
tab is visible and immediately when it becomes visible again. The endpoint
reuses the catalog revision marker and sends an empty `204` when the supplied
version is current and the marker is clean. A dirty marker always causes a
refresh, including when its generation has not changed again during a scan.
The app retains the observed version until its refresh succeeds, and preserves
the selected episode and player where possible. Poll requests do not update
session activity or log successful empty responses. This synchronizes shared
catalog data; it is not a separate synchronization channel for user state.

## API

`GET /api/health`

Returns a simple health payload.

`GET /api/auth/config`

Returns the public Google client ID, browser-bound signed state and nonce for
the manual Google Identity Services button.

`GET /api/auth/google/start`

Returns an existing user to the validated destination or starts the Google
identity-only `id_token` flow with `response_mode=form_post`. The callback URI
is restricted to the documented production and development origins.

`GET /api/app-config`

Requires authentication. Returns the server-owned player-host allowlist so the
frontend URL validator and response CSP cannot silently diverge.

`GET /api/me`

Returns the current authenticated user. Requires a valid session cookie.

`GET /api/admin/users`

Requires the current user's email to match `ANIME_ADMIN_EMAIL`. Returns
registered users, successful-login and last-activity data, current valid
authorizations, episode-level playback metrics, recent watch sessions, library
state, and top titles by playback evidence. Episode opens, confirmed
starts, five-minute views, likely completions, and explicitly completed titles
remain separate signals.

Trusted Kodik/AniBoom playback is confirmed by monotonic time updates. For
players without a message API, a player must retain focus for 30 seconds before
the bounded fallback signal starts. `telemetry_started_at` is the first stored
event, not a guarantee that every older provider emitted complete playback
signals.

`POST /api/auth/google`

Accepts a Google Identity Services ID token and state from `/api/auth/config`
as JSON, or the direct flow's `id_token` and state as a Google form POST. Both
verify the token, its nonce and the signed state. A state can create only one
handoff; the state claim, user update and handoff are one SQLite transaction.
The callback returns a short-lived `/api/auth/complete` URL, bound to the
originating browser. New Google users start with empty favorites/progress state.
The browser opens the URL as a top-level page so the server can set the
`HttpOnly` session cookie. The completion page waits until `/api/me` sees that
cookie before returning to the app, with a timed top-level navigation fallback
through `/login?...auth_complete=1` for browser cookie timing quirks. The login
page polls `/api/me` during recovery and rechecks on focus or visibility.
Concurrent handoffs for the same browser cannot create competing sessions;
an already authenticated session is preserved. If a competing completion
arrives before the first cookie, the login page waits for it; after the
short-lived browser claim expires it offers a new manual attempt.

`POST /api/logout`

Revokes the current session and clears both session and login-browser cookies.
The UI stays on a manual login screen after an explicit logout.

`POST /api/client-errors`

Accepts a JSON browser error report and appends a sanitized JSONL entry to
`client-errors.log`. This endpoint is intentionally available before login.

`GET /api/anime`

Requires authentication. Returns the canonical catalog list with state for the
current user. Source-specific AnimeGO/YummyAnime rows can be merged into one
visible item with `source_variants`. Optional `q` filters the canonical list
across primary and variant titles.

`GET /api/anime/<id-or-slug>`

Requires authentication. Returns one canonical title with genres, dubbings,
fields, source variants, episodes, video sources grouped by episode, and
current-user state. Requests for a canonical `slug`/`internal_id` or a merged
YummyAnime variant ID resolve to the same AnimeGO-primary canonical detail.
When the title has a curated franchise membership, the response also contains
a compact `franchise` entry point for the title page.

`GET /api/franchises/<slug>`

Requires authentication. Returns a curated franchise summary, separate release
and watch orders, normalized statuses, official announcements, and the current
user's canonical catalog/state payload for each matched release. Known releases
that are missing from the playable catalog remain in the response with
`availability: not_in_catalog` and no `catalog_item`. The shareable frontend URL
is `/franchises/<slug>`.

`GET /api/recommendations`

Requires authentication. Returns recommended titles plus current-user profile
metadata. Optional `limit` defaults to 100 and is clamped to 1..100. The taste
profile uses favorites and explicit `completed` state as the strongest signals, and
automatic watch history only as a lighter signal after an episode has at least
five engaged minutes. Short player visits update progress/continue-watching but
do not become recommendation seeds. Response fields include:

- `items` - ranked title rows with `recommendation_score`,
  `recommendation_rank`, `recommendation_confidence`, `recommendation_reasons`,
  and component scores.
- `limit` - normalized limit used by the server.
- `profile` - seed counts, top weighted genres, and mode:
  `personalized` or `cold_start`.

`GET /api/continue-watching`

Requires authentication. Returns the best current playback target for the user:
the latest in-progress episode, the next available episode after a likely
completed one, or `null` when there is no watch history yet. The frontend uses it
only when the URL does not already point to a specific title.

`PATCH /api/anime/<id>/state`

Requires authentication. Updates local state for the current user. Supported
fields:

- `is_favorite`
- `progress_episode_number`
- `watch_status`: `none`, `watching`, or `completed`
- `watched`: backward-compatible alias derived from `watch_status`
- `not_interested`: hidden recommendation feedback, not a visible library status

The favorite flag is independent of the mutually exclusive viewing status.
Legacy `planned`/`dropped` values normalize to `none`, while `paused` normalizes
to `watching`.

`POST /api/watch-events`

Requires authentication. Records an observed playback-boundary event for the
current user. The frontend sends these from the iframe boundary and local player
controls: iframe load/focus, window blur when the active element is the player
iframe, fullscreen/PiP, episode/source changes, heartbeat, visibility changes,
and session end. Strong signals update `user_title_state.progress_episode_number`
so the existing manual progress control stays in sync with automatic tracking.

`POST /api/animego-scans`

Requires an authenticated app session. Creates a `partial`, `extended`, or
`full` user scan job and returns its assigned source titles plus a job-scoped
bearer token. Partial selects non-completed personal titles and a small random
set of other due titles. Extended selects non-completed due or personal titles;
both modes use the 12-hour rule documented in
`guides/animego-scanner/README.md`. Full includes all source titles. Only one
user scan job can be active globally; competing creates return `409`.

`GET /api/animego-scans/<id>`

Requires the job bearer token. Returns status/counters for extension recovery.

`POST /api/animego-scans/<id>/results`

Requires the job bearer token. Validates and applies one assigned title's
episode/provider result. Existing episode metadata is preserved; Extended and
Full may refresh existing provider and player fields.

`POST /api/animego-scans/<id>/complete`

Requires the job bearer token. Completes or stops the job and finishes its
content-update run.

`GET /api/animego-scanner-extension`

Requires an authenticated app session. Returns the current unpacked Manifest V3
WebExtension as a ZIP. Chrome loads the unpacked folder; Safari 26 can load the
ZIP/folder temporarily for development. The setup UI is `/scanner-setup`.

## Data Flow

1. Scrapers fetch upstream pages/API responses.
2. Scrapers normalize title, metadata, episodes, translations, and providers.
3. Scrapers upsert rows into SQLite.
4. `server.py` reads SQLite and emits JSON.
5. `/login` checks the session, shows Safari guidance when appropriate, or
   starts Google sign-in. The direct Google form POST or manual GIS callback
   delivers an ID token to `/api/auth/google`; the browser then opens the
   browser-bound `/api/auth/complete` handoff. The completion page sets the
   local cookie and waits for `/api/me`, with a bounded recovery path for
   delayed cookie visibility.
6. `static/app.js` loads `/api/me`, `/api/anime`, and
   `/api/continue-watching`, renders the active list, and fetches detail JSON when a
   title is selected. Recommendations remain lazy-loaded when the `Рекомендации` view
   needs them.
7. The user can choose the source variant, translation, and provider; the player
   iframe receives the selected provider's `embed_url`.
8. List URLs use `/?view=...`, with optional search, sort, and filter parameters.
   Title URLs use the canonical slug and optional `episode`; franchise URLs use
   `/franchises/<slug>`. Browser history retains the return list and the chosen
   source/translation/provider without putting those technical choices in shared
   links. Older links containing these query parameters remain supported.
9. Favorites, the three-state viewing status, and manual progress corrections
   are written back through `PATCH /api/anime/<id>/state`.
10. Automatic watch signals are written through `POST /api/watch-events`, which
   appends raw events, updates per-episode aggregate state, and updates the same
   per-title progress summary used by the manual controls.
11. Recommendation data is reloaded after favorite/progress/status changes.
12. A user may start a Partial, Extended, or Full scan. The WebExtension first
    verifies or requests its exact optional AnimeGo host permission. Only after
    that succeeds does the server choose eligible canonical titles and their
    source tasks and issue a job-only token. The extension fetches AnimeGo and
    Kinogoo player metadata through the user's Chrome or Safari connection;
    assigned server-side sources are checked by the web service. The server
    validates assigned IDs and allowed HTTPS player URLs, applies results under
    the database-operation lock, and records attribution and content updates.

## Navigation And Themes

The 2026-10-17 redesign has two primary sections:

- Catalog: `all`, `recommendations`, `updates`.
- Library: `library-all`, `progress`, `favorites`, `completed`.
- Services: `maintenance` for scanner controls, `/scanner-setup` for installation,
  and `/admin` for authorized administrators.

`library-all` includes each canonical title once when it is favorite, watching,
or completed. Favorites include all watch statuses. Watching groups prioritize
the most recently watched available continuation, recent new episodes, other
unwatched episodes, and titles waiting for more episodes. Source/translation-only
updates do not create a new-episode priority. Sorting still applies within these
groups. Completed defaults to the viewing-status timestamp, and existing sorts
remain available.

Changing filters never auto-selects a title. Each view remembers its criteria
within the current page session; the active view's URL restores its criteria on
reload or back/forward. Player navigation and tracking keep their existing API
contracts. Shared episode links retain exact episode IDs, including special and
fractional episodes; they do not guess episode identity from display numbers.

Catalog and Library navigation links independently restore the last visited tab
from browser localStorage (`anime-last-view-catalog` and `anime-last-view-library`).
The same links are used on admin/scanner pages and support opening in a new tab.
Explicit URLs and browser history remain authoritative; opening a title or a
service page does not replace the remembered tab. Without storage, the current
page retains the choice in memory; a fresh browser defaults each section to All.

`static/navigation.js` defines the list URL contract.
List URLs omit default sorting, descending direction, empty filters, and the
default New interval/type. The default catalog is `/`; public view names are
`recommendations`, `new`, `library`, `watching`, `favorites`, `completed`, and
`maintenance`. Legacy `all`, `updates`, `library-all`, and `progress` names remain
readable and normalize when rendering the list. Internal view/storage identifiers
remain stable. A direction override is restored even when sort is omitted.

Title slugs use the transliterated title without an ID suffix unless the name
collides with another title, a reserved route, a numeric ID, or an existing legacy
address. Canonical groups are assigned in ID order for deterministic collisions.
Legacy title and source-variant slugs with base36 ID suffixes remain lookup aliases;
the title response returns the clean canonical slug without changing episode IDs.

`static/redesign.css`
defines the shared layout and light/dark palette; existing component styles use
theme variables. `static/theme.js` initializes the theme before first paint,
defaults to the OS preference, and stores an explicit choice in `anime-theme`.
`static/service-shell.js` provides the navigation rail on admin/scanner pages.
The external provider owns its embedded player appearance and fullscreen/PiP.

The title screen places favorite/status/share above a centered player capped at
960 px wide, using the available width on smaller screens. Below it, the episode
selector occupies the first row and source/translation/provider the second;
the actions menu sits independently at the panel's top right. Expanded description
and metadata follow below. Legacy list/detail split panes are no longer shown.

Regression checks include `node --test static/*.test.js`, especially
`navigation.test.js` and the unchanged watch-state scenarios in
`watch_tracking.test.js`, plus the Python integration suite.

## Scraper Notes

AnimeGO:

- Listing pages provide title cards, listing score, type/year tags, genres, and
  detail links.
- Detail pages provide richer metadata, JSON-LD rating data, fields, genres,
  dubbings, description, and an AJAX player shell URL.
- Player endpoints expose episodes, translations, providers, and player URLs.
- Production catalog imports must persist playable embed URLs with
  `--include-embed-urls`; `--skip-player` is only a metadata research mode.
- `backfill_players.py` can fill missing player rows after a broad catalog
  scrape. Its default fetches all exposed episodes; use `--episode-limit` only
  for temporary samples. `prune_non_playable.py --commit` removes rows that
  still have no playable `embed_url`.
- `sync_videos.py --mode hourly` is the light periodic path: YummyAni feed plus
  small AnimeGO ongoing/missing coverage checks.
- `sync_videos.py --mode daily` checks broader ongoing coverage and can find
  newly added voices/providers without rewriting existing rows.
- Because AnimeGO rejects the current Railway/cloud egress, production uses a
  trusted push collector for that source. The collector checks upstream data,
  but the production web process validates the complete bundle and remains the
  only SQLite writer. YummyAnime continues through the built-in web sync.
- Authenticated users can additionally run distributed Partial/Extended/Full catch-up
  scans through the Chrome/Safari WebExtension. These scans do not replace the trusted
  worker or advance its `animego:<mode>:last_success` marker. See
  `guides/animego-scanner/README.md`.

YummyAnime/YummyAni:

- Legacy `yummyanime.tv` pages use page HTML plus AJAX player parameters.
- Modern `ru.yummyani.me` catalog pages can be mapped through `api.yani.tv`.
- Internal title IDs are offset by `10_000_000` to avoid collisions with
  AnimeGO IDs.
- YummyAnime translation IDs use reserved high ranges.
- Alloha is intentionally skipped for YummyAnime imports; Kodik is preferred
  when available.
- `--no-embed-urls` and `--skip-player` are metadata research modes and should
  be followed by player backfill before the database is used by the app.

## Frontend Filtering and Sorting

Filtering and sorting are config-driven in `static/app.js`.

Current filters:

- Genre.
- Year.
- Type.
- Status.
- Source.
- Video availability.

The source filter matches any source variant inside a canonical item, not only
the primary source.

Current sorts:

- Best rating.
- Site rating.
- Listing rating.
- Rating count.
- Year.
- Video availability.
- Title.

The filter option lists are computed from the loaded catalog and include counts.
Catalog search is ranked client-side while the catalog remains small. It
normalizes Russian text, folds common Japanese transcription variants, matches
tokens out of order, and allows small typos on longer words.

## Recommendations

The API uses `recommendation_model.py` to rank the catalog for the current user.
It is scoped to the current authenticated user:

- Favorites count most strongly as taste seeds.
- `completed` titles and meaningful watch history count as weaker seeds;
  `watching` is known library state, while `none` is neutral.
- Candidates already favorited, completed, or in progress are excluded.
- A MyAnimeList entry appears at most once even if its catalog cards have
  different names. It is excluded if the user already knows one of those cards.
- `not_interested` remains a hidden negative recommendation signal and is not a
  fourth viewing status.
- Genre overlap and nearest-seed similarity form the taste score.
- MyAnimeList score, its vote count, playability, and type match contribute to
  the ranking. Missing MAL scores use a neutral quality contribution.
- With no seeds, ranking uses the MAL score, playability, and MAL vote count.
- The final selection limits repeated franchises and discounts overlapping genres.

The frontend requests 100 items and displays the recommendation score out of
100, the MAL score out of 10 or a dash, video availability, and short reasons.
The profile includes total and watchable candidate counts.

## Player Controls

The local fullscreen button calls `requestFullscreen()` on the iframe wrapper.
The iframe also carries `allow="fullscreen; picture-in-picture"` so the embedded
player can request those permissions.

The PiP button points users to the embedded player's own PiP control. Cloning a
cross-origin iframe into Document PiP would create a second player, so the app
does not attempt it. Provider PiP messages are tracked when available.

Automatic watch tracking uses the iframe boundary as the universal fallback and
provider `postMessage` adapters where a stable contract exists. Kodik `/seria/`
and `/serial/` players report playback state and time. Serial players also
report the current season/episode; the frontend maps that report back through
the exact serial ID/hash/season/episode URL, rolls the watch session to the
mapped catalog episode, and updates the outer episode/source controls, shared
URL, and last-opened cursor without reloading the already-playing iframe.
Messages are accepted only from the active `iframe.contentWindow` and its exact
HTTPS origin.

`iframe load`, a single click, and provider autostart remain low-confidence
history only. Two monotonic trusted time updates can start progress without
parent-frame focus. Fullscreen/PiP are explicit start signals, while accounted
time for trusted providers still comes from advancing timestamps. Providers
without a proven message contract use a bounded fallback after 30 seconds of
continuous iframe focus.

## Shared Links

Right-pane state is shareable through the address bar. Opening a URL such as
`/reinkarnaciya-bezrabotnogo-3-sezon-5yc9?episode=43793&source=animego&translation=95&provider=110`
restores that canonical title, episode, source variant, translation, and
provider. Older `/?anime=<numeric-id>` links still load as a compatibility
fallback and are normalized to the slug URL. Invalid or stale params fall back
to the closest available option and the address bar is normalized to the actual
current state.

## Verification

Use this command set after behavior changes:

```bash
ruff check .
pip-audit -r requirements.txt
.venv/bin/python -m unittest discover -v -p 'test*.py'
find static -name '*.js' -print0 | xargs -0 -n1 node --check
node --test static/frontend_runtime.test.js
```

For UI changes, also do a browser smoke test against dev:
`http://127.0.0.1:8765/`.
At minimum, verify catalog load, filtering/sorting, detail selection, and player
source selection for a title with video.

For recommendation/player changes, additionally verify:

- `/api/recommendations?limit=20` returns 20 ranked items or fewer when the
  catalog has fewer candidates.
- The `Советы` tab shows reason text and profile metadata.
- Fullscreen enters on `#iframe-wrap` and exits cleanly.
- PiP opens with document Picture-in-Picture in Chrome or shows the fallback
  message.
- A Kodik internal episode change updates the outer episode/source controls,
  URL, and last-opened cursor without replacing or reloading `#player`; an
  autostart-only event must not mark the title as watching.
- Fast consecutive state changes, such as progress then `completed`, do not drop
  the second update.

If `http://127.0.0.1:8765/` serves new static files but API routes return 404,
restart the long-running `server.py` process. Python route handlers are loaded
only when the process starts.

Production smoke checks are only part of an explicit release operation. Do not
use Railway production as a substitute for dev testing.
