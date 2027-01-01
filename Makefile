# Developer commands for Amoozesh-Bot.

.PHONY: install test lint type-check sec format clean run verify

install:
	python -m pip install --upgrade pip
	python -m pip install -e ".[dev]"

test:
	pytest tests -v --cov-fail-under=70

lint:
	ruff check *.py src tests scripts knowledge/drive_rag.py
	ruff format --check *.py src tests scripts knowledge/drive_rag.py

type-check:
	mypy src

sec:
	bandit -q -r src knowledge/drive_rag.py scripts/sync_drive_knowledge.py

format:
	ruff check --fix src tests scripts knowledge/drive_rag.py
	ruff format src tests scripts knowledge/drive_rag.py

verify:
	python scripts/verify_imports.py

clean:
	rm -rf __pycache__ src/**/__pycache__ tests/**/__pycache__ .pytest_cache .ruff_cache htmlcov .coverage

run:
	python EntekhabVahedBot.py
