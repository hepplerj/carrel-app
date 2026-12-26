# Carrel in a container. Use it through compose.yaml; the README's Docker section says how.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --extra analysis --extra mcp --no-install-project --no-cache
# Installed in place, not as a wheel: agent.py reads its workflow from .claude/skills beside the package.
COPY . .
RUN uv sync --locked --no-dev --extra analysis --extra mcp --no-cache

# A new volume mounted at /data takes this folder's owner.
ARG CARREL_UID=1000
RUN useradd --uid $CARREL_UID --no-create-home carrel && mkdir -p /data/notes && chown -R carrel /data
USER carrel

# The commit this image was built from, recorded with every transcription (there is no git here to ask).
ARG CARREL_VERSION=unknown
ENV CARREL_VERSION=$CARREL_VERSION CARREL_HOME=/data PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1

CMD ["carrel", "serve", "--host", "0.0.0.0"]
