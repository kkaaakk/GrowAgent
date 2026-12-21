FROM python:3.11-slim-bookworm AS deps
WORKDIR /app
RUN pip install --no-cache-dir uv==0.11.24
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-default-groups --group cloud --no-install-project --no-build --link-mode=copy

FROM python:3.11-slim-bookworm
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONPATH=/app/src PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 OPENAI_AGENTS_DISABLE_TRACING=1 PYTHON_DOTENV_DISABLED=1 \
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 HF_HUB_OFFLINE=1 \
    POR_WORKSPACE_DIR=/workspace POR_ENABLE_RAG=false
RUN useradd -u 10001 -m app && install -d -o 10001 -g 10001 -m 700 /workspace
COPY --from=deps /app/.venv /app/.venv
COPY src/por /app/src/por
USER 10001:10001
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"
CMD ["uvicorn", "por.api:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-proxy-headers", "--no-access-log", "--timeout-graceful-shutdown", "100"]
