#!/bin/bash
# ============================================================
# self_healing_watchdog.sh — fully autonomous self-healing watchdog
# Compatible with macOS bash 3.2 (no associative arrays)
# ============================================================

BASE_DIR="/Users/prasadkanade/Documents/Prasad Kanade/Job Hunt Tracker"
LOG="$BASE_DIR/.local/watchdog.log"
ALERT_LOG="$BASE_DIR/.local/watchdog_alerts.log"
LOCAL="$BASE_DIR/.local"
SCRIPTS="$BASE_DIR/scripts"
mkdir -p "$LOCAL"

if [[ -f "$LOG" ]] && [[ $(stat -f%z "$LOG" 2>/dev/null || echo 0) -gt 512000 ]]; then
    mv "$LOG" "${LOG}.$(date +%Y%m%d)"
    find "$LOCAL" -name "watchdog.log.*" -mtime +7 -delete
fi

log()   { echo "  $1" >> "$LOG"; }
send_alert() { alert "$1 - $2"; }

alert() {
    echo "[$(date)] $1" >> "$ALERT_LOG"
    osascript -e "display notification \"$1\" with title \"Job Tracker Watchdog\" sound name \"Basso\"" 2>/dev/null
}

echo "" >> "$LOG"
echo "=== Watchdog $(date) ===" >> "$LOG"

NOW=$(date +%s)
FAILURES=0
RESTARTS=0

# Jobs: "health_name|cron_runner_module|max_age_sec"
# No launchd labels — scheduler daemon owns all jobs now
# Watchdog just re-runs via cron_runner.sh if stale/failed
JOBS=(
    "aggregator|aggregator|28800"
    "send_scheduled|scripts/send_scheduled|86400"
    "process_bounces|scripts/process_bounces|3600"
    "nightly_digest|scripts/nightly_digest|108000"
    "outreach|outreach|108000"
    "cleanup_not_applied|scripts/cleanup_not_applied|108000"
    "build_auto_blacklist|scripts/build_auto_blacklist|108000"
    "retry_simplify|scripts/retry_simplify|108000"
)

# Not every failure is worth retrying.
classify_failure() {
    local name=$1
    local newest tail_txt
    newest=$(ls -t "$LOCAL/cron_logs/${name}_"*.log 2>/dev/null | head -1)
    [[ -z "$newest" ]] && { echo "unknown"; return; }
    tail_txt=$(tail -40 "$newest" 2>/dev/null)
    case "$tail_txt" in
        *"token expired"*|*"invalid_grant"*|*"API_KEY_INVALID"*|\
        *"401 Unauthorized"*|*"403 Forbidden"*|*"No such file or directory"*|\
        *"ModuleNotFoundError"*|*"SyntaxError"*|*"ImportError"*)
            echo "unfixable" ;;
        *"ReadTimeout"*|*"ConnectionError"*|*"Max retries"*|*"429"*|\
        *"503"*|*"Connection reset"*)
            echo "transient" ;;
        *)  echo "unknown" ;;
    esac
}

failure_summary() {
    local name=$1 newest
    newest=$(ls -t "$LOCAL/cron_logs/${name}_"*.log 2>/dev/null | head -1)
    [[ -z "$newest" ]] && { echo "no log"; return; }
    grep -hoE "token expired[^\"]*|API_KEY_INVALID|No such file or directory|ModuleNotFoundError: [^ ]*|401 Unauthorized|403 Forbidden" \
        "$newest" 2>/dev/null | tail -1 || echo "exit $EXIT_CODE, see the log"
}

auto_fix_pycache() {
    find "$BASE_DIR/scripts/__pycache__" "$BASE_DIR/outreach/__pycache__" "$BASE_DIR/aggregator/__pycache__" \
         -name "*.pyc" -mtime +1 -delete 2>/dev/null
    log "  [autofix] Cleared stale .pyc files"
}

restart_agent() {
    # No-op: launchd labels no longer used.
    # Jobs are re-run directly via cron_runner.sh below.
    log "  [restart] (launchd restart disabled — scheduler daemon owns jobs)"
}

