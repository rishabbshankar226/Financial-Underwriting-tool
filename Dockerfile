# Multi-stage Render container: builds the React SPA and serves it from FastAPI.
FROM node:22-slim AS frontend-build

WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SPREADLINE_STATIC_DIR=/app/frontend/dist

WORKDIR /app

COPY backend/requirements.txt backend/constraints-py312.txt ./backend/
RUN python -m pip install --no-cache-dir -r backend/requirements.txt -c backend/constraints-py312.txt \
    && python -m pip check

COPY backend/app ./backend/app
COPY backend/tools ./backend/tools
COPY backend/data ./backend/data
COPY --from=frontend-build /build/frontend/dist ./frontend/dist

WORKDIR /app/backend
EXPOSE 8000

CMD ["sh", "-c", "if [ -n \"${SPREADLINE_CASE_DB:-}\" ]; then mkdir -p \"$(dirname \"$SPREADLINE_CASE_DB\")\" && chmod 700 \"$(dirname \"$SPREADLINE_CASE_DB\")\"; fi; export SPREADLINE_BUILD_REVISION=\"${SPREADLINE_BUILD_REVISION:-${RENDER_GIT_COMMIT:-}}\"; exec python -m uvicorn app.main:app --host 0.0.0.0 --port \"${PORT:-8000}\""]
