# Accuracy audit & emergency stabilization — Amoozesh-Bot

Branch: `arena/4e6d65d4-amoozesh-bot` · Base: `cddd936` · Date: 2027-01-01
Scope: stabilize the existing production answer path. No rewrite, no LoRA, no model swap,
no deployment/secret changes, no raw student conversations added or exposed.

---

## Phase 1 — Runtime audit (inspect before changing)

### 1. Actual runtime execution paths

**Telegram (production).** Entry point `EntekhabVahedBot.py` (Procfile `worker`,
`docker-compose.yml` command, and `.github/workflows/bot.yml` → `scripts/run_bot.sh` →
`python EntekhabVahedBot.py`). The live deployment is the self-chaining GitHub Actions
runner (cron `*/15`, `MODEL_NAME=gemma3:4b`, `UNCENSORED_LOCAL_ONLY=1`,
`DEEP_CONTEXT_CHARS=7000`, `CLAIM_RAG` defaults to `1`). Handlers:
`handle_message` (text), `/deep`, `/api`, `api:` callback button. There is **no voice
handler in this repo** (`filters.TEXT` only); nothing voice-related was touched.

**Bale.** No Bale entry point exists in this repository (searched code, workflows and
history). `ARCHITECTURE_BASELINE.md` states the Telegram version uses "the same data and
retrieval core as Bale" (همان هستهٔ داده و بازیابی بله). The shared core is
`retrieval.py` → `fallback.py` → `deep.py` → `prompts.py` → `knowledge/rag.py`; fixes in
those modules propagate to Bale when its deployment pulls this repo. **Bale's own
handler/deployment could not be inspected here** (see "Not verified").

### 2. What production actually uses

| Concern | Production implementation |
|---|---|
| Knowledge pipeline | Static files `courses.xlsx`, `professors.txt`, `knowledge_base.txt`, `curriculum.pdf` loaded by `retrieval.DataStore`; offline `update_data.py` → `professors.txt`, `distill.py` → `distilled_professors.json` (generated 2026-12-30, `qwen3.5:4b`), `build_knowledge.py` + `knowledge/claims.py` → `knowledge_index.json` (44 profiles, claims with source/date/confidence/status) |
| Retrieval | `deep.build_deep_context()` (name matching `deep._names_in_query`, `fallback.professor_profile`, `deep._evidence`, raw comments) **plus** `knowledge/rag.build_claim_context()` (CLAIM_RAG=1) |
| Prompt | `prompts.ANALYSIS_PROMPT` via `prompts.build_analysis_messages()` |
| Model provider | Local Ollama `gemma3:4b` (`llm.generate`); optional cloud `api_llm` (Dahl, OpenAI-compatible) only via explicit `/api` or the ⚡ button; `UNCENSORED_LOCAL_ONLY=1` blocks silent cloud fallback |
| Context builder | `deep.build_deep_context()` with budget sections: distilled summary → numeric digest → documented claims (RAG) → key evidence → course table → eligibility verdict → raw comments |
| Output gate | `fallback.sanitize_model_text()` + `deep.verify_analysis_text()`; `compose_answer()` sends only model analysis (quick data answers are internal, used for reactions/memes) |

### 3. Duplicate / outdated implementations (identified, NOT deleted or migrated)

- `src/amoozesh_bot/` — parallel packaged implementation (`retrieval.py` duplicate of root
  `retrieval.py`, `bot.py` Telegram lifecycle **with no handlers registered**, config
  defaults pointing at a different model `hf.co/igorls/gemma-4-12B-it-heretic-GGUF`).
  Used by CI (`mypy src`, `verify_imports.py`, coverage) but **not** by the production bot.
- `fallback.verify_model_text()` + `prompts.SYSTEM_PROMPT`/`build_messages()` — legacy
  quick-answer verification path; in production only reachable via `ask.py` CLI.
- `Dockerfile` copies only `EntekhabVahedBot.py api_llm.py deep.py fallback.py llm.py
  prompts.py quota.py retrieval.py` — it misses `memes.py`, `reactions.py`,
  `resilience.py`, `distilled.py`, `knowledge/`, so the Docker image cannot start
  (`import memes` fails). Deployment config was left untouched per constraints; the live
  path (Actions checkout) is unaffected. **Flagged for the maintainer.**
- `main.cpp`, `fghh.cbp`, `fghh.layout` — unrelated C++ leftovers.
- `benchmark/`, `bench.py`, `distill.py`, `build_lora_dataset.py`, `train_lora.py` —
  offline tooling, not in the answer path.

### 4. End-to-end trace of a user question (verified with a stubbed model)

