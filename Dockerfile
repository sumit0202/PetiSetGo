# syntax=docker/dockerfile:1.7
# One Cloud Run service: FastAPI (API + voice WebSocket) serving the built React app.

FROM node:24-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /usr/local/bin/uv
ENV PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /app/server
COPY server/pyproject.toml server/uv.lock ./
RUN uv sync --frozen --no-dev
COPY server/app ./app
COPY --from=web /web/dist /app/web
RUN useradd --system --uid 10001 app
USER app
ENV APP_ENV=hosted STATIC_DIR=/app/web PORT=8080
CMD ["sh", "-c", "exec /app/server/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips='*'"]
