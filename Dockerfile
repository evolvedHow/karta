FROM ghcr.io/astral-sh/uv:0.10.7 AS uv

FROM python:3.12.12-slim
COPY --from=uv /uv /usr/local/bin/
ENV PYTHONUNBUFFERED=1 UV_NO_CACHE=1 UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 \
    HOME=/data KARTA_CONFIG_DIR=/data/config KARTA_DATA_DIR=/data/db \
    KARTA_ALLOWED_ROOTS=/workspaces PATH=/app/.venv/bin:$PATH

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable \
    && mkdir -p /data /workspaces && chmod 1777 /data

USER 1000:1000
EXPOSE 8100
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=5 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8100/health', timeout=2)"]
CMD ["karta", "serve"]
