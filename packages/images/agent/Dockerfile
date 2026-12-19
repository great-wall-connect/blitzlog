# syntax=docker/dockerfile:1.7

# Blitzlog agent — single image that runs all services (whisper-stt-shim,
# opencode service, telegram bot, opencode run) inside one container. The
# container has NO AWS credentials; the host does all SSM/S3 work and passes
# results via env vars and mounted files.
#
# Multi-stage: build stage compiles Python deps + Node deps + builds the
# whisper.cpp CLI from source, then the runtime stage copies only the
# artifacts.

ARG PYTHON_VERSION=3.12
# NODE_VERSION must be a full semver (e.g. 24.4.1) — nodejs.org/dist only
# serves versioned dirs like v24.4.1/, not the floating v24/. Update
# both the Dockerfile and any workflow callers when bumping Node.
ARG NODE_VERSION=24.4.1
ARG WHISPER_CPP_VERSION=v1.7.6
# OpenCode 2 lives in the `@opencode/cli` npm package — `opencode-ai` is
# the V1 package and was never republished under a 2.x tag. The version
# is pinned because the plugin API is a breaking rewrite between major
# versions: an unpinned `latest` would swap the API out from under the
# plugins and they would stop loading SILENTLY (issue #218).
ARG OPENCODE_VERSION=2.6.4
ARG OPENCODE_TELEGRAM_BOT_VERSION=latest

# ===== Stage 1: build (discarded) =====
FROM python:${PYTHON_VERSION}-slim AS build

# Use the Hong Kong Debian mirror (~50MB/s, 50-100x faster than the
# default deb.debian.org from this region). The default `debian.sources`
# is moved aside so apt only uses sources.list.hk.
COPY sources.list.hk /etc/apt/sources.list.d/99-hk.list
RUN mv /etc/apt/sources.list.d/debian.sources /etc/apt/sources.list.d/debian.sources.disabled

# Re-declare ARGs inside the build stage so they can be referenced by
# subsequent RUN instructions. ARGs declared before FROM are only
# available in the FROM line itself — not in stage-level instructions.
ARG NODE_VERSION
ARG WHISPER_CPP_VERSION
ARG OPENCODE_VERSION
ARG OPENCODE_TELEGRAM_BOT_VERSION

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    NPM_CONFIG_UPDATE_NOTIFIER=false

# Build deps for whisper.cpp: cmake + a C/C++ toolchain (whisper.cpp no
# longer publishes prebuilt `whisper-bin-*-linux-gnu.zip` archives on its
# GitHub releases — they only ship xcframework / Docker images now). We
# build from source instead, which adds ~3 min to the Docker build but
# avoids the 404s we hit trying to fetch the prebuilt zip.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential cmake curl git ca-certificates unzip libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Build whisper.cpp from source for the arm64 / linux-gnu target.
WORKDIR /tmp
RUN WHISPER_CPP_SRC="https://github.com/ggml-org/whisper.cpp/archive/refs/tags/${WHISPER_CPP_VERSION}.tar.gz" \
    && curl --retry 3 --retry-delay 5 --retry-connrefused -fsSL -o whisper.cpp.tar.gz "$WHISPER_CPP_SRC" \
    && mkdir -p whisper.cpp \
    && tar -xzf whisper.cpp.tar.gz --strip-components=1 -C whisper.cpp \
    && cmake -S whisper.cpp -B whisper.cpp/build \
              -DCMAKE_BUILD_TYPE=Release \
              -DBUILD_SHARED_LIBS=OFF \
              -DWHISPER_BUILD_TESTS=OFF \
    && cmake --build whisper.cpp/build --config Release -j"$(nproc)" --target whisper-cli \
    && cp whisper.cpp/build/bin/whisper-cli /usr/local/bin/whisper-cli \
    && chmod +x /usr/local/bin/whisper-cli \
    && rm -rf whisper.cpp whisper.cpp.tar.gz \
    && /usr/local/bin/whisper-cli --help >/dev/null

