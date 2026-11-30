# Environments And Release Rules

`Operations_Runbook.md` is the central source of truth for dev process
management, Railway production, releases, env vars, smoke checks, and
troubleshooting. This file is a short environment map only.

This project uses local development plus Railway production. Keep the split
strict so development work cannot break the production service.

## Environment Map

| Environment | URL | Files | Database | Agent rule |
| --- | --- | --- | --- | --- |
| dev/test/scratch | `http://127.0.0.1:8765/` | `/Users/andrey/Projects/Home/Anime` | `/Users/andrey/Projects/Home/Anime/db/animego.sqlite` | Safe for regular edits, scraping, indexing, restarts, and browser testing. |
| production | `https://anime-srez.up.railway.app` | Railway project `anime-local`, service `web`, environment `production` | Railway volume `web-volume` mounted at `/data`, app DB `/data/animego.sqlite` | Release-only. Deploy only after an explicit production release request. |

Local port `8766` and port `8776` are retired for this project. Do not use them
for Anime dev/prod work unless the user explicitly changes the scheme again.

## Development

Run and test the current working tree on dev. For durable dev server commands,
use `Operations_Runbook.md`.

```bash
cp .env.example .env
printf 'GOOGLE_CLIENT_ID=%s\n' '...apps.googleusercontent.com' > .env
.venv/bin/python server.py --host 127.0.0.1 --port 8765 --db db/animego.sqlite
```

The Google OAuth client must be type `Web application`. Add the exact dev URL
origin you open in the browser to Authorized JavaScript origins, usually
`http://127.0.0.1:8765` and optionally `http://localhost:8765`. Register the
matching `/api/auth/google` URLs as Authorized redirect URIs for the direct
Google sign-in flow. The Google Identity Services button is a manual fallback.
Set `ANIME_ADMIN_EMAIL` in the environment that should expose `/admin`. Admin
access is checked server-side and is intentionally separate from
`ANIME_AUTH_ALLOWED_EMAILS`; when the email allowlist is enabled, include the
admin email in both variables.

Use dev for:

- Code and UI changes.
- Scraper/indexing experiments.
- Database refreshes and backup updates.
- Performance checks.
- Browser smoke tests.

If `db/animego.sqlite` or `db/backups/current/animego.sqlite` changes, treat
that as local mutable catalog state and verify the intended database snapshot.
These files are ignored by git and should not be committed.

## Production

Production runs on Railway. Use the central runbook before touching prod:

- `docs/instructions/Operations_Runbook.md`

Railway-specific details are also summarized in:

- `docs/guides/deployment/railway-production.md`

Useful read-only status commands:

```bash
railway status
railway deployment list --json
railway logs --latest --lines 100
```

Code release command, only after the user explicitly asks to release and after
the `Operations_Runbook.md` release checklist passes:

```bash
RELEASE_SHA="$(git rev-parse HEAD)"
railway up --service web --environment production --detach \
  --message "production release $RELEASE_SHA"
```

Routine data release: upload a reviewed private migration folder, then apply it
next to the production database. Use exact paths from the release runbook:

```bash
railway volume files -v web-volume upload \
  data/private-migrations/<patch> /private-migrations/<patch> --overwrite --json
railway ssh --service web --environment production \
  'python3 scripts/db_migrate.py apply --db /data/animego.sqlite \
   --root migrations --root /data/private-migrations \
   --no-backup --wait-lock --lock-timeout 1800'
```

Uploading `db/animego.sqlite` is an emergency full-restore operation, never the
routine data path. Production cron can make its catalog newer than dev, and its
user state must be preserved.

## Normal Workflow

1. Make changes and run all experiments on `http://127.0.0.1:8765/`.
2. Verify the app on dev, including browser checks for UI/player changes.
3. Commit and push the intended candidate from a branch based on `origin/main`;
   keep database snapshots under ignored `db/` and keep `main` unchanged.
4. Wait for an explicit user release command.
5. If data should change, generate and verify the private patch locally, but do
   not upload or apply it yet.
6. Deploy that exact clean pushed commit to Railway and apply tracked
   migrations only after the matching deployment reaches `SUCCESS`.
7. Upload and apply the reviewed private patch, if any, then smoke-check
   production.
8. Immediately fast-forward and push `main` to the released SHA. In steady
   state `origin/main` is the exact code commit verified on production.

Never use Railway production as scratch space. If a change needs investigation,
reproduce it on dev first.
