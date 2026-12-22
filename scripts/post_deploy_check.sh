#!/usr/bin/env bash
# Post-deploy checks for ChatPSA. Read-only: changes nothing on the server.
#
#   cd /opt/litechat && bash scripts/post_deploy_check.sh            # all checks
#   bash scripts/post_deploy_check.sh --no-unit                      # skip unit tests
#
# Exit code: 0 if no check failed (warnings allowed), 1 otherwise.
set -u
cd "$(dirname "$0")/.." || exit 1

RUN_UNIT=1
[ "${1:-}" = "--no-unit" ] && RUN_UNIT=0

PASS=0; FAIL=0; WARN=0
ok()   { echo "  PASS  $*"; PASS=$((PASS+1)); }
bad()  { echo "  FAIL  $*"; FAIL=$((FAIL+1)); }
warn() { echo "  WARN  $*"; WARN=$((WARN+1)); }
head_() { echo; echo "== $*"; }

# Run Python inside the app container as appuser (read-only connections only).
app_py() { docker compose exec -T -u appuser chatpsa python -c "$1" 2>&1; }

head_ "Code"
echo "  $(git log --oneline -1)"

head_ "Containers"
for svc in chatpsa cw-sync cipp-sync duo-sync huntress-sync threatlocker-sync timeline-parse; do
  state=$(docker compose ps --format '{{.Service}} {{.State}} {{.Status}}' 2>/dev/null | awk -v s="$svc" '$1==s {$1=""; print substr($0,2)}')
  case "$state" in
    "")                                  warn "$svc not running (fine if you disabled it)";;
    *unhealthy*|*estarting*|*exited*)    bad "$svc: $state";;
    *)                                   ok "$svc: $state";;
  esac
done
port=$(grep -E '^APP_PORT=' .env 2>/dev/null | cut -d= -f2); port=${port:-5001}
if curl -fsS -m 10 "http://127.0.0.1:${port}/healthz" >/dev/null; then ok "/healthz on port $port"
else bad "/healthz on port $port not responding"; fi

head_ "Settings database"
out=$(app_py "
import os, pwd, sqlite3
p = '/data/app_settings.db'
if not os.path.exists(p): print('MISSING'); raise SystemExit
print('owner', pwd.getpwuid(os.stat(p).st_uid).pw_name)
c = sqlite3.connect('file:' + p + '?mode=ro', uri=True)
print('journal', c.execute('pragma journal_mode').fetchone()[0])
m = c.execute(\"select value from settings_meta where key='migrated_from_cw_data'\").fetchone()
print('marker', m[0] if m else 'NONE')
print('rows', c.execute('select count(*) from app_settings').fetchone()[0])
")
echo "$out" | grep -q MISSING && bad "app_settings.db missing" || {
  echo "$out" | grep -q 'owner appuser'   && ok "owned by appuser"              || bad "owner: $(echo "$out" | grep owner)"
  echo "$out" | grep -q 'journal delete'  && ok "rollback journal (not WAL)"    || bad "$(echo "$out" | grep journal)"
  echo "$out" | grep -q 'marker NONE'     && bad "migration marker missing"     || ok "migrated: $(echo "$out" | sed -n 's/^marker //p')"
  ok "$(echo "$out" | sed -n 's/^rows //p') settings stored"
}
scope=$(app_py "import settings; print(settings.get_setting('cipp_scope') or '(blank)')" | tail -1)
echo "  info  CIPP Scope setting: $scope"
grep -q '^CIPP_SCOPE=' .env 2>/dev/null && warn "CIPP_SCOPE still in .env (remove it once the CIPP Scope setting is right)"

head_ "CIPP connection (same code path as the sync)"
out=$(app_py "
import requests, sync_cipp_data as c
cfg, missing = c.resolve_config()
if missing: print('MISSING', ', '.join(missing)); raise SystemExit
t = requests.post(cfg['token_url'], data={'client_id': cfg['client_id'], 'client_secret': cfg['client_secret'],
    'scope': cfg['scope'], 'grant_type': 'client_credentials'}, timeout=30)
if t.status_code != 200: print('TOKEN', t.status_code, t.text[:200]); raise SystemExit
r = requests.get(cfg['api_url'] + '/ListTenants', headers={'Authorization': 'Bearer ' + t.json()['access_token']}, timeout=120)
print('LIST', r.status_code, len(r.json()) if r.status_code == 200 else c.auth_hint(r, cfg))
")
case "$out" in
  *"LIST 200"*) ok "CIPP ListTenants: $(echo "$out" | sed -n 's/.*LIST 200 //p') tenant(s)";;
  *MISSING*)    warn "CIPP not configured: $out";;
  *)            bad "CIPP: $(echo "$out" | tail -1)";;
