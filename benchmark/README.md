# سنجش کیفیت (روی دادهٔ محلی، آفلاین)

## ۱) مقایسهٔ Teacher Model — استخراج ادعا (`teacher_bench.py`)
مجموعهٔ ثابت ۱۲ بستر مکالمهٔ واقعی از `result.json` (`teacher_golden.json`)؛
نتیجهٔ اجرا: `teacher_results.json`.

| مدل | JSON معتبر | بازیابی ادعا | دقت پرسش خالی | جنبه | قطبیت | منبع | فارسی | عدد ساختگی | PII | توکن | تأخیر/پیام | امتیاز |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `qwen3.5:4b` | 1.00 | 0.78 | 1.00 | 0.67 | 0.67 | 0.44 | 1.00 | 0 | 0 | 10,571 | 3.91s | **0.71** |
| `jingyaogong/minimind-3:latest` (64M) | 1.00 | 0.00 | 1.00 | 0.00 | 0.00 | 0.00 | 0.00 | 0 | 0 | 30,871 | 1.11s | 0.15 |
| `jingyaogong/minimind-3-moe:latest` (198M) | 1.00 | 0.00 | 1.00 | 0.00 | 0.00 | 0.00 | 0.00 | 0 | 0 | 30,871 | 1.10s | 0.15 |

**تصمیم:** تنها `qwen3.5:4b` برای استخراج ادعای فارسی قابل اعتماد است؛ دو مدل کوچک‌تر
حتی JSON ساختاریافتهٔ فارسی تولید نکرده و تمام خروجی آن‌ها رد شد. تلاش برای نصب
تگ `gemma3:2b` در Ollama وجود ندارد (`pull model manifest: file does not exist`)؛
همین خطا علت اصلی Persian ضعیف و سقوط به پاسخ سریع در استقرارهای نخست بود.
تگ‌های رسمی `gemma3:4b` و `qwen3:8b` روی runner GitHub Actions با موفقیت دانلود می‌شوند؛
استقرار نهایی هر دو ربات از `qwen3:8b` (مدل 8B با پشتیبانی قوی از فارسی) استفاده می‌کند.

## ۲) بنچمارک مدل کوچک قبل/بعد از ارتقای RAG (`eval_deep.py`)
مجموعهٔ طلایی ۱۰ پرسش (`eval/golden.json`)، `DEEP_CONTEXT_CHARS=1500`،
`MODEL_NAME=jingyaogong/minimind-3-moe:latest` (تنها مدل کوچک در دسترس محلی).

| حالت | قبول | اعتبارسنجی (`verify`) | موجودیت | میانگین تأخیر |
|---|---|---|---|---|
| قبل (`CLAIM_RAG=0`) | 0/10 | 8/10 | 1/10 | 1.87s |
| بعد (`CLAIM_RAG=1`) | 0/10 | 9/10 | 1/10 | 1.13s |

**تصمیم دربارهٔ LoRA:** روی مدل ۱۹۸M محلی، LoRA توجیهی ندارد: مدل به‌طور بنیادی
قادر به تولید پاسخ فارسی معتبر نیست و حتی با زمینهٔ ادعاهای مستند ۰/۱۰ است.
به‌جای آموزش مدل ضعیف، مسیر توصیه‌شده استفاده از `qwen3:8b` (پیش‌فرض workflow دو ربات)
همراه با RAG است؛ کیفیت آن را می‌توان با همین اسکریپت
(`MODEL_NAME=qwen3:8b python scripts/eval_deep.py --json benchmark/results_qwen_after.json`)
اندازه‌گیری کرد.

## ۳) نحوهٔ بازتولید
```bash
python benchmark/teacher_bench.py --host http://127.0.0.1:11434
python benchmark/build_index_snapshot.py
CLAIM_RAG=0 KNOWLEDGE_INDEX=benchmark/claim_index_snapshot.json python scripts/eval_deep.py --json benchmark/results_before.json --threshold 0
CLAIM_RAG=1 KNOWLEDGE_INDEX=benchmark/claim_index_snapshot.json python scripts/eval_deep.py --json benchmark/results_after.json --threshold 0
```
