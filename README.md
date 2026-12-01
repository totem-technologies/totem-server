<div align="center">
<h1>Totem Server</h1>
<a href="https://github.com/ambv/black"><img alt="Black" src="https://img.shields.io/badge/code%20style-black-000000.svg"></a>
<a href="https://github.com/totem-technologies/totem-server/actions/workflows/ci.yml"><img alt="GitHub Workflow Status" src="https://img.shields.io/github/actions/workflow/status/totem-technologies/totem-server/ci.yml?color=%2320A920"></a>
<p><em>Guided introspection groups at <a href="https://www.totem.org">totem.org</a></em></p>
</div>

## Basic Commands

- `make install_local` - Install Python (via uv) and JS dependencies for local tooling (linting, type checking, etc.)
- `make` - Start the dev environment (Docker, asset watching, livereload)
- `make assets` - Build frontend assets (Tailwind CSS, JS bundles)
- `make test` - Run Python and JS test suites
- `make deploy` - Deploy to staging server

### Setting Up

Requirements:

- Docker Compose
- [uv](https://docs.astral.sh/uv/)
- [Bun](https://bun.sh/)

For macOS

```bash
brew install bun uv
```

Steps:

- Run `make install_local` to install dependencies.
- Run `make` to bring up the dev environment. You may need to create a blank `.env` file in the root directory.
- Run `make assets` to compile the assets.

### Running Tests

- Run `make test` to run the tests.

## Deployment

- `make deploy` to deploy to the staging server.
- `make deploy-prod` to deploy to the production server.

## Deployment notes

- Totem used `dokku` for deployment. The `Dockerfile` is used to build the image.
  - Configure `dokku` to use the production Dockerfile: `dokku builder:set totem selected dockerfile` and `dokku builder-dockerfile:set totem dockerfile-path compose/production/django/Dockerfile`.

## LiveKit room admission

The mobile room API (`/api/mobile/protected/rooms/{session_slug}`) keeps admission in Django. A disconnected user keeps their decision. `/join` still accepts an empty POST and returns `token` and `is_already_present`, plus `admission`. Use `?restart_after=<request_id>` only to explicitly replace a terminal waiting request. `/admission/me` and the Keeper's `/admission` queue are read-only. The app should use actual LiveKit permissions for media and call `POST /admission/sync` with `{}` when an admitted connection has media access so attendance can be recorded. A reconnect that Django already sees as admitted and connected also records attendance.

Keeper decisions and cancellations refer to the current request ID. Send `{"request_ids": [...]}` to `POST /admission/admit-all`, using the IDs from the visible queue and keeping that same selection on retry. This can readmit explicitly selected revoked users; automatic admission cannot. After a `503` or `504`, the database decision may have committed. Retry the same selection, or use `/admission/sync` with `{"identity": "<slug>"}` as Keeper to apply the user's current decision. This also retries enforcement of an already committed ban. For removal, send `?request_id=<request_id>` when the ID is available so a stale retry cannot remove someone admitted on a newer request. Identity-only removals remain supported but cannot distinguish that case.

Deploy with matching mobile code and drain active rooms before enabling admission. Apply `rooms.0006_session_admission`; no new scheduled task is needed. If an earlier PR revision was deployed, verify migration history and remove its reconciliation schedule before upgrading. Room end and the existing scheduled task retain their original behavior; they are not token invalidation mechanisms.

The staging or production LiveKit project must be checked independently. The development configuration points to LiveKit Cloud; removal sends an explicit Cloud token cutoff, but self-hosted LiveKit does not provide the same guarantee. A timed-out LiveKit call may execute later, even though Django re-checks authorization before each call. There is no automatic convergence without another request. Cached or refreshed tokens may remain usable where cutoff support is absent. Restricted subscription is not a guarantee that room metadata or every data packet is hidden. Staging should verify dynamic grants, hard removal, and rejection of a cached token after removal using separate clients.

## Room app cross-origin isolation

Room app HTML responses set `Cross-Origin-Embedder-Policy: credentialless`.
Together with Django's `SecurityMiddleware` default of
`Cross-Origin-Opener-Policy: same-origin`, this enables cross-origin isolation
on HTTPS so Flutter's skwasm renderer can run on a worker. This applies to
normal builds and previews; other pages and API responses do not get COEP.
Upstream security headers remain excluded from the proxy's allowlist.

Same-origin session and CSRF cookies are preserved. Cross-origin `no-cors`
resource requests omit credentials; cross-origin CORS requests still require
the resource server's CORS headers. Cross-origin iframes need compatible
embedder policies. COOP separates cross-origin popups from their opener,
so integrations that depend on `window.opener` need to be checked.

After deployment, check `window.crossOriginIsolated === true` in a room and
confirm that rendering runs on a worker. Exercise login, joining a call,
camera/microphone, screen sharing, and CDN asset loading in supported browsers.

## Room app previews

Set `ROOM_PREVIEW_ENABLED=True` on staging to allow testers to select a Flutter
PR build. The setting defaults to `False`; leave it disabled on production.
The normal build still uses `ROOM_APP_PROXY_BASE_URL` and
`ROOM_APP_PROXY_BROWSER_HOST`.

Open a preview link from the app PR comment, for example:

```text
https://totem.kbl.io/?room_preview=pr-166-video-experience
```

The server validates the alias and saves `{alias, expires_at}` in the Django
session under `room_preview`. Selection lasts **two hours from the time the
link is opened**. Browsing and logging in do not extend it; explicitly opening
a preview link again starts a new two-hour period. The login session keeps its
normal lifetime. Selection is shared across tabs and survives PIN login.
Logout also clears it. No additional cookie or database migration is required.

The query parameter is removed with a redirect, preserving the path and other
parameters. Subsequent `/room/<session>` requests proxy HTML from
`https://<alias>-totem-web-preview.lopkerk.workers.dev/`; compiled assets load
directly from that alias URL. The app build keeps `--base-href=/room/` for
navigation and sets `WEB_ASSET_BASE` to the absolute alias URL (with a trailing
slash). Its Flutter bootstrap uses that URL for both `assetBase` and
`entrypointBaseUrl`. Authentication, CSRF, and API calls stay on staging.
Aliases must match `pr-<positive-number>-<slug>` using lowercase ASCII
letters, numbers, and dashes, with no trailing dash. Alias plus
`-totem-web-preview` must fit in a 63-character DNS label.

Use the PR comment's **Return to normal staging** link or `?room_preview=off`
to clear only the selection.
After expiry, the next room load clears it and uses the default build.
An already-loaded room continues running its existing build.

On staging, room HTML responses bypass caching and conditional requests so a
switch cannot reuse another build's HTML. If the preview's index returns 404 or 410,
the selection is cleared and a plain-text response instructs the user to reload
to return to normal staging.
Network errors and upstream 5xx responses remain errors without clearing the
selection. Preview upstream redirects are not followed.

Tests run in normal Python CI. To run the relevant suites locally:

```sh
docker compose -f local.yml run --rm django pytest \
  totem/rooms/tests/test_preview.py totem/rooms/tests/test_proxy.py \
  totem/users/tests/test_login.py
```

## PostgreSQL major-version upgrades

For a production major-version upgrade, prepare the destination service,
configuration, SSL, and a rehearsal restore before stopping the app. Suspend
both Dokku cron jobs and wait for running jobs to finish before the final
export. Restore into the destination, verify rows, sequences, column
nullability, constraints, and indexes, then run `ANALYZE`.

Link and promote the destination, then explicitly run `dokku ps:start totem`:
promotion does not start an app that was stopped. Verify the application's
database connection and pages before resuming cron jobs. Transfer and test the
backup schedule. Measure export and restore timings during the rehearsal to
estimate production downtime.
Run the cutover from a persistent terminal session such as `tmux` so an SSH
disconnect does not interrupt the procedure. Dokku's `postgres:upgrade` command
replaces the container but does not migrate major-version data.

## Update PostgreSQL config

The production Postgres config is at `compose/production/postgres/postgresql.conf`. To apply changes:

- Find the Dokku config directory: `dokku postgres:info totemdb --config-dir`
- Copy the config: `scp compose/production/postgres/postgresql.conf <vps>:<config-dir>/postgresql.conf`
- Restart Postgres: `dokku postgres:restart totemdb`

Note: `shared_buffers` changes require a full restart to take effect.

```

## Restore DB from backup

- Download backup locally
- Take app offline: `dokku ps:stop totem`
- `scp` backup into VM home folder
- `tar -xf backup.tgz`
- `docker cp backup/export dokku.postgres.totemdb:/tmp/export`
- `docker exec -i dokku.postgres.totemdb bash`

To do a full wipe and restore:
- `dropdb -U postgres totemdb`
- `createdb -U postgres -T template0 totemdb`
- `pg_restore -U postgres -d totemdb < /tmp/export`
- Then redeploy or `dokku ps:start totem`
