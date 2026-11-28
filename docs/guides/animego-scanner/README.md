# AnimeGo User Scanner

The user scanner lets an authenticated Anime Catalog user check AnimeGo through
their own Chrome or Safari connection. The server chooses the work, the
extension reads AnimeGo listings and player endpoints, and the server validates
new playable cards as well as additive episode/provider changes. A successful scan benefits every
catalog user.

This is a catch-up path for the cloud-egress block. It complements, rather than
replaces, the trusted AnimeGo push worker.

## Scan Modes

| Mode | UI | Server selection |
| --- | --- | --- |
| Partial | Click `Scan`, or choose `Partial Scan` from the arrow menu. | Non-completed favorite and Watching titles, plus up to eight other non-completed titles whose last successful check is at least 12 hours old or unknown. |
| Extended | Choose `Extended Scan` from the arrow menu. | Non-completed titles whose last successful check is at least 12 hours old or unknown, and non-completed favorites or Watching titles regardless of check time, followed by AnimeGO discovery. |
| Full | Choose `Full Scan` from the arrow menu and confirm. | All stored source records, regardless of age or missing dates, followed by AnimeGO and modern YummyAnime discovery. Unsupported or inaccessible sources are reported as failed checks. |

A title is classified as completed when its recognized release status says so
without a conflicting ongoing source, or when each source variant has two
complete matching observations at least one calendar month apart. New or changed
content starts a new observation period. Errors and incomplete checks cannot
confirm inactivity. Unknown statuses or insufficient observations remain
eligible subject to the 12-hour rule. Observations compare episode and provider identities
and redacted player addresses; token rotation alone does not count as a change.
Legacy observations did not track stable player addresses and no longer prove
that content was unchanged: the next complete check starts a new observation
period. Explicit completed release statuses are unaffected. Observations
cannot prove an upstream source has not changed between checks, or expose
content the upstream parser did not supply. Source URLs changing resets evidence.
Background content additions after the last observation invalidate the
inactivity evidence; non-personal titles remain subject to the 12-hour rule.
Extended no longer requires fetching both sitemaps before starting.

New jobs expire after 24 hours of inactivity; committed progress renews the
deadline. Older in-progress jobs retain their previous deadlines.
Extension 0.5.17 or newer is required to start a new scan. A 404 is a failed check, not evidence that no
new episodes exist; missing source cards are not deleted from the catalog.

Extension 0.5.4 submits the upstream HTTP status. For an AnimeGO 404 the server
can recover through an existing modern YummyAnime member of the same canonical
catalog group. It authenticates the job and assigned title before fetching,
resolves the alternative itself (never from a client URL), verifies its source
identity, and saves playable episodes under the YummyAnime IDs. The original
404 is retained in source health and the job item's recovery audit. Failed or
empty alternatives remain failures. Replaying a recovered result is idempotent.
This does not discover or import unrelated alternative titles.

Full Scan creates substantially more AnimeGo requests. Prefer Partial Scan for
routine use and Full Scan for an intentional broad catch-up.

### Operator API and command line

From the repository on a host with direct access to AnimeGO and Kinogoo, an
operator with SSH access to the Railway `web` service can run:

```bash
.venv/bin/python scripts/catalog_scan.py
.venv/bin/python scripts/catalog_scan.py --mode extended
.venv/bin/python scripts/catalog_scan.py --mode full
```

The client obtains a five-minute grant through Railway SSH and sends it in the
Authorization bearer header to `POST /api/catalog-scans`. Pass
`{"mode":"partial"}` (or `extended` or `full`), or send `{}` to use the
default `partial`. The grant authorizes only scan creation. The server selects
the verified account configured by `ANIME_ADMIN_EMAIL` for both personal
selection and attribution. The content run records `operator-catalog-scan`.

HTTP 201 returns the job, its token, assigned tasks and discovery flags.
An active scan returns HTTP 409, even when it was started in the extension.
The job token authorizes `GET /api/animego-scans/{id}`, and POST actions at
`/results`, `/source`, `/discover`, `/discover-yummy` and `/complete` under
that job path. The client reads AnimeGO and Kinogoo directly and uses the server
for the other sources. It prints progress to stderr and the final job as JSON
to stdout, with a nonzero exit status if checks failed or the run stopped.
Interrupted runs request a stop and keep results already saved. If the client
loses connectivity before it can stop, the job expires after 24 hours without
committed progress. Site challenges and rate limits are reported without
continuing requests to that source.

