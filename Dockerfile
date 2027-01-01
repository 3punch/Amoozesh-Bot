FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install --upgrade pip \
    && python -m pip install -r requirements.txt \
    && groupadd --system bot \
    && useradd --system --gid bot --create-home bot \
    && mkdir -p /app/.state \
    && chown -R bot:bot /app

# Production entry point and every module it imports (including the lazy imports
# of resilience/knowledge and the distilled/memes/reactions helpers).
COPY EntekhabVahedBot.py api_llm.py deep.py distilled.py fallback.py llm.py memes.py prompts.py quota.py reactions.py resilience.py retrieval.py ./
COPY knowledge ./knowledge
# Data files the runtime reads: official tables plus the claims index (CLAIM_RAG)
# and the distilled summaries used by the model path.
COPY courses.xlsx professors.txt knowledge_base.txt curriculum.pdf knowledge_index.json distilled_professors.json ./

USER bot
CMD ["python", "EntekhabVahedBot.py"]
