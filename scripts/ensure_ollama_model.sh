#!/usr/bin/env bash
# آماده‌سازی Ollama و مدل محلی روی self-hosted runner.
#
# این اسکریپت عمداً از کش GitHub Actions استفاده نمی‌کند: مدل Inkling 2 Mini
# حدود ۲۰ گیگابایت است و باید فقط یک‌بار در پوشه‌ی دائمی Ollama روی runner
# دانلود شود. اجراهای بعدی فقط وجود آن را بررسی می‌کنند.
#
# متغیرها:
#   MODEL_NAME       نام مدل در Ollama             (پیش‌فرض: inkling-2-mini)
#   OLLAMA_HOST      آدرس Ollama                   (پیش‌فرض: http://127.0.0.1:11434)
#   MIN_MEMORY_GIB   حداقل RAM/VRAMGiB            (پیش‌فرض: 30)
#   MIN_DISK_GIB     فضای آزاد برای دانلود مدل    (پیش‌فرض: 22)
#   SKIP_HARDWARE_CHECK=1  عبور از بررسی RAM/VRAM (برای کوانتیزیشن‌های کوچک‌تر)

set -euo pipefail

MODEL_NAME="${MODEL_NAME:-inkling-2-mini}"
OLLAMA_HOST="${OLLAMA_HOST:-http://127.0.0.1:11434}"
MIN_MEMORY_GIB="${MIN_MEMORY_GIB:-30}"
MIN_DISK_GIB="${MIN_DISK_GIB:-22}"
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
    fail "حافظه‌ی قابل استفاده ${available_gib}GiB است؛ برای Inkling 2 Mini حداقل ${MIN_MEMORY_GIB}GiB لازم است. روی runner مناسب‌تر اجرا کن یا SKIP_HARDWARE_CHECK=1 بگذار."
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

# `ollama show` نام بدون تگ و `:latest` را یکسان می‌بیند؛ بنابراین نیازی به
# تطبیق دستی رشته‌ها یا دانلود دوباره‌ی مدل در هر اجرا نیست.
if ollama show "$MODEL_NAME" >/dev/null 2>&1; then
  info "مدل «$MODEL_NAME» از قبل روی runner موجود است؛ دانلودی لازم نیست."
  exit 0
fi

# ---------------------------------------------------------------- دانلود یک‌باره

model_dir="${OLLAMA_MODELS:-$HOME/.ollama/models}"
mkdir -p "$model_dir"
free_gib="$(df -Pk "$model_dir" | awk 'NR==2 {printf "%d", $4 / 1024 / 1024}')"
if [ "$free_gib" -lt "$MIN_DISK_GIB" ]; then
  fail "فضای آزاد ${free_gib}GiB است؛ برای دانلود Inkling 2 Mini حداقل ${MIN_DISK_GIB}GiB لازم است."
fi
info "دانلود یک‌باره‌ی «$MODEL_NAME» شروع شد (فضای آزاد: ${free_gib}GiB)…"
timeout 600 ollama pull "$MODEL_NAME" || fail "دانلود مدل «$MODEL_NAME» ناموفق بود یا بیش از حد طول کشید."

ollama show "$MODEL_NAME" >/dev/null 2>&1 || fail \
  "مدل «$MODEL_NAME» بعد از دانلود در Ollama دیده نمی‌شود."
info "مدل «$MODEL_NAME» آماده است."