for JOB_DEF in "${JOBS[@]}"; do
    HEALTH_NAME=$(echo "$JOB_DEF" | cut -d'|' -f1)
    CRON_MODULE=$(echo "$JOB_DEF" | cut -d'|' -f2)
    MAX_AGE=$(echo "$JOB_DEF"| cut -d'|' -f3)
    # Strip scripts/ prefix for health file name (matches cron_runner.sh basename behavior)
    HEALTH_FILE="$LOCAL/health_${HEALTH_NAME}.json"

    if [[ ! -f "$HEALTH_FILE" ]]; then
        log "[$HEALTH_NAME] No health file yet"
        continue
    fi

    EXIT_CODE=$(python3 -c "import json; d=json.load(open('$HEALTH_FILE')); print(d.get('exit_code','?'))" 2>/dev/null)
    LAST_RUN=$(python3  -c "import json; d=json.load(open('$HEALTH_FILE')); print(d.get('last_run',''))" 2>/dev/null)
    DURATION=$(python3  -c "import json; d=json.load(open('$HEALTH_FILE')); print(d.get('duration_seconds','?'))" 2>/dev/null)
    FILE_MOD=$(stat -f %m "$HEALTH_FILE" 2>/dev/null || echo 0)
    FILE_AGE=$(( NOW - FILE_MOD ))

    log "[$HEALTH_NAME] exit=$EXIT_CODE age=${FILE_AGE}s dur=${DURATION}s last=$LAST_RUN"

    if [[ "$EXIT_CODE" != "0" && "$EXIT_CODE" != "?" ]]; then
        FAILURES=$((FAILURES + 1))
        KIND=$(classify_failure "$HEALTH_NAME")
        ATT_FILE="$LOCAL/retry_attempts_${HEALTH_NAME}"
        ATTEMPTS=$(cat "$ATT_FILE" 2>/dev/null || echo 0)

        if [[ "$KIND" == "unfixable" ]]; then
            # An expired credential, a missing file or a bad import does
            # not heal by running again. The MS token died at 15:12 on
            # 27 Nov and this re-ran process_bounces 68 times. Alert once,
            # then stay quiet until a human fixes it.
            FLAG="$LOCAL/needs_human_${HEALTH_NAME}"
            if [[ ! -f "$FLAG" ]]; then
                log "  ⛔ NEEDS A HUMAN — $(failure_summary "$HEALTH_NAME")"
                alert "$HEALTH_NAME needs you: $(failure_summary "$HEALTH_NAME")"
                date +%s > "$FLAG"
            else
                log "  ⛔ still broken, waiting for a human (alerted $(( (NOW - $(cat "$FLAG")) / 3600 ))h ago)"
            fi
        elif [[ "$ATTEMPTS" -ge 5 ]]; then
            log "  ⚠ gave up after $ATTEMPTS retries ($KIND)"
            alert "$HEALTH_NAME failed $ATTEMPTS times - giving up"
        else
            # Back off: retry on attempt 1, 2, 4, 8... not every 30 min.
            DUE=1
            [[ "$ATTEMPTS" -gt 0 ]] && DUE=$(( ATTEMPTS % 2 ))
            if [[ "$ATTEMPTS" -le 1 ]] || [[ "$DUE" -eq 0 ]]; then
                log "  ⚠ $KIND failure — retry $((ATTEMPTS + 1)) of 5"
                auto_fix_pycache
                sleep 2
                bash "$SCRIPTS/cron_runner.sh" "$CRON_MODULE" >> "$LOG" 2>&1 &
            else
                log "  ⚠ $KIND failure — backing off, attempt $ATTEMPTS"
            fi
            echo $((ATTEMPTS + 1)) > "$ATT_FILE"
        fi
    else
        # a clean run clears both the counter and the human flag
        rm -f "$LOCAL/retry_attempts_${HEALTH_NAME}" \
              "$LOCAL/needs_human_${HEALTH_NAME}" 2>/dev/null
    fi

    if [[ $FILE_AGE -gt $MAX_AGE ]]; then
        log "  ⚠ STALE — ${FILE_AGE}s — re-running $HEALTH_NAME"
        auto_fix_pycache
        sleep 2
        bash "$SCRIPTS/cron_runner.sh" "$CRON_MODULE" >> "$LOG" 2>&1 &
    fi
done

# ── stalled run detector ────────────────────────────────────────────────────
# The health file checks above only see a run that FINISHED. A run that hangs
# never writes one, so it was invisible here: on 1 Nov the aggregator sat for
# 14.5 hours holding the lock while this watchdog ran 29 times and did
# nothing. The in process watchdog warns but does not kill, and the timeout
# wrapper cannot fire because its alarm does not advance while the laptop
# sleeps.
#
# Log file mtime is the honest progress signal. These modules log constantly,
# so 45 minutes of silence from a live process means it is stuck.
STALL_SECONDS=2700

