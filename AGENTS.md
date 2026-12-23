# Notes for coding agents

Guidance for AI coding agents (and new contributors) working on ChatPSA. User-facing documentation is in `README.md` and `docs/`.

## What this is

ChatPSA answers plain-English questions about an organisation's ConnectWise Manage data (plus CIPP/M365, Duo, Huntress and ThreatLocker) by having Claude query a local, read-only SQLite mirror. Flask + gunicorn (2 workers) in Docker; each data source syncs in its own container; all containers share the `/data` volume.

## Where to look

Point people to the existing guides rather than re-deriving steps.

| Task | Guide |
|------|-------|
| First install on a server (Docker, Apache, HTTPS, Entra) | `DEPLOY.md` |
| Quick start, env vars, services | `README.md` |
| Reverse proxy (Nginx, Apache, Caddy) | `docs/reverse-proxy.md` |
| Entra ID sign-in, secret rotation, `ENV_OVERRIDE` | `docs/authentication.md` |
| Each integration's credentials | `docs/integrations/*.md` |
| Admin pages and every setting | `docs/administration.md` |
| What the features do and their limits | `docs/features.md` |
| Updating, rolling back, logs, recovery | `docs/maintenance.md` |
| Backups and restore | `docs/backup.md` |
| Timezone | `docs/timezone.md` |
| Something is broken | `docs/troubleshooting.md` |

## Layout

| Path | Role |
|------|------|
| `app.py` | Flask app, security headers, CSRF check, startup |
| `routes.py` | Pages and `/api/*` endpoints |
| `auth.py` | Optional Microsoft Entra ID sign-in |
| `agent.py` | Claude calls, the `run_sql` tool loop, the system prompt |
| `db.py` | Schema, read-only `execute_sql`, `CONFIGURABLE_SETTINGS` |
| `settings.py` | `get_setting()` with a 30 s cache; settings live in `app_settings.db` |
| `config.py` | Paths and constants from the environment |
| `sync_*.py`, `sync_state.py` | One sync per data source; shared run/lock bookkeeping |
| `insights.py` | Trends and anomaly detection |
| `update_check.py` | Optional GitHub release check (off by default) |
| `templates/` | Jinja pages with inline vanilla JS; no build step |
| `changelog.json` | Release notes; its first entry is the version shown in the UI |
| `tests/` | pytest suite |

## Rules that matter

- **The agent only reads.** SQL from the model runs through `execute_sql`: only `SELECT`/`WITH` statements, on a read-only connection, with a timeout and row cap. Never give the model a path that writes.
- **Never hold a database write open across a network call.** `cw_data.db` is shared by the web app and every sync container. Commit before each API request, and let one failed item (ticket, account, org) be skipped rather than abort the run.
- **Settings go through `CONFIGURABLE_SETTINGS`.** Add the key there (env var, label, default, description; optional `group`, `type: secret`, `validate`, `optional`) and read it with `settings.get_setting()`. Don't read `os.environ` for anything an admin can change. Settings are stored in `app_settings.db`, not `cw_data.db`.
- **Fix agent behaviour outside the system prompt where possible.** Prefer clearer tool results, error messages or UI hints to adding corner-case rules to the prompt.
- **Keep wording organisation-neutral.** ChatPSA may be run by an MSP or an internal helpdesk: say "company" or "organisation", not "MSP" or "client".
- **Mutating API calls** go under `/api/` and are POST/PUT/DELETE; the CSRF check requires the `X-Requested-With` header, which `_nav.html` adds to `fetch`. Admin endpoints must check admin access like the existing ones.
- **Front end:** build DOM from data with `textContent` or the page's `esc()` helper, never by inserting raw strings into HTML. No new JS libraries or CDNs.
- **Dependencies:** avoid adding any; the runtime list is `requirements.txt`.
- **Never commit** `.env`, `*.db`, `local/` or `_exclude/`.

## Running it

- **Services** (`docker-compose.yml`): `chatpsa` (container `psa-app`, the web app on `127.0.0.1:5001`), `cw-sync` (`psa-sync`), `cipp-sync`, `duo-sync`, `huntress-sync`, `threatlocker-sync` and `timeline-parse` (each `psa-<name>`). Compose commands take the service name; `docker logs` takes the container name.
- **Data** lives on the `cw-data` volume at `/data` (Docker prefixes it with the project folder, e.g. `chatpsa_cw-data`): `cw_data.db` (synced data, permissions, mappings), `app_settings.db` (settings and credentials), `conversations.db`, `agent_memories.db`, and `.secret_key` (the session signing key).
- **Settings:** env vars seed `app_settings.db` on first start; after that Admin → Settings wins, unless `ENV_OVERRIDE=true`, which writes env values in on every start and makes the page read-only.
- **Access:** with Entra enabled, the first user to sign in on a fresh install becomes admin and grants others access. **Without Entra there is no sign-in and everyone who can reach the app has full access, admin included**, so that is only acceptable on localhost or behind another access control.
- **Health:** `GET /healthz`; `docker compose ps`; `docker compose logs -f --tail=50 chatpsa` (or `cw-sync`, etc.).
- **Manual sync:** the **Sync now** button on the nav's data-sources popup, or `docker compose exec -u appuser chatpsa python sync_cw_data.py --db /data/cw_data.db`.
- **Syncs** run on loops inside their containers (ConnectWise hourly on weekdays 6am–7pm local time). An integration without credentials waits; saving its credentials in Admin → Settings wakes it via a `/data/.restart_<name>_sync` signal file. Only one sync runs at a time, coordinated by `/data/.sync_running_<name>` lock files.
- **Locally without Docker:** `pip install -r requirements.txt`, then `ANTHROPIC_API_KEY=… CW_DB_PATH=./data/cw_data.db python app.py` (serves `127.0.0.1:5001`, no sign-in). Populate data with `python sync_cw_data.py --db ./data/cw_data.db` and ConnectWise credentials in the environment.

