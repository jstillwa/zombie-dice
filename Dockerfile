FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

LABEL org.opencontainers.image.source="https://github.com/jstillwa/zombie-dice" \
      org.opencontainers.image.licenses="Hippocratic-3.0"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

RUN groupadd --gid 10001 app \
 && useradd --uid 10001 --gid 10001 --home-dir /home/app --create-home --shell /usr/sbin/nologin app

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY zombiedice ./zombiedice

RUN uv sync --frozen --no-dev

# HOME must be explicit: Docker leaves it at /root across USER, so uv would try
# to write /root/.cache/uv and fail at runtime.
ENV HOME=/home/app
USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"]

# One worker, many threads: the game state is in Postgres with process-local
# caches, so a second worker would duplicate schedulers rather than share work.
CMD ["uv", "run", "--no-sync", "gunicorn", "zombiedice.web:flask_app", \
     "--workers", "1", "--threads", "8", "--bind", "0.0.0.0:8000", "--access-logfile", "-"]