# Sleep awareness. The detector judged log silence by wall clock, and this
# laptop suspends constantly: on 14 Nov an aggregator run logged
# "active 73s, slept 7181s" and was killed as hung while it was simply
# asleep. 18 healthy runs were killed in 48 hours, and each kill made the
# watchdog re-run the job, which is the re-run storm.
#
# The watchdog runs every 30 minutes. If the gap since its OWN last run is
# much larger than that, the machine slept and log silence proves nothing,
# so skip the kill for one round. A genuinely hung process is still silent
# 30 minutes later, when the gap is normal again.
WDOG_INTERVAL=1800
WDOG_LAST="$LOCAL/watchdog_last_run"
WDOG_GAP=-1
if [[ -f "$WDOG_LAST" ]]; then
    _prev=$(cat "$WDOG_LAST" 2>/dev/null || echo 0)
    [[ "$_prev" -gt 0 ]] && WDOG_GAP=$(( NOW - _prev ))
fi
echo "$NOW" > "$WDOG_LAST" 2>/dev/null
MACHINE_SLEPT=0
if [[ "$WDOG_GAP" -gt 0 ]] && [[ "$WDOG_GAP" -gt $(( WDOG_INTERVAL * 3 / 2 )) ]]; then
    MACHINE_SLEPT=1
    log "  [stall] watchdog itself was away ${WDOG_GAP}s - machine slept, no kills this round"
fi

check_stalled() {
    local module=$1 pattern=$2
    local newest pids age
    newest=$(ls -t "$LOCAL/cron_logs/${module}_"*.log 2>/dev/null | head -1)
    [[ -z "$newest" ]] && return
    pids=$(pgrep -f "$pattern" 2>/dev/null)
    [[ -z "$pids" ]] && return
    age=$(( NOW - $(stat -f %m "$newest" 2>/dev/null || echo "$NOW") ))
    # Two clean observations in a row before a kill. One round of grace was
    # not enough: after a wake the log is still hours old because that
    # silence happened during sleep, so the next round killed anyway. Any
    # sleep resets the count, so a kill needs sustained silence while the
    # machine was demonstrably awake.
    STRIKE_FILE="$LOCAL/stall_strikes_${module}"
    if [[ "$MACHINE_SLEPT" -eq 1 ]]; then
        rm -f "$STRIKE_FILE" 2>/dev/null
        log "  [stall] $module silent ${age}s but the machine slept - counter reset"
        return
    fi
    if [[ $age -lt $STALL_SECONDS ]]; then
        rm -f "$STRIKE_FILE" 2>/dev/null
        log "  [stall] $module ok, wrote ${age}s ago"
        return
    fi
    STRIKES=$(( $(cat "$STRIKE_FILE" 2>/dev/null || echo 0) + 1 ))
    echo "$STRIKES" > "$STRIKE_FILE" 2>/dev/null
    if [[ "$STRIKES" -lt 2 ]]; then
        log "  [stall] $module silent ${age}s - strike $STRIKES of 2, watching"
        return
    fi
    rm -f "$STRIKE_FILE" 2>/dev/null
    if true; then
        log "  [stall] $module silent ${age}s while running - killing $pids"
        alert "$module hung ${age}s - killed so the next run can start"
        # shellcheck disable=SC2086
        kill $pids 2>/dev/null
        sleep 5
        pids=$(pgrep -f "$pattern" 2>/dev/null)
        # shellcheck disable=SC2086
        [[ -n "$pids" ]] && kill -9 $pids 2>/dev/null
        rm -f "$LOCAL/${module}.lock" 2>/dev/null
    elif [[ $age -ge $STALL_SECONDS ]]; then
        log "  [stall] $module silent ${age}s but the machine slept - leaving it"
    else
        log "  [stall] $module ok, wrote ${age}s ago"
    fi
}

log "[stall] Checking for hung runs..."
check_stalled "aggregator" "python3 -m aggregator"
check_stalled "outreach" "python3 -m outreach"
check_stalled "send_scheduled" "send_scheduled.py"
check_stalled "cleanup_not_applied" "cleanup_not_applied.py"

# Docker/Reacher check
log "[docker] Checking Reacher..."
if docker ps 2>/dev/null | grep -q "reacher"; then
    log "[docker] Reacher ✓ running"
