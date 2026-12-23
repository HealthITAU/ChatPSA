# Notes for coding agents

Guidance for AI coding agents (and new contributors) working on ChatPSA. User-facing documentation is in `README.md` and `docs/`.

## What this is

ChatPSA answers plain-English questions about an organisation's ConnectWise Manage data (plus CIPP/M365, Duo, Huntress and ThreatLocker) by having Claude query a local, read-only SQLite mirror. Flask + gunicorn (2 workers) in Docker; each data source syncs in its own container; all containers share the `/data` volume.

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

## Tests

```bash
pip install -r requirements.txt pytest
ANTHROPIC_API_KEY=x DATA_DIR=/tmp/chatpsa-test CW_DB_PATH=/tmp/chatpsa-test/cw.db python -m pytest tests/ -q
```

Tests must not call Anthropic, ConnectWise, GitHub or any other network service; stub them. Add a test with each fix or feature.

## Releases

1. Add an entry at the top of `changelog.json` (it sets the version in the UI and what the update check compares).
2. Update `README.md`, `docs/` and `.env.example` for anything users or admins will notice.
3. Merge to `main`, tag `vX.Y`, and publish a GitHub release (the update check only sees published releases).
