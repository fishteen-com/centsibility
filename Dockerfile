FROM python:3.12-slim-bookworm AS builder
WORKDIR /app

# Install uv from PyPI so builds succeed even without GHCR access
RUN pip install --no-cache-dir "uv>=0.5"

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

COPY pyproject.toml uv.lock* README.md LICENSE ./
RUN if [ -f uv.lock ]; then \
      uv sync --frozen --no-dev --no-install-project; \
    else \
      uv sync --no-dev --no-install-project; \
    fi

COPY src/ ./src/
RUN if [ -f uv.lock ]; then \
      uv sync --frozen --no-dev --no-editable; \
    else \
      uv sync --no-dev --no-editable; \
    fi

FROM python:3.12-slim-bookworm AS runtime
RUN groupadd -g 10001 centsibility && useradd -u 10001 -g 10001 -M -s /usr/sbin/nologin centsibility \
    && mkdir -p /data/app && chown 10001:10001 /data/app
WORKDIR /app

COPY --from=builder --chown=10001:10001 /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=America/Los_Angeles \
    FORWARDED_ALLOW_IPS=127.0.0.1

USER 10001:10001
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"

CMD ["sh", "-c", "exec uvicorn centsibility.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips \"${FORWARDED_ALLOW_IPS:-127.0.0.1}\""]