An operator with SSH access to another deployment can issue a grant in that
service's runtime with `python -c 'import server; print(server.issue_catalog_scan_grant())'`.
Capture the output privately in `ANIME_CATALOG_SCAN_GRANT` and pass the matching
HTTPS `--origin` to the client. Keep the grant and returned job token out of logs.

### New cards and editorial review

Extended and Full read `/anime`, `/anime/2`, and
subsequent listing pages through the browser, including pages containing only
known titles. A repeated page, an empty valid listing, or HTTP 404 after page
one ends discovery. An
unrecognizable page or the 500-page limit stops the scan with an error instead
of claiming complete coverage. Discovery checkpoints and collected results
survive reloads and can be replayed without duplicate cards.

A discovered title is queued separately; it becomes a catalog card only when a
validated episode with a playable provider is saved. The title, source URL,
poster, year, type, description, ratings, genres, studio, release information,
and other available source fields are copied without AI. Video and the card
are saved in one transaction. Titles without video remain outside the catalog.

Full also pages through the modern YummyAnime API from the server and checks
new candidates before importing playable cards. Listing changes during an
offset-paginated scan can affect coverage. Kinogoo discovery is not implemented.
Legacy Kinogo pages are attempted but their players are not supported; an error
is recorded instead of declaring them unchanged. Source metadata and release
status are refreshed when the source supplies and validates them.

`anime.editorial_status` is independent of release status:

- `needs_review`: automatically imported card; shown as **Требует оформления**.
- `ready`: explicitly completed editorial work; automatic metadata imports
  preserve this card while episode/provider updates continue.
- `legacy`: pre-existing card whose editorial quality has not been assessed.

The catalog's **Оформление** filter selects these states. The background import
uses the same new-card marker and protection for approved metadata. Future AI
editing should select `needs_review`, verify descriptions and franchise/season
links, then explicitly set `ready` only after completing the card. This change
does not run AI editing or infer franchise links from title similarity.

For a local review queue:

```sql
select id, title, url from anime
where editorial_status = 'needs_review'
order by id;
```

For the 12-hour rule, a title is recently checked only when every linked
source has a successful check within the last 12 hours. A missing successful
check makes the whole title eligible, and an unsuccessful attempt does not
replace an earlier success. At exactly 12 hours the title is eligible again.
The state is shared across users: `animego_title_scan_state.last_checked_at`
records the latest attempt, while completed scan items retain successful
checks. Older `next_eligible_at` cooldown values remain stored but do not
control selection. Full Scan ignores the 12-hour rule.

### Weighted extra selection

Personal selection is the union of favorites and Watching, not every title
with past activity. Completed titles are excluded even if personal or current;
titles with unknown classification remain eligible. The open title is selected
as personal if it belongs to that set, or as part of the random selection if
eligible; merely opening it does not bypass the 12-hour rule.
Personal cards include their linked source variants, including YummyAnime.
The random selection draws incomplete or unknown canonical titles and checks
all their linked source variants.

For each other eligible title that is due, the source weight is
`(1 + age_days) * (1 + max(0, 1 - change_age_days / 14))`.
`age_days` is time since the last successful user scan, capped at 90 days;
never-successfully-checked titles start with 30 days. Failed attempts do not
reset this age. `change_age_days` uses the latest scanner addition or recorded
content-update event (episodes/providers/translations, excluding new-card
events), including changes discovered by background sync. Editing card
metadata does not boost the weight. The change bonus is bounded at 2x.

Exponential-race sampling draws up to eight unique canonical titles using the
largest source weight in each group. Titles checked successfully across all
their sources less than 12 hours ago are excluded from the extra pool; completed
titles never enter it, even when their player coverage is incomplete.
State is shared across users and keyed by the source-specific anime ID. Existing
scan state and successful job items supply the weighting history. Selection is probabilistic: it does not promise
strictly disjoint consecutive sets after the 12-hour interval or a bounded coverage
deadline. Large personal libraries take longer; the existing job expiry and
extension transport limits still apply.

