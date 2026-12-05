# syntax=docker/dockerfile:1
# Atalaya agent service (docs/02 §6, SEC-61). Build context: the repository root (services/ in the
# private monorepo, where this repository is a submodule). The agent depends on the own MCP servers
# in ../mcp-placsp and ../mcp-sanciones, installed into its venv (docs/02 §7).
# Base images pinned by digest; refresh monthly (docs/07).
ARG PYTHON_IMAGE=python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.12.6@sha256:88bc6eb1ccd4b82efd0e1b530caffabddf50dc2bf612e66c14ea25b8ee8a4d3d

FROM ${UV_IMAGE} AS uv

# ---------------------------------------------------------------- build
FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
# Same layout as the repository so the relative path sources of uv.lock resolve.
COPY mcp-placsp /app/mcp-placsp
COPY mcp-sanciones /app/mcp-sanciones
WORKDIR /app/agent
COPY agent/pyproject.toml agent/uv.lock agent/.python-version agent/README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY agent/src ./src
COPY agent/skills ./skills
# Editable install: tools/registry.py finds skills/ next to src/.
RUN uv sync --locked --no-dev

# ---------------------------------------------------------------- runtime
FROM ${PYTHON_IMAGE} AS runtime
# No compilers in slim; drop pip too (nothing installs packages at runtime).
RUN python -m pip uninstall -y pip \
 && groupadd --system --gid 10001 atalaya \
 && useradd --system --uid 10001 --gid atalaya --no-create-home --shell /usr/sbin/nologin atalaya
# Only the agent: the MCP servers' sources were needed to build the venv, not at runtime.
COPY --from=build --chown=root:root /app/agent /app/agent
# Public root CA of Supabase for sslmode=verify-full (SEC-63); see certs/README.md.
COPY --chown=root:root agent/certs/ /app/certs/
# MCP indices are downloaded at startup (mcp/indices.py) into the only writable place: /tmp
# (tmpfs with the read-only filesystem of docker-compose.dev.yml).
ENV PATH=/app/agent/.venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PGSSLROOTCERT=/app/certs/supabase-root-ca.crt \
    ATALAYA_PLACSP_DATA=/tmp/atalaya-indices/placsp \
    ATALAYA_SANCIONES_DATA=/tmp/atalaya-indices/sanciones
WORKDIR /app/agent
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"]
# boot.py trusts Cloudflare's egress CA when ATALAYA_EGRESS_CA is set (ADR-007), then execs
# the same uvicorn command as before.
CMD ["python", "-m", "atalaya_agent.boot"]