```
Telegram text → handle_message → _handle_message_inner
  → fallback.answer(STORE, text)            # internal only: reaction emoji + meme choice
  → _analyze_local → deep.analyze(store, query, provider="local")
      → build_deep_context(store, query)
          → _names_in_query (word-level name match, ≤3 professors)
          → fallback.professor_profile / courses_for_professor / eligibility_info
          → distilled.compact_block (undated offline summary)
          → knowledge.rag.build_claim_context (verified/conflicting claims, dates, sources)
          → deep._evidence (top attributed sentences) + raw comments (budgeted)
      → prompts.build_analysis_messages(query, context)   # evidence IS in the system prompt
      → llm.generate (Ollama gemma3:4b)  [or api_llm.generate for provider="api"]
      → fallback.sanitize_model_text → deep.verify_analysis_text
      → (retry once with shorter context if rejected and context > 3000 chars)
  → compose_answer → "🤖 تحلیل مدل محلی (…)""" → user
```

### 5. Is retrieved evidence actually passed to the model?

**Yes.** Verified by capturing the messages sent to `llm.generate`: the full context
(claims with dates/sources, numeric digest, course rows, raw comments) is embedded in the
system prompt. The problem is not evidence transport — it is **which** evidence is
selected, and what the model is allowed/forced to do with it.

### 6. Retrieval fallback re-check (the dangerous part) — confirmed failures

Reproduced on the real index (outputs captured during this audit):

1. **Aspect fallback to unrelated verified claims — CONFIRMED.**
   `knowledge/rag.py`: `selected = selected or verified`.
   Query «امتحان پایان ترم اسماعیل یوسفی چطوره؟» (exam) → the profile has **zero** verified
   exam claims, so the block serves attendance/behavior claims (paraphrased: attendance
   taken in a near-empty class; a class cancelled for low enrollment) as "ادعاهای مستند". A fabricated exam
   answer («امتحانش سخت است، سوال‌ها شانسی است») then **passes** `verify_analysis_text`.
   The unverified/outdated fallback branch has the same aspect-blind defect.
