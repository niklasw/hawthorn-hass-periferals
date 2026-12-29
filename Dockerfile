# One image with every app in the workspace; deploy/compose.yml runs one
# container per app with a different command. Built on the Pi itself:
#   cd deploy && docker compose up -d --build
FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.14 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    UV_NO_CACHE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /src
# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml uv.lock ./
COPY spotprice/pyproject.toml spotprice/README.md spotprice/
COPY hpadvisor/pyproject.toml hpadvisor/README.md hpadvisor/
COPY outdoor/pyproject.toml outdoor/README.md outdoor/
RUN uv sync --frozen --no-dev --all-packages --no-install-workspace

COPY spotprice/src spotprice/src
COPY hpadvisor/src hpadvisor/src
COPY outdoor/src outdoor/src
RUN uv sync --frozen --no-dev --all-packages --no-editable \
    && python -c "import zoneinfo; zoneinfo.ZoneInfo('Europe/Stockholm')"

# Run unprivileged; /cache holds spotprice's fetched prices (a volume in compose)
# and outdoor's last request time.
RUN useradd --uid 1000 --create-home app && mkdir /cache && chown app /cache
ENV XDG_CACHE_HOME=/cache
USER app
