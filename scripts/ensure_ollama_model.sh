#!/usr/bin/env bash
# آماده‌سازی سرویس Ollama و مدل انتخاب‌شده؛ قابل استفاده روی runner مهمان یا شخصی.
#
# متغیرها:
#   MODEL_NAME       نام مدل در Ollama             (قابل تنظیم)
#   OLLAMA_HOST      آدرس Ollama                   (پیش‌فرض: http://127.0.0.1:11434)
#   OLLAMA_KEEP_ALIVE مدت نگه‌داشتن مدل در حافظه  (پیش‌فرض: 6h)
#   MIN_MEMORY_GIB   حداقل RAM/VRAMGiB            (پیش‌فرض: 6)
#   MIN_DISK_GIB     فضای آزاد برای دانلود مدل    (پیش‌فرض: 8)
#   SKIP_HARDWARE_CHECK=1  عبور از بررسی RAM/VRAM

set -euo pipefail

MODEL_NAME="${MODEL_NAME:-gemma3:4b}"
OLLAMA_HOST="${OLLAMA_HOST:-http://127.0.0.1:11434}"
OLLAMA_KEEP_ALIVE="${OLLAMA_KEEP_ALIVE:-6h}"
MIN_MEMORY_GIB="${MIN_MEMORY_GIB:-6}"
MIN_DISK_GIB="${MIN_DISK_GIB:-8}"
OLLAMA_LOG="${OLLAMA_LOG:-/tmp/amoozesh-ollama.log}"

info() { printf 'ℹ️  %s\n' "$*"; }
fail() {
  printf '::error::%s\n' "$*" >&2
  exit 1
}

command -v curl >/dev/null 2>&1 || fail "curl روی runner پیدا نشد."

# اگر Ollama نصب نیست، روی لینوکس خودکار نصب می‌شود (مثل runner مهمان GitHub).
if ! command -v ollama >/dev/null 2>&1; then
  if [ "$(uname -s)" = "Linux" ]; then
    info "Ollama نصب نیست؛ در حال نصب…"
    timeout 300 bash -c 'curl -fsSL --max-time 120 https://ollama.com/install.sh | sh' || fail \
      "نصب خودکار Ollama ناموفق بود. آن را دستی نصب کن: https://ollama.com/download"
  else
    fail "Ollama روی این سیستم نصب نیست. ابتدا Ollama را نصب و سرویس آن را راه‌اندازی کن."
  fi
fi
command -v ollama >/dev/null 2>&1 || fail "Ollama بعد از نصب پیدا نشد."

# ---------------------------------------------------------------- سخت‌افزار

memory_gib() {
  case "$(uname -s)" in
    Darwin)
      sysctl -n hw.memsize 2>/dev/null | awk '{printf "%d", $1 / 1024 / 1024 / 1024}'
      ;;
    Linux)
      awk '/MemTotal/ {printf "%d", $2 / 1024 / 1024}' /proc/meminfo
      ;;
    *)
      printf '0'
      ;;
  esac
}

if [ "${SKIP_HARDWARE_CHECK:-0}" != "1" ]; then
  available_gib="$(memory_gib)"
  # روی سیستم با GPU، VRAM جداگانه سنجیده می‌شود؛ حافظه‌ی یکپارچه‌ی مک همین‌جاست.
  if command -v nvidia-smi >/dev/null 2>&1; then
    vram_gib="$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>/dev/null \
      | awk 'BEGIN {max=0} {if ($1+0 > max) max=$1+0} END {printf "%d", max / 1024}')"
    if [ "${vram_gib:-0}" -gt "$available_gib" ]; then
      available_gib="$vram_gib"
    fi
  fi
  if [ "$available_gib" -lt "$MIN_MEMORY_GIB" ]; then
    fail "حافظه‌ی قابل استفاده ${available_gib}GiB است؛ برای مدل «$MODEL_NAME» حداقل ${MIN_MEMORY_GIB}GiB تنظیم شده. روی runner مناسب‌تر اجرا کن یا SKIP_HARDWARE_CHECK=1 بگذار."
  fi
  info "حافظه‌ی قابل استفاده: ${available_gib}GiB"
fi

# ---------------------------------------------------------------- سرویس Ollama

if ! curl -fsS --max-time 5 "$OLLAMA_HOST/api/tags" >/dev/null 2>&1; then
  info "Ollama در $OLLAMA_HOST پاسخ نمی‌دهد؛ در حال راه‌اندازی…"
  nohup ollama serve >"$OLLAMA_LOG" 2>&1 &
  ready=0
  for _ in $(seq 1 60); do
    if curl -fsS --max-time 5 "$OLLAMA_HOST/api/tags" >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 2
  done
  if [ "$ready" != "1" ]; then
    tail -30 "$OLLAMA_LOG" 2>/dev/null || true
    fail "سرویس Ollama بالا نیامد."
  fi
