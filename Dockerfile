# Multi-stage Render container: builds the React SPA and serves it from FastAPI.
FROM node:22-slim AS frontend-build

WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
# Public Supabase values baked into the bundle. Render passes service env vars as build args.
ARG VITE_SUPABASE_URL
ARG VITE_SUPABASE_PUBLISHABLE_KEY
RUN test -n "$VITE_SUPABASE_URL" && test -n "$VITE_SUPABASE_PUBLISHABLE_KEY" \
    || (echo "Set VITE_SUPABASE_URL and VITE_SUPABASE_PUBLISHABLE_KEY build args" >&2; exit 1)
RUN VITE_SUPABASE_URL="$VITE_SUPABASE_URL" VITE_SUPABASE_PUBLISHABLE_KEY="$VITE_SUPABASE_PUBLISHABLE_KEY" npm run build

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

CMD ["sh", "-c", "export SPREADLINE_BUILD_REVISION=\"${SPREADLINE_BUILD_REVISION:-${RENDER_GIT_COMMIT:-}}\"; exec python -m uvicorn app.main:app --host 0.0.0.0 --port \"${PORT:-8000}\""]
