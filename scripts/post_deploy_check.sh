#!/usr/bin/env bash
# Post-deploy checks for ChatPSA.
#
#   cd /opt/litechat && bash scripts/post_deploy_check.sh        # health + unit tests
#   bash scripts/post_deploy_check.sh --prompts                  # ...plus chat prompt checks
#   bash scripts/post_deploy_check.sh --prompts --repeat 3       # each prompt 3 times (rates)
#   bash scripts/post_deploy_check.sh --prompts --company "Acme" # choose the test client
#   bash scripts/post_deploy_check.sh --no-unit                  # skip unit tests
#
# Without --prompts it is read-only. --prompts asks the agent ~10 real
# questions (calls Claude, so it costs a little) and writes conversation rows
# under a test user, deleted at the end. Hard checks PASS/FAIL; judgement
# checks are REVIEW flags; the full transcript (questions, answers, SQL, a
# verdict box per answer) is saved to ~/chatpsa-prompt-checks/ for a human
# to label. See scripts/prompt_check.py.
#
# Exit code: 0 if no check failed (warnings allowed), 1 otherwise.
set -u
cd "$(dirname "$0")/.." || exit 1

RUN_UNIT=1; RUN_PROMPTS=0; REPEAT=1; COMPANY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --no-unit) RUN_UNIT=0;;
    --prompts) RUN_PROMPTS=1;;
    --repeat)  REPEAT="${2:-}"; shift
               case "$REPEAT" in ''|*[!0-9]*) echo "--repeat needs a number"; exit 2;; esac;;
    --company) COMPANY="${2:-}"; shift;;
    *) echo "Unknown option: $1 (use --prompts, --repeat N, --company NAME, --no-unit)"; exit 2;;
  esac
  shift
done
TRANSCRIPT=""

PASS=0; FAIL=0; WARN=0; REVIEW=0
ok()   { echo "  PASS  $*"; PASS=$((PASS+1)); }
bad()  { echo "  FAIL  $*"; FAIL=$((FAIL+1)); }
warn() { echo "  WARN  $*"; WARN=$((WARN+1)); }
head_() { echo; echo "== $*"; }

# Run Python inside the app container as appuser (read-only connections only).
app_py() { docker compose exec -T -u appuser chatpsa python -c "$1" 2>&1; }

# Turn "PASS/WARN/FAIL/info message" lines into counted results. Anything
# else (a traceback, say) is shown, and a traceback counts as a failure.
tally() {
  local tb=0
  while IFS= read -r line; do
    level=${line%% *}; rest=${line#* }
    case "$level" in
      PASS) ok "$rest";; FAIL) bad "$rest";; WARN) warn "$rest";;
      REVIEW) echo "  REVIEW $rest"; REVIEW=$((REVIEW+1));;
      info) echo "  info  $rest";;
      MD) [ -n "$TRANSCRIPT" ] && printf '%s\n' "${line#MD }" >> "$TRANSCRIPT";;
      *) echo "        $line"; case "$line" in Traceback*) tb=1;; esac;;
    esac
  done
  [ "$tb" = 1 ] && bad "a Python error occurred (traceback above)"
}

head_ "Code"
echo "  $(git log --oneline -1)"

head_ "Containers"
for svc in chatpsa cw-sync cipp-sync duo-sync huntress-sync threatlocker-sync timeline-parse; do
  state=$(docker compose ps -a --format '{{.Service}} {{.State}} {{.Status}}' 2>/dev/null | awk -v s="$svc" '$1==s {$1=""; print substr($0,2)}')
  case "$state" in
    "")                                  warn "$svc not running (fine if you disabled it)";;
    *unhealthy*|*estarting*|*exited*)    bad "$svc: $state";;
    *)                                   ok "$svc: $state";;
  esac
done
port=$(grep -E '^APP_PORT=' .env 2>/dev/null | tail -1 | cut -d= -f2 | sed 's/#.*//; s/["'"'"' ]//g'); port=${port:-5001}
if curl -fsS -m 10 "http://127.0.0.1:${port}/healthz" >/dev/null; then ok "/healthz on port $port"
else bad "/healthz on port $port not responding"; fi

