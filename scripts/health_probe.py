"""پروب سلامت ۲۴/۷: بررسی ورودی‌ها، ثبت heartbeat اتمی و تشخیص توقف ناگهانی.

python scripts/health_probe.py --soft
python scripts/health_probe.py --check-stale 900
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import resilience  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--soft", action="store_true", help="حتی در صورت هشدار، کد خروج ۰ بده")
    parser.add_argument(
        "--check-stale", type=int, default=0, help="اگر heartbeat قدیمی‌تر از این ثانیه باشد، کد ۱"
    )
    parser.add_argument("--token-env", default=os.getenv("BOT_TOKEN_ENV", "TELEGRAM_BOT_TOKEN"))
    args = parser.parse_args()

    logger = resilience.StructuredLogger()
    if args.check_stale > 0:
        # heartbeat قدیمی یعنی نمونهٔ ربات معلق/مرده است؛ این حالت باید شکست
        # گزارش شود، نه اینکه فقط یک لاگ بی‌اثر ثبت شود.
        if resilience.is_heartbeat_stale(max_age_seconds=args.check_stale):
            logger.log("heartbeat_stale", "ERROR", max_age_seconds=args.check_stale)
            return 1
        logger.log("heartbeat_fresh", "INFO", max_age_seconds=args.check_stale)

    status = resilience.health_check(
        ROOT,
        token_env=args.token_env,
        ollama_host=os.getenv("OLLAMA_HOST"),
        logger=logger,
    )
    return 0 if (status.ok or args.soft) else 1


if __name__ == "__main__":
    raise SystemExit(main())