## Operating safely

- **`docker compose down -v` deletes the volume and every database.** Use `docker compose down` (or `stop`) unless the person explicitly wants to wipe the install.
- **Back up before upgrading or touching data** (`docs/backup.md`). Use SQLite's backup API or the documented script; a plain `cp` of a live database can be inconsistent.
- **`.env`, `app_settings.db` and backups hold credentials in plain text.** Don't print, paste, commit or upload them; when debugging settings, show which keys are set, not their values.
- **Run one-off commands in the app container as `appuser`** (`docker compose exec -u appuser …`). Files created as root on `/data` can stop the app writing until it restarts and fixes ownership.
- **Never write to `cw_data.db` by hand** while syncs are running; use the app or stop the sync containers first.
- **Port 5001 must stay bound to `127.0.0.1`** behind the reverse proxy; don't publish it.

## Forking

- Rebrand with the **App name** setting (`APP_NAME`); the organisation's own name goes in **Your company name** (`COMPANY_NAME`).
- The update check follows `HealthITAU/ChatPSA` (`update_check.REPO`). A fork should leave **Check for updates** off, or change `REPO` to its own repository.
- Keep a fork current with GitHub's **Sync fork**, then `git pull && docker compose up -d --build` on the server (`README.md` → Updating).
- Point **Documentation URL** at the fork so in-app help links open its docs.

## Common changes

**A new setting**
1. Add it to `CONFIGURABLE_SETTINGS` in `db.py`; it appears in Admin → Settings automatically (grouped by `group`).
2. Read it with `settings.get_setting(key, default)`.
3. Add it to `.env.example` if it has an env var, and to `docs/administration.md`.

**A new integration**
1. `sync_<name>_data.py`: create its tables, commit before each API call, exit with code 10 when credentials are missing, and record runs with `sync_state`.
2. A service in `docker-compose.yml`, modelled on `huntress-sync` (signal file, lock file, schedule).
3. Credential settings with a shared `group`, an `is_<name>_enabled()` check in `config.py`, the source in `get_sync_sources()` and `_SOURCE_TABLES` in `routes.py`, and its restart signal file in the same file.
4. Test Connection: a branch in `api_admin_test_connection` (`routes.py`) and an entry in `SERVICE_KEYS` (`templates/admin_permissions.html`).
5. Mappings (if it has accounts per company): a column on `customer_map`, added to `_ALLOWED_MAPPING_COLUMNS` and checked in `_validate_mapping`.
6. Tell the agent: a block in `_build_integration_sections()` in `agent.py`, shown only when its tables have data.
7. Docs: `docs/integrations/<name>.md`, the README, `.env.example`.

**A schema change**
- There is no migration framework. Create tables with `CREATE TABLE IF NOT EXISTS` and add columns with a guarded `ALTER TABLE … ADD COLUMN` (see `customer_map.mapping_ignored` in `db.py`). Changes must be additive so existing installs upgrade on start, and must not need a lock held for long on the 3 GB+ `cw_data.db`.
- Tables the model must never see (credentials, users, permissions) go in `_INTERNAL_TABLES` in `db.py`.

## Gotchas

- **Two gunicorn workers, separate caches.** Settings are cached for 30 seconds and the schema description for 5 minutes per worker, so a change can take that long to show everywhere.
- **Claude 5 models return thinking blocks**, which have no `.text`. Use `_extract_text()` in `agent.py` rather than `content[0].text`, and leave room in `max_tokens`.
- **The CSP** allows scripts only from the app and `cdnjs.cloudflare.com`, and browser requests only to the app. Anything external (like the GitHub release check) goes through the server.
- **`app_settings.db` uses a rollback journal, not WAL, on purpose**; leave it that way.
- **Times:** ConnectWise stores UTC. Convert with the helpers in `config.py` driven by `APP_TZ_NAME`, not the server's local time.

## Tests

```bash
pip install -r requirements.txt pytest
mkdir -p /tmp/chatpsa-test
ANTHROPIC_API_KEY=x CW_DB_PATH=/tmp/chatpsa-test/cw.db python -m pytest tests/ -q
```

Tests must not call Anthropic, ConnectWise, GitHub or any other network service; stub them. Add a test with each fix or feature.

## Releases

1. Add an entry at the top of `changelog.json` (it sets the version in the UI and what the update check compares).
2. Update `README.md`, `docs/` and `.env.example` for anything users or admins will notice.
3. Merge to `main`, tag `vX.Y`, and publish a GitHub release (the update check only sees published releases).