head_ "Settings database"
tally < <(app_py "
import os, pwd, sqlite3
p = '/data/app_settings.db'
if not os.path.exists(p):
    print('FAIL app_settings.db missing'); raise SystemExit
owner = pwd.getpwuid(os.stat(p).st_uid).pw_name
print(('PASS' if owner == 'appuser' else 'FAIL'), 'owned by', owner)
c = sqlite3.connect('file:' + p + '?mode=ro', uri=True)
mode = c.execute('pragma journal_mode').fetchone()[0]
print(('PASS' if mode == 'delete' else 'FAIL'), 'journal mode', mode, '(expected delete, not WAL)')
m = c.execute(\"select value from settings_meta where key='migrated_from_cw_data'\").fetchone()
print(('PASS migrated ' + m[0]) if m else 'FAIL migration marker missing')
n = c.execute('select count(*) from app_settings').fetchone()[0]
print(('PASS' if n else 'FAIL'), n, 'settings stored')
")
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
tally < <(app_py "
import sqlite3
from datetime import datetime, timezone
c = sqlite3.connect('file:/data/cw_data.db?mode=ro', uri=True)
now = datetime.now(timezone.utc)
for src, ent, status, done, err in c.execute('select source, entity, last_status, last_completed_at, last_error from sync_state order by source, entity'):
    age_h = None
    if done:
        try:
            d = datetime.fromisoformat(done.replace('Z', '+00:00'))
            if d.tzinfo is None: d = d.replace(tzinfo=timezone.utc)
            age_h = (now - d).total_seconds() / 3600
        except ValueError:
            pass
    age = f'{age_h:.0f}h ago' if age_h is not None else (done or 'never')
    line = f'{src}/{ent}: {status} {age} ' + (err or '')[:80]
    if status == 'error': print('FAIL', line)
    elif status == 'interrupted': print('WARN', line, '(clears on the next run; stays if this sync is switched off)')
    elif status == 'running' and not done: print('WARN', line, '(stuck: never completed)')
    elif age_h is not None and age_h > 48: print('WARN', line, '(stale: over 48h)')
    else: print('PASS', line)
")

head_ "Logs since each container started"
n=$(docker compose logs 2>&1 | grep -c "database is locked")
[ "$n" -eq 0 ] && ok "no \"database is locked\" in any container" || bad "\"database is locked\" x$n across containers (docker compose logs | grep -B2 locked)"
logs=$(docker compose logs chatpsa 2>&1)
for pattern in "set_setting error" "seed_app_settings FAILED" "Startup table check skipped" "Worker failed to boot"; do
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
    docker run --rm -e PYTHONDONTWRITEBYTECODE=1 -e ANTHROPIC_API_KEY=test \
         -e CW_DB_PATH=/tmp/t/cw_data.db -v "$PWD":/src:ro -w /src --entrypoint sh "$img" \
         -c 'mkdir -p /tmp/t && pip install -q pytest >/dev/null 2>&1 || exit 99
             python -m pytest -q -p no:cacheprovider tests > /tmp/t/out 2>&1; rc=$?
             tail -3 /tmp/t/out; exit $rc'
    case $? in
      0)  ok "unit tests passed (summary above)";;
      99) warn "could not install pytest in the test container (no internet?); unit tests skipped";;
      *)  bad "unit tests failed (summary above)";;
    esac
  fi
fi

if [ "$RUN_PROMPTS" = 1 ]; then
  head_ "Chat prompts (real model and data; a few minutes per run)"
  # Transcripts hold client names and ticket content: keep them private and
  # out of the repo.
  dir="$HOME/chatpsa-prompt-checks"; mkdir -p "$dir"; chmod 700 "$dir"
  TRANSCRIPT="$dir/$(date +%Y%m%d-%H%M%S).md"; : > "$TRANSCRIPT"; chmod 600 "$TRANSCRIPT"
  tally < <(docker compose exec -T -u appuser -e PROMPT_REPEAT="$REPEAT" -e PROMPT_COMPANY="$COMPANY" \
              chatpsa python - < scripts/prompt_check.py 2>&1)
  echo "  info  transcript: $TRANSCRIPT"
fi

echo
echo "Summary: $PASS passed, $WARN warnings, $FAIL failed, $REVIEW to review"
[ -n "$TRANSCRIPT" ] && echo "Transcript for review: $TRANSCRIPT"
[ "$FAIL" -eq 0 ]
