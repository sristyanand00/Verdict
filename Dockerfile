FROM node:22-alpine AS frontend-builder

WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build


FROM python:3.11-slim AS runtime

# app: the API server; postgres: psycopg, for the PostgreSQL 16 app database (VERDICT_APP_DB_URL).
ARG EXTRAS=app,postgres

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY verdict/ ./verdict/
COPY examples/ ./examples/
COPY scripts/ ./scripts/

RUN pip install --no-cache-dir ".[${EXTRAS}]"

COPY --from=frontend-builder /build/frontend/dist /app/frontend/dist

RUN useradd --create-home --shell /bin/sh verdict \
    && mkdir -p /app/data /app/uploads /app/results /app/datasets \
    && chown -R verdict:verdict /app

USER verdict

# The app database: SQLite at VERDICT_APP_DB by default. Set VERDICT_APP_DB_URL=postgresql://...
# to use PostgreSQL 16 with row-level security (see docker-compose.postgres.yml).
ENV VERDICT_APP_DB=/app/data/app.db \
    VERDICT_UPLOADS_ROOT=/app/uploads \
    VERDICT_RESULTS_ROOT=/app/results \
    VERDICT_DATA_ROOT=/app/datasets \
    VERDICT_FRONTEND_DIST=/app/frontend/dist \
    PYTHONUNBUFFERED=1

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).read()"

CMD ["uvicorn", "verdict.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