## Browser Setup

Sign in to Anime Catalog and open `/scanner-setup`. It detects Safari and also
provides a manual Safari/Chrome switch.

### Chrome

1. Download `/api/animego-scanner-extension` and unzip it in a permanent local
   folder.
2. Open `chrome://extensions`, enable **Developer mode**, and choose **Load
   unpacked**.
3. Select the unpacked `animego-scanner` folder and reload Anime Catalog.

### Safari 26 development install

1. In Safari **Settings → Advanced**, enable **Show features for web developers**.
2. In **Settings → Developer**, choose **Add Temporary Extension…** and select
   the downloaded ZIP or unpacked folder.
3. Enable the extension and grant it website access to the current Anime
   Catalog origin, then reload the catalog.
4. Click Scan. In the scanner tab, click **Разрешить AnimeGo** and approve the
   exact `https://animego.me/*` optional host permission.

Safari removes a temporary extension after 24 hours or when Safari quits. A
normal persistent Safari distribution requires a packaged and signed containing
app; the current ZIP is the development/smoke path, not a permanent install.

In both browsers the first Scan performs the AnimeGo permission handshake
before `POST /api/animego-scans`, so denying access does not create or occupy a
server job.

The ZIP and setup page require an authenticated Anime Catalog session. After a
scanner code update, download the ZIP again and reload/re-add the extension in
the browser's extension settings.

## Running A Scan

1. Keep Anime Catalog signed in and click `Scan` or choose a mode from its arrow
   menu. The extension first verifies its optional AnimeGo permission and opens
   a visible grant screen if needed.
2. After permission succeeds, the app creates a server job and hands its
   job-scoped token and task list to the installed extension.
3. The extension opens a visible scanner tab. It checks each assigned title,
   posts results title by title, and shows checked titles, added episodes,
   providers, and errors.
4. Use **Pause/Resume** to suspend local requests or **Stop** to finish the job as
   stopped. Closing or pausing the tab does not extend the server deadline.

Only one user scan job may be `running` across the deployment. A second user
gets HTTP `409` and a non-secret summary of the active job. Expiry releases the
global slot; see the mode-specific deadlines above.

AnimeGo requests are sequential, with a randomized delay between requests and
bounded exponential retry backoff for transient failures. Do not add parallel
request concurrency to make Full Scan faster.

The extension stores the current job and checkpoint in WebExtension local storage.
Reloading the scanner tab or clicking the extension's toolbar action reopens an
unfinished job. Clicking `Scan` again also reopens it when the active global job
belongs to the current user; another user's job remains busy. **Resume** retries
the current title when it was not checkpointed. Collected results are saved before
delivery; a failed delivery pauses the scan, and Resume resends the saved result
without requesting the title from AnimeGo again, including after a reload. A
failed Stop can be retried. Reloading during Stop restores a controllable job.
The server rejects normal completion while titles remain pending.
An AnimeGo `403`, `429`, or bot
challenge is treated as a block: the scanner stops making requests without
completing the job so it can be retried from the checkpoint. Ordinary per-title
errors are posted to the job and the scan continues.

## Write Semantics

The server, not the extension, is the SQLite writer.

- Existing episode metadata is never overwritten.
- For an already-playable provider/translation identity, Partial preserves the
  existing row; Extended and Full refresh its provider and player fields. If the
  exact provider row exists with a null `embed_url`, the server fills its missing
  player fields and preserves its existing titles/metadata.
- A result may add a previously unknown episode with playable providers, or a
  previously unknown provider to an existing episode.
- An existing non-playable placeholder that receives its first playable
  provider counts as one new episode and receives episode attribution.
- Results cannot delete titles, episodes, providers, user state, or catalog
  metadata.
- Reposting a completed title result is idempotent and reports
  `already_processed`.
- Successful additions create normal content-update events and invalidate the
  catalog cache.

## API Contract

