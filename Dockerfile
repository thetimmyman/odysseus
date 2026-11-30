FROM python:3.12-slim

# System deps. tmux is required by Cookbook for background downloads/serves.
# openssh-client is required for Cookbook remote server tests, setup, probes,
# downloads, and serves from Docker installs.
# git/cmake are required when Cookbook builds llama.cpp on first llama.cpp
# launch inside Docker.
# nodejs/npm provide npx for the optional built-in Browser MCP server.
# gosu lets the entrypoint drop privileges cleanly so signals still reach
# uvicorn directly (no extra shell layer like `su`/`sudo` would add).
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    cmake \
    curl \
    wget \
    git \
    git-lfs \
    nodejs \
    npm \
    tmux \
    openssh-client \
    ripgrep \
    gosu \
    && git lfs install --system \
    && git config --system --add safe.directory '*' \
    && rm -rf /var/lib/apt/lists/*

# Chromium runtime libs for the built-in Browser MCP (@playwright/mcp).
RUN npx -y playwright@latest install-deps chromium && rm -rf /var/lib/apt/lists/*

# Pi Coding — the delegated coding-agent execution runtime (Odysseus stays the
# control plane; see docs/pi-execution-runtime.md). Pinned on purpose: the RPC
# protocol src/pi_runtime.py speaks is verified against this exact version.
# Installed system-wide rather than under /app so a repo re-clone can't remove
# it, and `pi --version` gates the build so a broken install fails here.
RUN npm install -g --ignore-scripts @earendil-works/pi-coding-agent@0.74.2 \
    && pi --version

WORKDIR /app

# Install Python deps first (layer cache). Optional extras (PyMuPDF AGPL, etc.)
# are opt-in so the default image stays MIT-core; see requirements-optional.txt.
ARG INSTALL_OPTIONAL=false
COPY requirements.txt requirements-optional.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && if [ "$INSTALL_OPTIONAL" = "true" ]; then pip install --no-cache-dir -r requirements-optional.txt; fi

# Copy app code
COPY . .

# Source identity is baked after COPY; runtime environment and checkout changes
# cannot override it. Empty args produce an explicitly unknown development build.
ARG ODYSSEUS_BUILD_GIT_SHA=""
ARG ODYSSEUS_BUILD_BRANCH=""
ARG ODYSSEUS_BUILD_BUILT_AT=""
# -B and the cleanup keep bytecode caches out of the image: the release helper
# cannot verify a cache built by a different interpreter patch release and
# refuses one, while an image without caches passes.
RUN python -B -m src.build_identity write \
    --git-sha "$ODYSSEUS_BUILD_GIT_SHA" \
    --branch "$ODYSSEUS_BUILD_BRANCH" \
    --built-at "$ODYSSEUS_BUILD_BUILT_AT" \
    && rm -rf /app/src/__pycache__
LABEL org.opencontainers.image.revision="$ODYSSEUS_BUILD_GIT_SHA" \
      org.opencontainers.image.created="$ODYSSEUS_BUILD_BUILT_AT"

# Create data directory (mount a volume here for persistence)
RUN mkdir -p data logs services/cache/search

# Entrypoint that drops to PUID/PGID (default 1000:1000) and repairs
# ownership on the bind-mounted /app/data and /app/logs. Without this,
# the container runs as root and writes root-owned files into host
# bind mounts — any later non-root run (or a host user trying to
# update them) silently fails on EPERM, breaking skill extraction,
# prefs persistence, mail attachments, etc.
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
# Exact mode, not +x: COPY keeps the build context's mode (often 0664), and a
# group-writable entrypoint fails the release helper's image-integrity check.
RUN chmod 0755 /usr/local/bin/entrypoint.sh

EXPOSE 7000

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "7000"]