2. **Honest abstention is rejected — CONFIRMED.** `deep.verify_analysis_text` rejects any
   text containing «اطلاعات موجود نیست» when context > 300 chars («مدل گفت اطلاعاتی نیست،
   در حالی که داده هست»), and texts < 25 chars («خیلی کوتاه»). Combined with (1), the
   system actively punishes the correct behavior and rewards answering from unrelated
   evidence. `ANALYSIS_PROMPT` rule 6 even says «از جواب‌دادن فرار نکن» (don't dodge).
3. **Cross-attributed claims — CONFIRMED.** Under «محمد غلامیان» the index serves a
   student comment comparing two professors' grading (paraphrased: the student says
   تهرانیان graded them better than غلامیان) as a **positive grading claim for غلامیان**
   (it actually favors تهرانیان), and a comment praising رسولی's character (paraphrased)
   as a teaching claim for غلامیان. Raw `professors.txt` blocks also contain other professors' forms
   (e.g. اعظم/لیلا/رامین یوسفی forms inside اسماعیل یوسفی's block).
4. **Question-extractions served as evidence — CONFIRMED.** A short question-shaped
   phrase (asking how the professor's exams are; paraphrased, not quoted) was stored as
   a "verified" exam claim and served as evidence.
5. **Follow-ups lose their referent — CONFIRMED.** No conversation memory exists.
   «حضور غیابش چطوره؟» → `_names_in_query` = [] → the "nearest profile" keyword fallback
   picks essentially random professors (احسان صدر، رضا بیات تاجور) and the model answers
   about them as if they were asked about.
6. **Ambiguous names answered instead of clarified — CONFIRMED.** «محمد چطوره؟» →
   `fallback.ambiguous_name_answer` exists but is internal-only; the user-facing path
   sends course rows of arbitrary محمد professors to the model with no clarification.
7. **Official facts left to the LLM — CONFIRMED.** The deep context's course rows
   (`retrieval._format_course`) **omit units entirely** (تعداد واحد نظری/عملی), so
   «ساختمان داده چند واحده؟» reaches the model with no unit data (fabrication risk;
   numeric verification can pass because digits appear in times/capacities).
   Prerequisites appear only as table cells with no deterministic verdict; a wrong
   prerequisite («مبانی برنامه‌سازی» instead of «برنامه‌سازی پیشرفته») passes verification.
8. **Aspect detection over-triggers — CONFIRMED.** `wanted_aspects` uses substring
   matching: «رد» matches «برخورد», «روز» matches «امروز», «دارد»/«سوال»/«کلاس» fire on
   ordinary phrasing («یه سوال دارم»), mislabeling the asked aspect.
9. **Temporal blindness — CONFIRMED.** Distilled summary and raw comments carry no dates;
   the prompt tells the model to start from them. Old (2024) feedback is presented as
   current behavior. The claims layer has dates/outdated status but the serve-time path
   never re-checks age, and the prompt has no temporal rule.
10. **Conflicts are disclosed but under-specified.** `build_claim_context` shows one
    positive vs one negative example without the real counts (e.g. 2 vs 8 reports), and
    the prompt's few-shot examples model one-sided verdicts.

### Most dangerous causes of incorrect answers (ranked)

1. Aspect-blind evidence fallback (1) + abstention rejection (2) + "don't dodge" prompt:
   the pipeline manufactures confident answers from unrelated evidence.
2. Cross-attributed / question "claims" (3, 4): wrong-person evidence with a
   "verified, confidence 1.00" label.
3. Lost referents and ambiguity (5, 6): answers about the wrong professor entirely.
4. Official facts not structured (7): prerequisites/units invented by a 4B model.
5. Temporal blindness (9): stale behavior reported as current.

---

## Phase 2 — Emergency changes (implemented)

See `git diff main` for the full patch. Summary of changed files and rationale:

| File | Why |
|---|---|
| `knowledge/rag.py` | Removed aspect-blind fallback (`selected = selected or verified`); aspect-filtered unverified/outdated fallback; cross-attribution guard (claims mentioning other professors are withheld unless those professors are named in the query); question-like claims withheld; serve-time staleness guard for time-sensitive aspects; conflict lines now carry real report counts; tightened `wanted_aspects` (word boundaries for short/generic stems, removed «دارد/داده/کلاس/رد-as-substring», meta-question «سوال دارم» no longer triggers exam); stats now report `relevant`/`aspects` for downstream gates. No index rebuild, no data deleted. |
| `deep.py` | (a) Deterministic clarification for ambiguous professor names and for anaphoric follow-ups without a referent (before any model call). (b) Deterministic abstention gate: named professor + specific aspect + zero relevant evidence (claims AND attributed raw comments) → honest "no reliable information", model not called. (c) Official-facts path: units/prerequisite/exam-date questions answered directly from `courses.xlsx` (structured, no LLM). (d) Aspect-filtered key evidence; claims/evidence sections labeled by date status; curriculum snippet added for prerequisite questions about courses not offered this term. (e) `verify_analysis_text` now accepts honest abstention (numeric fabrication checks unchanged). (f) `followup_reference()` shared helper so Bale can adopt the same resolution. Provider/cloud/quota logic untouched. |
| `prompts.py` | `ANALYSIS_PROMPT` rewritten: evidence-first (no pretrained assumptions), aspect discipline (attendance evidence must not answer exam/grading/teaching questions), explicit abstention sentence, two-sided conflict disclosure with dates, temporal caution (undated/old ≠ current), official facts authoritative, clarification when referent ambiguous, concise Persian output format preserved. Few-shot examples now generic templates (no real professor names to copy). Added `ABSTENTION_LINE`/`ABSTENTION_MARKERS` shared by gate and verifier. |
| `fallback.py` | Added `official_facts_answer()` (deterministic units/prerequisite/exam-date answer from table rows, discloses per-offering differences, asks which course when several distinct courses match). Existing answer/reaction behavior unchanged. |
| `retrieval.py` | `_format_course` now includes units (نظری/عملی) so the model context carries official unit data. Nothing else changed. |
| `EntekhabVahedBot.py` | `compose_answer`/`compose_api_text` handle clarification/abstention/structured results honestly (no fake "model analysis" header; API quota refunded when no model/API call was made). Lightweight per-chat memory of the last explicitly named professor (10-min TTL) resolves anaphoric follow-ups; resolution is logged. Claim provenance (counts + message ids) added to existing log lines. All handlers, voice-adjacent behavior, reactions, memes, quota, polling untouched. |
| `eval/accuracy_golden.json` | New synthetic golden set (no real student data): clear-evidence, no-evidence, contradictory, aspect-mismatch, ambiguous professor/course, official curriculum/prerequisite/units, follow-up with/without context, temporal, cross-attribution, fabrication-rejection, abstention-acceptance cases. |
| `scripts/eval_accuracy.py` | Golden-set runner: builds a synthetic DataStore + claims index in a temp dir, evaluates factual correctness, evidence relevance, unsupported claims, abstention per case. Default mode uses a deterministic extractive stub (pipeline guarantees); `--provider local/api` runs the real model when available. |
| `tests/test_accuracy_golden.py` | Pytest coverage for every golden case + regression tests for each Phase 2 fix (CI-runnable, no model needed). |
| `ACCURACY_AUDIT.md` | This document. |

Design guarantees:
- **No invented evidence/confidence/sources**: abstention and absence notes are statements
  about the archive computed from the data; claim lines keep their real ids/dates/confidence.
- **Refusal over unsupported answer**: when relevant evidence is missing the model is not
  even called; when it is called, honest abstention passes verification.
- **Reversible**: every change is additive or a small local edit; no data files, workflows,
  secrets, Docker/Compose/Procfile, or duplicate implementations were modified or deleted.

---

## Phase 3 — Evaluation results

Golden set: `eval/accuracy_golden.json` — 21 cases, **fully synthetic** professors/courses
(آرش نمونه‌پور، بهار آزمایشی، پویا ساختگی/نمایشی، سینا قدیمی، نیما پرسشی؛ درس آزمایشی الف،
کارگاه نمونه ۱/۲، درس پایه الف). No real student conversation or PII is used or added.
Coverage: clear evidence, no evidence, contradictory evidence, aspect mismatch (same
professor), ambiguous professor, ambiguous course, official prerequisite/units/exam-date/
eligibility, follow-up with and without conversation context, temporal staleness,
cross-attribution (single vs comparison), question-as-claim, fabricated-time rejection,
honest-abstention acceptance.

Per case, four dimensions are scored: **factual correctness** (expected phrases present/
absent, ok flag), **evidence relevance** (only relevant evidence in the model context),
**unsupported claims** (model not called without evidence; fabrications rejected),
**abstention** (correct route: abstain / clarify / structured / model).

Run: `python scripts/eval_accuracy.py` (deterministic extractive stub) — result:

```
factual_correctness    21/21
evidence_relevance     21/21
unsupported_claims     21/21
abstention             21/21
overall                21/21
```

Regression suite: `pytest tests` → **115 passed** (81 pre-existing + 34 new in
`tests/test_accuracy_golden.py`, which re-runs every golden case in CI plus targeted
regression tests for each fix). `ruff check` and `ruff format --check` pass repo-wide.

What this demonstrates: the pipeline-level causes of incorrect answers identified in
Phase 1 are closed and locked by tests — aspect-blind fallback removed, abstention no
longer punished, cross-attribution/question claims withheld, ambiguity clarified, official
facts served from the table, stale time-sensitive claims excluded, conflicts disclosed
with real counts and dates, follow-ups resolved or clarified.

What this does **not** demonstrate: real-model answer quality. The stub follows the prompt
contract deterministically; it is not `gemma3:4b`. Model-in-the-loop numbers require
`python scripts/eval_accuracy.py --provider local` on a host with Ollama + the model
(the production Actions runner). **No accuracy-improvement claim is made for the model
itself until that run is performed.**

## Not verified / limitations

- **Bale runtime**: not in this repo; only the shared core could be fixed and tested.
  Bale's handler must adopt `deep.followup_reference` to get follow-up resolution; until
  then it safely asks for clarification on anaphoric follow-ups.
- **Real-model end-to-end accuracy**: Ollama model weights cannot be downloaded in this
  sandbox (network allowlist). Golden evaluation here uses a deterministic stub to verify
  pipeline guarantees (relevance, abstention, structured facts, clarification, conflict
  disclosure, provenance). Run `python scripts/eval_accuracy.py --provider local` on the
  production runner for model-in-the-loop numbers. **No claim of model-accuracy
  improvement is made without that run.**
- **Index-level misattribution** (e.g. comparative claims stored with wrong polarity,
  other professors' forms inside a profile block) is a data-pipeline issue
  (`update_data.py`/`build_knowledge.py`); retrieval-side guards now withhold the risky
  rows, but the index itself was deliberately not rebuilt or edited.
- **Dockerfile** misses modules (`memes`, `reactions`, `resilience`, `distilled`,
  `knowledge/`) — pre-existing, flagged, not changed (deployment config constraint).

---

## Post-audit updates (hardening + final safety patch)

Statements above describe the audit-time state. Later passes on this branch changed:

- **Dockerfile COPY gap: fixed.** All runtime modules (`memes`, `reactions`, `resilience`,
  `distilled`, `knowledge/`, data files) are now copied; a staged-COPY boot probe imports
  the full closure successfully. A real `docker build` remains unverified (no container
  runtime in this sandbox).
- **Unknown professors / unknown courses** now get a deterministic clarification instead
  of a weak-evidence model answer; **generic professor questions** («بهترین استاد کیه؟»,
  "Which professor is best?") get a safe clarification and never serve an arbitrary
  "nearest profile" — the profile fallback only serves professors explicitly named in the
  query. Regression tests cover all of these.
- **Terminology:** user-facing «تأییدشده» wording was replaced with «مستند» and the
  «تأییدنشده» label with «کم‌اطمینان», because validation is automatic
  (`knowledge/claims.py`), never human. Internal status values
  (`verified`/`unverified`/`conflicting`/`outdated`) are unchanged.
- **Privacy:** this audit and `PRODUCTION_VALIDATION.md` were scrubbed of verbatim student
  text; real message ids were removed from the validation report (stable pseudonyms).
- Test counts quoted above (115) are audit-time; see `PRODUCTION_VALIDATION.md` for the
  current suite/eval numbers.