| Endpoint | Authentication | Purpose |
| --- | --- | --- |
| `POST /api/animego-scans` | Anime Catalog session cookie | Create a `partial`, `extended`, or `full` job with `scanner_version` 0.5.17 or later. Returns `409` when another job is active or `426` for an outdated extension. |
| `GET /api/animego-scans/<job_id>` | `Authorization: Bearer <job token>` | Read the job counters/status for extension recovery. |
| `POST /api/animego-scans/<job_id>/discover` | `Authorization: Bearer <job token>` | Extended and Full: submit sequential AnimeGO listing pages. Replaying a page is idempotent. |
| `POST /api/animego-scans/<job_id>/discover-yummy` | `Authorization: Bearer <job token>` | Full: fetch a sequential modern YummyAnime listing page and queue new candidates. |
| `POST /api/animego-scans/<job_id>/source` | `Authorization: Bearer <job token>` | Check an assigned server-side source; inaccessible and unsupported sources are errors. |
| `POST /api/animego-scans/<job_id>/results` | `Authorization: Bearer <job token>` | Submit one assigned title. Body contains `anime_id` and either an `episodes` array or an `error`. |
| `POST /api/animego-scans/<job_id>/complete` | `Authorization: Bearer <job token>` | Finish the job. Optional body fields are `errors: [{"anime_id":123,"message":"..."}]` and `stopped: true|false`. Retrying completion for an already completed/stopped job is idempotent. |
| `GET /api/animego-scanner-extension` | Anime Catalog session cookie | Download the current extension ZIP. |

Each task includes `anime_id`, `title`, `known_episode_ids`, and
`selection_reason`. For new jobs `known_episode_ids` is empty so that new
providers on already-known episodes are checked as well. An episode result contains the upstream episode fields and one or more
playable providers. Provider fields are `provider_id`,
`provider_title`, `translation_id`, `translation_title`, `embed_host`,
`embed_url`, and `embed_url_redacted`.

Extended and Full job creation returns `discovery: true`, including when the initial
task list is empty. Discovered tasks include the source `url` and
`selection_reason: "discovery"`; their first playable result includes
`detail_html` from that page. The server parses it with the shared source
parser. A Full job also returns `yummy_discovery: true` and cannot complete until both discoveries and all queued titles have
finished; stopping remains available at any point.

A per-title error submitted through `/results` counts that item as checked. An
error mentioned only in the final `/complete` summary marks the item failed but
does not claim it was checked.

The job bearer token is separate from the user's login session. Only its SHA-256
hash is stored in SQLite, and it authorizes only the assigned job. Results are
accepted only while that job is `running`; completion is mutation-free when
retried for a completed/stopped job. The token does not grant an app session or
access to any other job.

## Attribution And Audit

The tracked migration creates these tables:

| Table | Purpose |
| --- | --- |
| `animego_scan_jobs` | Actor snapshot (`user_id`, email, name), mode, lifecycle, totals, and content-update run. |
| `animego_scan_job_items` | Assigned title, selection reason, result status, additions, and per-title error. |
| `animego_title_scan_state` | Last attempt/change, legacy cooldown fields, last user, and last job; current selection does not use the legacy cooldown. |
| `animego_episode_additions` | Episode attribution with `user_id`, `scan_job_id`, timestamp, payload hash, and optional future reversion marker. |
| `animego_provider_additions` | Provider attribution with `user_id`, `scan_job_id`, provider key, timestamp, payload hash, and optional future reversion marker. |

Resolve an email/name to `users.id` first; email and name in
`animego_scan_jobs` are historical snapshots, while `user_id` is the cleanup
key. This read-only query lists both kinds of additions for one exact user ID:

```sql
select id, email, name
from users
where email = 'person@example.com'
   or name = 'Exact display name';

.parameter init
.parameter set @user_id 42

with actor_jobs as (
    select id
    from animego_scan_jobs
    where user_id = @user_id
),
additions as (
    select
        'episode' as kind,
        a.id as audit_id,
        a.scan_job_id,
        a.anime_id,
        a.episode_id,
        null as provider_key,
        a.added_at,
        a.reverted_at
    from animego_episode_additions a
    join actor_jobs j on j.id = a.scan_job_id

    union all

    select
        'provider',
        a.id,
        a.scan_job_id,
        a.anime_id,
        a.episode_id,
        a.provider_key,
        a.added_at,
        a.reverted_at
    from animego_provider_additions a
    join actor_jobs j on j.id = a.scan_job_id
)
select *
from additions
order by added_at desc, kind, audit_id;
```