esac

head_ "Sync health (from sync_state)"
# Read via process substitution, not a pipe: a piped while-loop runs in a
# subshell and its PASS/FAIL counts would be lost.
while read -r level rest; do
  case "$level" in ok) ok "$rest";; FAIL) bad "$rest";; WARN) warn "$rest (stale or stuck)";; *) echo "  $level $rest";; esac
done < <(app_py "
import sqlite3
from datetime import datetime, timezone, timedelta
c = sqlite3.connect('file:/data/cw_data.db?mode=ro', uri=True)
now = datetime.now(timezone.utc)
for src, ent, status, done, err in c.execute('select source, entity, last_status, last_completed_at, last_error from sync_state order by source, entity'):
    age = ''
    if done:
        try:
            d = datetime.fromisoformat(done.replace('Z', '+00:00'))
            if d.tzinfo is None: d = d.replace(tzinfo=timezone.utc)
            age = f'{(now - d).total_seconds() / 3600:.0f}h ago'
        except ValueError: age = done
    level = 'ok'
    if status == 'error': level = 'FAIL'
    elif status == 'running' and not done: level = 'WARN'
    elif done and age.endswith('h ago') and float(age[:-5]) > 48: level = 'WARN'
    print(level, f'{src}/{ent}: {status} {age}', (err or '')[:80])
")

head_ "Logs since the last deploy (app)"
logs=$(docker compose logs chatpsa 2>&1)
for pattern in "database is locked" "set_setting error" "seed_app_settings FAILED" "Startup table check skipped" "Worker failed to boot"; do
  n=$(printf '%s\n' "$logs" | grep -c "$pattern")
  [ "$n" -eq 0 ] && ok "no \"$pattern\"" || bad "\"$pattern\" x$n"
done
n=$(printf '%s\n' "$logs" | grep -c "Traceback"); [ "$n" -eq 0 ] && ok "no tracebacks" || warn "$n traceback(s): docker compose logs chatpsa | grep -A15 Traceback"
n=$(printf '%s\n' "$logs" | grep -c "Agent tool call: run_sql"); echo "  info  run_sql calls logged: $n"
n=$(printf '%s\n' "$logs" | grep -c "Tool loop stopped"); echo "  info  tool-loop time/round limit hits: $n"

if [ "$RUN_UNIT" = 1 ]; then
  head_ "Unit tests (throwaway container, repo mounted read-only, no access to /data)"
  img=$(docker inspect --format '{{.Config.Image}}' psa-app 2>/dev/null)
  if [ -z "$img" ]; then bad "could not find the app image"; else
    if docker run --rm -e PYTHONDONTWRITEBYTECODE=1 -e ANTHROPIC_API_KEY=test \
         -e CW_DB_PATH=/tmp/t/cw_data.db -v "$PWD":/src:ro -w /src --entrypoint sh "$img" \
         -c 'mkdir -p /tmp/t && pip install -q pytest >/dev/null 2>&1 || exit 2
             python -m pytest -q -p no:cacheprovider tests > /tmp/t/out 2>&1; rc=$?
             tail -3 /tmp/t/out; exit $rc'
    then ok "unit tests ran (see summary above)"; else bad "unit tests failed"; fi
  fi
fi

echo
echo "Summary: $PASS passed, $WARN warnings, $FAIL failed"
[ "$FAIL" -eq 0 ]