fi
info "سرویس Ollama در $OLLAMA_HOST در دسترس است."

# ------------------------------------------------------------------- مدل

# `ollama show` نام بدون تگ و `:latest` را یکسان می‌بیند؛ بنابراین نیازی به
# تطبیق دستی رشته‌ها یا دانلود دوباره‌ی مدل در هر اجرا نیست.
if ollama show "$MODEL_NAME" >/dev/null 2>&1; then
  info "مدل «$MODEL_NAME» از قبل روی runner موجود است؛ دانلودی لازم نیست."
else
  model_dir="${OLLAMA_MODELS:-$HOME/.ollama/models}"
  mkdir -p "$model_dir"
  free_gib="$(df -Pk "$model_dir" | awk 'NR==2 {printf "%d", $4 / 1024 / 1024}')"
  if [ "$free_gib" -lt "$MIN_DISK_GIB" ]; then
    fail "فضای آزاد ${free_gib}GiB است؛ برای دانلود «$MODEL_NAME» حداقل ${MIN_DISK_GIB}GiB لازم است."
  fi
  info "دانلود یک‌باره‌ی «$MODEL_NAME» شروع شد (فضای آزاد: ${free_gib}GiB)…"
  # پاسخ‌های موقت CDN/HF (مثلاً «http: no Location header in response») گاهی پس از
  # دانلود کامل بلاب در مرحله‌ی manifest رخ می‌دهند؛ تلاش دوباره بدون دانلود دوباره‌ی بلاب
  # معمولاً کافی است.
  pull_ok=0
  for attempt in 1 2 3; do
    if timeout 840 ollama pull "$MODEL_NAME"; then
      pull_ok=1
      break
    fi
    if [ "$attempt" -lt 3 ]; then
      info "تلاش دانلود #$attempt ناموفق بود؛ $attempt ثانیه دیگر تلاش دوباره می‌شود…"
      sleep "$attempt"
    fi
  done
  if [ "$pull_ok" != "1" ]; then
    fail "دانلود مدل «$MODEL_NAME» ناموفق بود یا بیش از حد طول کشید."
  fi
  ollama show "$MODEL_NAME" >/dev/null 2>&1 || fail \
    "مدل «$MODEL_NAME» بعد از دانلود در Ollama دیده نمی‌شود."
fi

# --------------------------------------------------------------- گرم‌کردن

# دانلود شدن مدل کافی نیست: تا اولین درخواست، وزن‌ها در RAM نیستند و اولین
# کاربر باید چند دقیقه منتظر بماند. یک درخواست کوتاه با keep_alive مدل را
# دقیقاً همان‌طور که ربات استفاده می‌کند آماده می‌کند و خطای آن باید بلند باشد.
WARMUP_LOG="${WARMUP_LOG:-/tmp/amoozesh-warmup.log}"
payload=$(printf '{"model":"%s","prompt":"سلام","stream":false,"keep_alive":"%s","options":{"num_predict":8,"num_ctx":512}}' \
  "$MODEL_NAME" "$OLLAMA_KEEP_ALIVE")

warmed=0
for attempt in 1 2 3; do
  code=$(curl -s -o "$WARMUP_LOG" -w '%{http_code}' --max-time 600 \
    -H 'Content-Type: application/json' -d "$payload" "$OLLAMA_HOST/api/generate" || true)
  if [ "$code" = "200" ]; then
    warmed=1
    break
  fi
  info "گرم‌کردن مدل تلاش #$attempt ناموفق بود (HTTP ${code:-بدون پاسخ})؛ ۳ ثانیه بعد تلاش دوباره…"
  sleep 3
done
if [ "$warmed" != "1" ]; then
  [ -s "$WARMUP_LOG" ] && tail -5 "$WARMUP_LOG"
  fail "مدل «$MODEL_NAME» دانلود شد ولی در حافظه بارگذاری نشد."
fi
info "مدل «$MODEL_NAME» در حافظه گرم شد (keep_alive=$OLLAMA_KEEP_ALIVE)."

# تأیید نهایی: مدل باید در فهرست مدل‌های بارگذاری‌شده باشد. اگر نبود فقط
# هشدار می‌دهیم؛ دانلود و گرم‌کردن موفق بوده و ربات خودش دوباره بارگذاری می‌کند.
if curl -fsS --max-time 10 "$OLLAMA_HOST/api/ps" 2>/dev/null | grep -Fq "\"$MODEL_NAME\""; then
  info "مدل «$MODEL_NAME» در /api/ps دیده می‌شود؛ آماده‌ی پاسخ‌دهی است."
else
  printf '::warning::مدل «%s» در /api/ps دیده نشد؛ ربات در اولین درخواست دوباره بارگذاری می‌کند.\n' "$MODEL_NAME"
fi