There is deliberately no deletion or rollback API yet. The query is an audit
input, not a cleanup command. Any future cleanup must account for episode,
provider, content-update, and user-progress dependencies, run under the shared
database-operation lock, and preserve attribution/reversion history.

## Security Boundary

- The extension has exact required host permissions for local dev at
  `http://127.0.0.1:8765` and the production Anime Catalog origin. AnimeGo is an
  exact optional host permission (`https://animego.me/*`) requested from a
  visible extension page before a job is created. It does not request
  `<all_urls>`, browser-history, `cookies`, or video-download permissions.
- Only those two app origins may start the extension, and the requested origin
  must match the source tab.
- The server accepts results only for a title assigned to that job. It bounds
  request size/counts and validates IDs, duplicate identities, and field
  lengths.
- Player URLs must be HTTPS on the server-owned player-host allowlist; supplied
  host and redacted URL fields must match the normalized URL.
- The extension reads AnimeGo player metadata only. It does not fetch or
  download video streams.

Do not expose `ANIMEGO_PUSH_TOKEN` or `ANIME_SYNC_TOKEN` to the extension. User
scans need neither secret.

## Trusted Worker Coexistence

Keep `scripts/animego_push_worker.py` installed and configured. The trusted
worker performs its complete-snapshot workflow and advances the
`animego:<mode>:last_success` marker; user scan jobs do neither. User scans are
a faster distributed catch-up path for assigned titles.

Both paths validate on the web service and serialize SQLite writes through the
shared database-operation lock. A result submission that cannot obtain that
lock returns `423`; retry it rather than treating the title as successfully
checked. The global one-active-job rule applies to user scan jobs, not to the
trusted worker, so the operation lock remains the final write boundary.

## Troubleshooting

| Symptom | Meaning/action |
| --- | --- |
| The app says the scanner is required | Install the unpacked extension, confirm it is enabled, then reload the app tab. Also reload the extension after replacing its files. |
| Safari says access to AnimeGo is required | In the scanner tab click **Разрешить AnimeGo** and approve the exact site permission. A denied first request creates no server job; if access is revoked mid-scan, the checkpoint and job remain available for resume. |
| Safari extension disappeared | Temporary Safari extensions are removed after 24 hours or when Safari quits. Re-add the ZIP/folder from **Settings → Developer**. |
| HTTP `401` creating a job or downloading the ZIP | Sign in to Anime Catalog again. |
| HTTP `401` on job status/result | The extension has no valid token for that job; start a fresh scan after the old job finishes/expires. |
| HTTP `409` on create | If it is your job, the app reopens the saved scanner. If it belongs to another user, wait for its owner to finish/stop it or for the job to expire. |
| HTTP `410` | The job expired. Start a new scan. |
| HTTP `423` | Another database operation holds the shared lock. Retry the same pending title result. |
| Scanner halts on `403`, `429`, or CAPTCHA | Stop making requests, wait for AnimeGo access to recover, then resume/reload before the job expires. Do not increase request concurrency. |
| Extended Scan has fewer titles than the catalog | Completed titles are excluded. A non-personal title is also skipped if every source was successfully checked less than 12 hours ago. |
| HTTP `426` | Download and reload extension 0.5.17 or newer, then reload the catalog page. |
| The app says there is nothing to check | The server created and immediately completed a zero-task job, so it did not open the extension or hold the global slot. |
| A scan finishes with no additions | This is valid: assigned titles were checked but all playable episodes/providers were already known. |

Schema deployment and production release steps remain in
[`Operations_Runbook.md`](../../instructions/Operations_Runbook.md). Follow its
release order: deploy the exact verified code first, wait for that deployment,
then apply tracked migrations and run production smoke checks.