# Python deps (pywhispercpp for the shim's in-memory inference; python-multipart
# for multipart parsing; imageio-ffmpeg to bundle a static ffmpeg so the
# container has no system ffmpeg dependency)
RUN pip install --no-cache-dir \
    pywhispercpp \
    python-multipart \
    imageio-ffmpeg

# Node deps (opencode CLI + telegram-bot package).
#
# Debian trixie ships nodejs 20.x, but `@grinev/opencode-telegram-bot`
# and `better-sqlite3` require node >=22. Install node from the official
# tarball (matching the original bootstrap's approach) at build time
# so the bot's engines check passes.
#
# `better-sqlite3` ships N-API prebuilt binaries at
# `prebuilds/linux-arm64.node` inside its npm tarball — prebuild-install
# fetches them at install time without invoking node-gyp, so no Python
# gyp toolchain is needed for the happy path.
#
# We still install python3 + make + g++ as a defensive fallback for the
# build-from-source path (extremely unlikely on arm64 with our node version).
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        npm python3 python3-dev make g++ xz-utils \
    && rm -rf /var/lib/apt/lists/*

# Install Node ${NODE_VERSION} from the official tarball. We detect the
# host arch at build time via uname (no Dockerfile ARG indirection,
# which doesn't work for ARGs without defaults). The default
# buildx target arch (used for arm64 CI) gets re-mapped to arm64;
# amd64 hosts get x64. This keeps the Dockerfile portable across
# architectures without needing --platform= on the buildx command.
RUN NODE_ARCH=$(uname -m) \
    && case "$NODE_ARCH" in \
         x86_64) NODE_ARCH=x64 ;; \
         aarch64) NODE_ARCH=arm64 ;; \
       esac \
    && NODE_TARBALL="node-v${NODE_VERSION}-linux-${NODE_ARCH}.tar.xz" \
    && curl --retry 3 --retry-delay 5 --retry-connrefused -fsSL \
        -o "/tmp/${NODE_TARBALL}" \
        "https://nodejs.org/dist/v${NODE_VERSION}/${NODE_TARBALL}" \
    && tar -xJ -C /usr/local -f "/tmp/${NODE_TARBALL}" \
    && rm "/tmp/${NODE_TARBALL}" \
    && ln -sf "/usr/local/node-v${NODE_VERSION}-linux-${NODE_ARCH}/bin/node" /usr/local/bin/node \
    && ln -sf "/usr/local/node-v${NODE_VERSION}-linux-${NODE_ARCH}/bin/npm" /usr/local/bin/npm \
    && ln -sf "/usr/local/node-v${NODE_VERSION}-linux-${NODE_ARCH}/bin/npx" /usr/local/bin/npx \
    && node --version \
    && npm --version

# Install opencode + bot globally. `npm install` will pick up the
# better-sqlite3 prebuilt for our platform (${NODE_ARCH}-linux + node ${NODE_VERSION}).
#
# `@opencode/cli` is OpenCode 2. Its npm package picks the native
# binary for the build platform through a postinstall script, and it
# publishes linux-arm64 (the agent image is arm64-only).
#
# `npm config set prefix /usr/local` is critical: the tarball-installed
# npm (at /usr/local/node-v${NODE_VERSION}-linux-${NODE_ARCH}/bin/npm)
# computes its global prefix from its own install location by default,
# which puts new binaries in
# /usr/local/node-${NODE_VERSION}-linux-${NODE_ARCH}/bin/. That directory
# isn't on the default $PATH, so `opencode --version` below would fail
# with `opencode: not found`. Pinning the prefix to /usr/local makes
# `npm install -g` write binaries to /usr/local/bin/.
RUN npm config set fund false \
    && npm config set audit false \
    && npm config set prefix /usr/local \
    && npm install -g \
        @opencode/cli@${OPENCODE_VERSION} \
        @grinev/opencode-telegram-bot@${OPENCODE_TELEGRAM_BOT_VERSION} \
    # The CLI package pulls FOUR platform binaries — glibc and musl,
    # each with a baseline variant for CPUs without AVX2 — because npm
    # cannot tell them apart: they all declare `os: linux, cpu: x64`,
    # and there is no libc field npm filters on. That is ~1 GB of
    # binaries on x64 and ~520 MB on arm64.
    #
    # The postinstall has already hard-linked the one it picked into
    # the CLI package's bin/ directory, and that binary is
    # self-contained, so the platform packages are dead weight once it
    # is in place. Removing them is what keeps the image under the
    # size gate (the V1 package shipped two variants, not four).
    && rm -rf /usr/local/lib/node_modules/@opencode/cli/node_modules \
    && npm cache clean --force \
    && opencode --version

# ===== Stage 2: runtime =====
FROM python:${PYTHON_VERSION}-slim

# Use the Hong Kong Debian mirror — see the build stage above.
COPY sources.list.hk /etc/apt/sources.list.d/99-hk.list
RUN mv /etc/apt/sources.list.d/debian.sources /etc/apt/sources.list.d/debian.sources.disabled

# apt runs its download methods as the unprivileged `_apt` user, which
# needs CAP_SETUID + CAP_SETGID + CAP_CHOWN. The agent container's
# hardening contract drops ALL capabilities (see
# packages/images/agent/container-hardening.env), so an `apt-get install`
# — the documented pattern in docs/BOOTSTRAP.md — died with:
#
#   E: setgroups 0 failed - setgroups (1: Operation not permitted)
#   E: Method https has died unexpectedly!
#
# Run the methods as root instead. The container runs as root (dpkg
# needs it to unpack a package and write its own database), the
# packages come from the same signed Debian archive the image itself
# was built from, and the privilege drop bought no trust — it only
# cost the platform its ability to install the toolchain the agent is
# supposed to install. The alternative (re-granting SETUID/SETGID/CHOWN
# on every agent run) would put those capabilities back on every run,
# including the ones that never install a package.
#
# This config is installed in the RUNTIME stage, so it governs apt
# inside the running container as well as during the image build.
RUN printf 'APT::Sandbox::User "root";\nAPT::Sandbox::Group "root";\n' \
    > /etc/apt/apt.conf.d/99-no-sandbox

ARG NODE_VERSION

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=UTC \
    # The agent's HOME. It is a tmpfs at runtime (see
    # packages/images/agent/container-hardening.env), so the global git
    # config, mise's toolchain, the npm cache, opencode's config and
    # state and the telegram bot's config never land in the container's
    # writable layer.
    HOME=/home/blitzlog \
    # /usr/sbin is added so tailscaled (Debian package puts the daemon
    # there, not the CLI) is on PATH for the local-test Tailscale
    # flow in entrypoint.sh. Other daemons that might land in /usr/sbin
    # later benefit too.
    PATH=/usr/local/bin:/usr/sbin:/usr/bin:/bin

# Runtime deps only. libgomp1 is required by whisper.cpp's matrix multiplications.
# nodejs is re-installed via tarball in this stage too (symlinked via
# /usr/local/bin/node), so we don't pull Debian's older nodejs here.
# Tailscale is bundled into the image so local testing can join a
# Tailnet via TAILSCALE_AUTH_KEY env (gated in entrypoint.sh — the
# binary is unconditional, the connection is opt-in). We add the
# Tailscale apt repo explicitly (signed-by= pinned keyring, modern
# Debian pattern) instead of relying on install.sh; the trixie
# repo matches the python:3.12-slim base image. Step 1 installs
# curl+gnupg so step 2 can fetch the key (python:3.12-slim ships
# without either). Both layers use the same RUN to share /var/lib/apt
# cache state; splitting here would lose that.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        curl gnupg ca-certificates \
    && curl -fsSL https://pkgs.tailscale.com/stable/debian/trixie.noarmor.gpg \
        | gpg --dearmor -o /usr/share/keyrings/tailscale-archive-keyring.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/debian trixie main" \
        > /etc/apt/sources.list.d/tailscale.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        git wget jq libgomp1 openssl xz-utils gh tailscale \
    && rm -rf /var/lib/apt/lists/* \
    && rm -rf /var/cache/apt/*

# Re-install Node ${NODE_VERSION} in the runtime layer (the COPY below
# only takes the symlinks and /usr/local/lib/node_modules; the rest of
# the node tree is built from tarball here so the runtime image is
# self-contained). Same arch detection as the build stage.
ARG NODE_VERSION
RUN NODE_ARCH=$(uname -m) \
    && case "$NODE_ARCH" in \
         x86_64) NODE_ARCH=x64 ;; \
         aarch64) NODE_ARCH=arm64 ;; \
       esac \
    && NODE_TARBALL="node-v${NODE_VERSION}-linux-${NODE_ARCH}.tar.xz" \
    && curl --retry 3 --retry-delay 5 --retry-connrefused -fsSL \
        -o "/tmp/${NODE_TARBALL}" \
        "https://nodejs.org/dist/v${NODE_VERSION}/${NODE_TARBALL}" \
    && tar -xJ -C /usr/local -f "/tmp/${NODE_TARBALL}" \
    && rm "/tmp/${NODE_TARBALL}" \
    && ln -sf "/usr/local/node-v${NODE_VERSION}-linux-${NODE_ARCH}/bin/node" /usr/local/bin/node \
    && ln -sf "/usr/local/node-v${NODE_VERSION}-linux-${NODE_ARCH}/bin/npm" /usr/local/bin/npm \
    && ln -sf "/usr/local/node-v${NODE_VERSION}-linux-${NODE_ARCH}/bin/npx" /usr/local/bin/npx \
    && npm config set prefix /usr/local

# Copy built artifacts from stage 1
COPY --from=build /usr/local/bin/whisper-cli /usr/local/bin/whisper-cli
COPY --from=build /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=build /usr/local/lib/node_modules /usr/local/lib/node_modules
# The opencode CLI is a self-contained binary that the npm package
# hard-links into its own bin/ directory (see the install step above).
# Copying it again would duplicate ~260 MB in the image, so the runtime
# gets a symlink into the package instead — the same fix the telegram
# bot's launcher needed (see below).
RUN ln -sf /usr/local/lib/node_modules/@opencode/cli/bin/opencode.exe /usr/local/bin/opencode
# The telegram bot's launcher is a SYMLINK into its package, and the
# package's own copy has to stay reachable: the launcher imports
# `./cli/args.js` and `./runtime/...` RELATIVE to itself, and the
# package (copied above into /usr/local/lib/node_modules) is where
# those siblings live.
#
# `COPY` dereferences symlinks, so copying the launcher turned it
# into a bare file whose relative imports pointed at
# /usr/local/bin/cli/args.js — which does not exist. The bot then
# died at startup with ERR_MODULE_NOT_FOUND and the agent sat idle
# with no way to be reached. A symlink keeps node resolving the
# launcher's REAL path (inside the package), so the imports resolve.
RUN ln -sf /usr/local/lib/node_modules/@grinev/opencode-telegram-bot/dist/cli.js \
        /usr/local/bin/opencode-telegram

# Shim + entrypoint + container-side shutdown helper
COPY server.py /opt/whisper-stt/server.py
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
COPY assisted-shutdown.sh /usr/local/bin/assisted-shutdown.sh
# Issue #164: installs the baked opencode components into the agent's
# HOME (which is a tmpfs, so anything baked under $HOME would be
# shadowed). Shared by the entrypoint and the image's smoke test.
COPY install-opencode-plugins.sh /usr/local/bin/install-opencode-plugins.sh
# Issue #164: the read-only GitHub credential helper. The credential
# file is owned by the host and mounted read-only into the container,
# and `git credential-store` rewrites that file under a lock when git
# approves a credential ("unable to get credential storage lock ...
# Read-only file system"). This helper implements `get` only and never
# writes the file.
COPY blitzlog-credential-helper /usr/local/bin/blitzlog-credential-helper
# Issue #164: installs mise and makes sure the installed binary is
# actually executable. mise's own installer only chmods the binary
# when it runs as root, and the container no longer runs as root.
COPY install-mise.sh /usr/local/bin/install-mise.sh

# opencode plugins (idle_watchdog, periodic_autosave, session_archive,
# spot_watchdog, shutdown) and the shared lib. These are baked directly
# into the opencode config dirs so they're present from the first
# startup — no runtime copy needed. Without these, the agent has no
# shutdown tool, no idle watchdog, no session archiver, etc.
#
# Issue #164: they are baked into /opt/blitzlog/opencode, NOT into
# $HOME/.config/opencode. The container's HOME is a tmpfs, so anything
# baked under $HOME would be shadowed by the tmpfs at runtime. The
# entrypoint copies these two directories into $HOME/.config/opencode/
# on startup — still baked into the image, still present from the first
# startup, no network and no runtime npm install.
#
# Issue #218: OpenCode 2 registers tools from a plugin, so the shutdown
# tool is a plugin (plugins/shutdown.js) rather than a file under a
# tools/ directory.
COPY opencode/plugins/ /opt/blitzlog/opencode/plugins/
COPY opencode/lib/ /opt/blitzlog/opencode/lib/

# The agent's HOME directory. The `blitzlog` user owns it in the image,
# but the container itself runs as uid 0 (see the note at the bottom of
# this file) — the user exists so that HOME is a real, owned directory
# rather than a bare mkdir.
RUN groupadd --gid 1000 blitzlog \
    && useradd --uid 1000 --gid 1000 --home-dir /home/blitzlog \
        --create-home --shell /bin/sh blitzlog

# Layout that the entrypoint expects.
#
# The two writable directories stay owned by root: the container runs as
# uid 0 with NO capabilities (--cap-drop=ALL), so it has no
# CAP_DAC_OVERRIDE — a directory owned by another uid would be writable
# only through its "other" permission bits. The host-side watchdog
# chowns the bind-mount sources to BLITZLOG_CONTAINER_UID (0), which
# keeps the dev path and the production path identical.
RUN mkdir -p /opt/whisper-stt/models /opt/blitzlog/opencode \
        /var/log/blitzlog /workspace \
    && chmod -R a+rX /opt/blitzlog/opencode \
    && chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/assisted-shutdown.sh \
        /usr/local/bin/install-opencode-plugins.sh \
        /usr/local/bin/blitzlog-credential-helper \
        /usr/local/bin/install-mise.sh

# Sanity checks (still root — this runs at build time)
RUN /usr/local/bin/whisper-cli --help >/dev/null \
    && python3 -c "import pywhispercpp, multipart, imageio_ffmpeg; print('python deps ok')" \
    && opencode --version

WORKDIR /workspace

# Issue #174: the container runs as uid 0, deliberately.
#
# dpkg needs root: it unpacks packages into /usr, writes its own
# database in /var/lib/dpkg and runs maintainer scripts. A project's
# `bootstrap` task installs its own build dependencies with apt — the
# documented pattern in docs/BOOTSTRAP.md — so the container has to be
# able to install packages. A read-only rootfs and a non-root uid make
# that impossible, and the first agent run after issue #164 died with
#
#   E: List directory /var/lib/apt/lists/partial is missing.
#      - Acquire (30: Read-only file system)
#   [bootstrap] ERROR task failed
#
# before the agent ever started.
#
# uid 0 here is a CAPABILITY-LESS root: the caller passes
# --cap-drop=ALL and --security-opt=no-new-privileges:true (see
# packages/images/agent/container-hardening.env), so the agent cannot
# escalate, cannot mount anything (no CAP_SYS_ADMIN), cannot bypass
# file permissions (no CAP_DAC_OVERRIDE) and cannot make raw sockets
# (no CAP_NET_RAW). The container also holds no AWS credentials, sees
# the GitHub credential store read-only, and shares only the agent's
# own workspace and log directory with the host.
#
# The `blitzlog` user above still exists: it owns the image's HOME
# directory, which is a tmpfs at runtime.

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
