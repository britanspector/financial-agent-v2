# Financial Agent V2 — Engineering Guidelines

## Core Conventions
- This is a clean V2 full-stack monorepo (`backend/`, `frontend/`, `eval/`, `data/`). Do NOT carry over V1's fragile `result_path` JSON evidence validator or V1's Python outer while-loop.
- Keep all virtual environments, caches, databases, and temporary test artifacts off C: drive (use this repo on E: drive or `PIP_CACHE_DIR=D:\DevTools\pip-cache`).
- Never hardcode secrets, API keys, or credentials in code, tests, logs, or commits.
- Default `pytest -q` MUST run completely offline without external LLM/Tushare network calls (mark live tests with `@pytest.mark.live`).
- Backend uses Python 3.13+, FastAPI, SQLAlchemy 2.0 (async), Alembic, Pydantic v2, PostgreSQL (+ pgvector), LangGraph (`AsyncPostgresSaver`, `AsyncPostgresStore`).
- Frontend uses React + TypeScript + Vite + Tailwind CSS + shadcn/ui.
- Keep changes focused on the current milestone; run tests and `git diff --check` before finishing.