else
    log "[docker] Reacher ✗ NOT running — attempting restart"
    alert "Reacher Docker down — auto-starting"
    if docker info >/dev/null 2>&1; then
        cd "$BASE_DIR" && docker compose up -d >> "$LOG" 2>&1
        sleep 5
        docker ps 2>/dev/null | grep -q "reacher" && log "[docker] Reacher restarted ✓" || \
            { log "[docker] Reacher restart failed"; alert "Reacher restart FAILED — check manually"; }
    else
        open -a Docker 2>/dev/null
        sleep 30
        docker info >/dev/null 2>&1 && cd "$BASE_DIR" && docker compose up -d >> "$LOG" 2>&1 && \
            log "[docker] Docker + Reacher started ✓" || \
            { log "[docker] Docker failed to start"; alert "Docker failed — open manually"; }
    fi
fi

# ── Jobright cookie freshness check ──
log "[jobright] Checking cookie freshness..."
JOBRIGHT_COOKIES=$(python3 -c "
import json, os, time
f = os.path.join('.local', 'jobright_cookies.json')
if not os.path.exists(f):
    print('missing')
else:
    try:
        data = json.load(open(f))
        saved = data.get('saved_at', 0)
        age_days = (time.time() - saved) / 86400
        if age_days > 25:
            print('stale:' + str(int(age_days)))
        else:
            print('ok:' + str(int(age_days)))
    except Exception:
        print('error')
" 2>/dev/null)

if [[ "$JOBRIGHT_COOKIES" == missing ]]; then
    send_alert "Jobright cookies missing" "jobright_cookies.json not found — Jobright source will fail. Please log in and refresh cookies."
    log "[jobright] ⚠ cookies MISSING"
elif [[ "$JOBRIGHT_COOKIES" == stale:* ]]; then
    AGE="${JOBRIGHT_COOKIES#stale:}"
    send_alert "Jobright cookies stale (${AGE}d)" "Jobright cookies are ${AGE} days old. Please refresh them soon — it is your best source at 27% valid rate."
    log "[jobright] ⚠ cookies STALE (${AGE}d)"
elif [[ "$JOBRIGHT_COOKIES" == ok:* ]]; then
    log "[jobright] ✓ cookies fresh (${JOBRIGHT_COOKIES#ok:}d)"
fi

# MS token check
# MS token check
log "[token] Checking MS token validity..."
TOKEN_FILE="$LOCAL/ms_token.json"
if [[ -f "$TOKEN_FILE" ]]; then
    # Actually verify token is valid, not just file age (file updates every ~1hr on refresh)
    TOKEN_VALID=$(python3 -c "
import json, sys, os
sys.path.insert(0, '$BASE_DIR')
try:
    import msal
    from outreach.outreach_config import MS_CLIENT_ID, MS_AUTHORITY, MS_SCOPES, MS_TOKEN_FILE
    cache = msal.SerializableTokenCache()
    cache.deserialize(open(MS_TOKEN_FILE).read())
    app = msal.PublicClientApplication(MS_CLIENT_ID, authority=MS_AUTHORITY, token_cache=cache)
    accts = app.get_accounts()
    result = app.acquire_token_silent(MS_SCOPES, account=accts[0]) if accts else None
    print('valid' if result and 'access_token' in result else 'expired')
except Exception as e:
    print('error')
" 2>/dev/null)
    if [[ "$TOKEN_VALID" == "valid" ]]; then
        log "[token] MS token ✓ valid"
    elif [[ "$TOKEN_VALID" == "expired" ]]; then
        log "[token] ⚠ MS token EXPIRED — run: python3 scripts/test_ms_auth.py"
        alert "MS token expired — run test_ms_auth.py"
    else
        log "[token] ⚠ Could not verify MS token"
    fi
else
    log "[token] ⚠ No MS token file found"
    alert "MS token missing — run: python3 scripts/test_ms_auth.py"
fi

log ""
log "Summary: $FAILURES failure(s), $RESTARTS restart(s)"
log "=== Watchdog done ==="

# Trim log to 1000 lines
if [[ -f "$LOG" ]]; then
    LINES=$(wc -l < "$LOG")
    if [[ $LINES -gt 1000 ]]; then
        tail -800 "$LOG" > "${LOG}.tmp" && mv "${LOG}.tmp" "$LOG"
    fi
fi
