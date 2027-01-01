#!/usr/bin/env bash
# Supervisor for one GitHub Actions job (best effort, not an uptime guarantee).
# Setup time and the shutdown grace period count toward the job's six-hour cap.
# Unexpected failures are retried; a clean stop hands over to the next workflow.

set -u

BOT_RUN_MINUTES="${BOT_RUN_MINUTES:-325}"
BOT_JOB_MINUTES="${BOT_JOB_MINUTES:-345}"
SHUTDOWN_GRACE_SECONDS="${SHUTDOWN_GRACE_SECONDS:-600}"
CHECK_UPDATES="${CHECK_UPDATES:-1}"

log() { printf '%s [supervisor] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
for value in "$BOT_RUN_MINUTES" "$BOT_JOB_MINUTES" "$SHUTDOWN_GRACE_SECONDS"; do
  if ! [[ "$value" =~ ^[0-9]+$ ]]; then
    log "مدت اجرا یا مهلت خاموشی معتبر نیست."
    exit 1
  fi
done
# Interpret values as decimal, even if an operator supplies leading zeros.
BOT_RUN_MINUTES=$(( 10#$BOT_RUN_MINUTES ))
BOT_JOB_MINUTES=$(( 10#$BOT_JOB_MINUTES ))
SHUTDOWN_GRACE_SECONDS=$(( 10#$SHUTDOWN_GRACE_SECONDS ))
if [ "$BOT_RUN_MINUTES" -eq 0 ] || [ "$BOT_JOB_MINUTES" -eq 0 ]; then
  log "مدت اجرای ربات و job باید بزرگ‌تر از صفر باشد."
  exit 1
fi

job_start="${JOB_STARTED_AT:-$(date +%s)}"
if ! [[ "$job_start" =~ ^[0-9]+$ ]]; then
  log "زمان شروع job معتبر نیست."
  exit 1
fi
job_deadline=$(( 10#$job_start + BOT_JOB_MINUTES * 60 ))
attempt=0
backoff=5

remote_changed() {
  [ "$CHECK_UPDATES" = "1" ] || return 1
  [ -n "${GITHUB_SHA:-}" ] || return 1
  [ "${GITHUB_REF_NAME:-}" = "main" ] || return 1
  local remote
  remote=$(timeout 30 git ls-remote origin refs/heads/main 2>/dev/null | cut -f1)
  [ -n "$remote" ] && [ "$remote" != "$GITHUB_SHA" ]
}

while :; do
  now=$(date +%s)
  remaining=$(( job_deadline - now ))
  # Reserve the *whole* shutdown grace period before the job deadline, so a
  # request already in progress has a chance to finish before the next run.
  run_minutes=$(( (remaining - SHUTDOWN_GRACE_SECONDS) / 60 ))
  if [ "$run_minutes" -lt 1 ]; then
    log "زمان کافی برای اجرای ربات باقی نمانده؛ خروج تمیز."
    exit 0
  fi
  [ "$run_minutes" -gt "$BOT_RUN_MINUTES" ] && run_minutes=$BOT_RUN_MINUTES

  if [ "${KNOWLEDGE_SOURCE:-drive}" = "drive" ] && \
     [ ! -s "${DRIVE_KNOWLEDGE_PATH:-knowledge/drive_knowledge.txt}" ]; then
    log "نسخهٔ دانش‌نامه وجود ندارد؛ از دادهٔ قدیمی استفاده نمی‌شود."
    exit 1
  fi
  if remote_changed; then
    log "کامیت تازه روی main پیدا شد؛ اجرای بعدی نسخهٔ جدید را می‌گیرد."
    exit 0
  fi

  attempt=$(( attempt + 1 ))
  log "شروع تلاش #$attempt — ربات حداکثر $run_minutes دقیقه polling می‌کند."
  python scripts/health_probe.py --soft >/dev/null 2>&1 || true

  # auto_stop runs only after Telegram initialization succeeds. Bound the whole
  # process as well, so repeated initialization failures cannot miss rotation.
  # SIGTERM asks python-telegram-bot to shut down; kill after 30s if it hangs.
  attempt_timeout=$(( run_minutes * 60 + SHUTDOWN_GRACE_SECONDS ))
  RUN_DURATION_MINUTES="$run_minutes" timeout --signal=TERM --kill-after=30 "${attempt_timeout}s" \
    python EntekhabVahedBot.py
  code=$?
  if [ "$code" -eq 0 ]; then
    log "ربات تمیز متوقف شد؛ اجرای بعدی صف می‌شود."
    exit 0
  fi
  if [ "$code" -eq 124 ]; then
    log "مهلت فرایند تمام شد؛ اجرای بعدی صف می‌شود."
    exit 0
  fi

  log "ربات با کد $code خارج شد؛ $backoff ثانیه دیگر دوباره تلاش می‌کنم."
  sleep "$backoff"
  backoff=$(( backoff * 2 ))
  [ "$backoff" -gt 120 ] && backoff=120
done
