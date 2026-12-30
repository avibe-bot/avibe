# ============================================================
# Stage 1: Build UI (React + Vite)
# ============================================================
FROM node:26.13.1-slim AS ui-builder

WORKDIR /app/ui
COPY ui/package.json ui/package-lock.json ./
RUN npm ci --ignore-scripts
# Two repo-root catalogs are imported from ``ui/src`` so the Web UI and the Python
# readers share one declaration: the message-type policy catalog
# (``ui/src/lib/messageTypes.ts``) and the API-key vendor catalog
# (``ui/src/components/settings/models/apiKeyVendors.ts``). This stage copies only
# ``ui/``, so each has to be placed at the repository-relative path its import
# expects, or ``npm run build`` fails to resolve it.
COPY vibe/message_types.json /app/vibe/message_types.json
COPY vibe/data/api_key_vendors.json /app/vibe/data/api_key_vendors.json
COPY vibe/data/media_types.json /app/vibe/data/media_types.json
COPY vibe/data/reaction_emojis.json /app/vibe/data/reaction_emojis.json
COPY vibe/data/vault_sandbox_release.json /app/vibe/data/vault_sandbox_release.json
COPY assets/mascot/cloud-tuanzi-v2.png /app/assets/mascot/cloud-tuanzi-v2.png
COPY ui/ .
RUN npm run build


# ============================================================
# Stage 2: Python base (API-only tests)
# ============================================================
FROM python:3.12-slim AS base

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    tmux \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy project files
COPY . .

# Copy built UI from stage 1
COPY --from=ui-builder /app/ui/dist /app/ui/dist

# hatch-vcs needs git to determine version; .git is excluded by .dockerignore.
# Use SETUPTOOLS_SCM_PRETEND_VERSION to provide a fake version for the build.
ARG SETUPTOOLS_SCM_PRETEND_VERSION=0.0.0.dev0
RUN SETUPTOOLS_SCM_PRETEND_VERSION=${SETUPTOOLS_SCM_PRETEND_VERSION} \
    pip install --no-cache-dir -e .

# Runtime config
ENV AVIBE_HOME=/data/avibe
ENV PYTHONUNBUFFERED=1
# The entrypoint supervises the Web UI here, including while the service is
# stopped, so the service leaves UI recovery to it (core/web_ui_watchdog.py).
ENV AVIBE_WEB_UI_SUPERVISOR=docker-entrypoint

EXPOSE 5123

COPY scripts/docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh

ENTRYPOINT ["/docker-entrypoint.sh"]


# ============================================================
# Stage 3: Integration target (base + agent CLIs)
# For full E2E tests with real agent backends.
# Build with: docker build --target integration .
# ============================================================
FROM base AS integration

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    tmux \
    && rm -rf /var/lib/apt/lists/*

# Reuse the Node runtime from the UI builder stage.
# This avoids the NodeSource Debian 13 arm64 binary that currently segfaults
# inside the regression container before Codex can even start.
COPY --from=ui-builder /usr/local/bin/node /usr/local/bin/node
COPY --from=ui-builder /usr/local/bin/npm /usr/local/bin/npm
COPY --from=ui-builder /usr/local/bin/npx /usr/local/bin/npx
COPY --from=ui-builder /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=ui-builder /usr/local/include/node /usr/local/include/node
COPY --from=ui-builder /usr/local/share/man/man1/node.1 /usr/local/share/man/man1/node.1
COPY --from=ui-builder /usr/local/share/doc/node /usr/local/share/doc/node
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# Install agent CLIs (failures are non-fatal: not all may be needed)
RUN npm install -g @anthropic-ai/claude-code 2>/dev/null || echo "WARN: claude-code install failed (optional)"
RUN npm install -g @openai/codex 2>/dev/null || echo "WARN: codex install failed (optional)"
# OpenCode: use the official installer and expose the binary on PATH
RUN bash -lc 'set -euo pipefail; curl -fsSL https://opencode.ai/install | bash && ln -sf /root/.opencode/bin/opencode /usr/local/bin/opencode && opencode --version' \
    || echo "WARN: opencode install failed (optional)"

ENTRYPOINT ["/docker-entrypoint.sh"]
