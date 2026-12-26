# IguanaXterm — builds from a plain clone of this repository, with Docker or
# Podman, on Linux, Windows or macOS (x86_64 or ARM). See INSTALL.md.
#
#   docker build -f Containerfile -t iguanaxterm .
#   podman build -f Containerfile -t iguanaxterm .
#
# (Docker only looks for a file named "Dockerfile" unless told; compose.yaml
# names this one for you.)
#
# wapyt, the widgetset, is not on PyPI, so the first stages fetch it from
# GitHub at a pinned commit and build the two wheels the app needs:
#   * wapyt 0.1.0 — installed into the server's Python, where pytincture's
#     widgetset discovery reads it (before pytincture 1.0.0rc13 it could
#     not see an editable install; a built wheel is what ships anyway);
#   * wapyt 99.99.99 — the development wheel the *browser* installs from the
#     app's modules folder, with its asset manifest regenerated for that
#     version (pytincture hash-checks every widget asset).
#
# To build against a local wapyt checkout instead (scripts/podman-run.sh does
# this), replace the source stage with a directory:
#   podman build --build-context wapyt-src=../wa_pytincture_widgetset .
#   docker buildx build --build-context wapyt-src=../wa_pytincture_widgetset .

ARG PYTHON_IMAGE=docker.io/library/python:3.13-slim

# ── wapyt source, from GitHub ────────────────────────────────────────────────
FROM ${PYTHON_IMAGE} AS wapyt-git
ARG WAPYT_REPO=https://github.com/WAwesome-AI/wa_pytincture_widgetset.git
# The commit IguanaXterm was verified against (wapyt 0.3.2, tag v0.3.2). Bump deliberately.
ARG WAPYT_REF=8b30dd3bac5ae39794cd37e1b619081bf78425b5
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN git clone --filter=blob:none "$WAPYT_REPO" /src \
    && git -C /src checkout --quiet "$WAPYT_REF" \
    && rm -rf /src/.git

# The source tree alone, at the root, so --build-context can replace it.
FROM scratch AS wapyt-src
COPY --from=wapyt-git /src /

# ── the two wapyt wheels ─────────────────────────────────────────────────────
FROM ${PYTHON_IMAGE} AS wapyt-wheels
COPY --from=wapyt-src / /wapyt
RUN set -eu; \
    pip wheel --no-cache-dir --no-deps /wapyt -w /wheels/server; \
    cp -r /wapyt /dev-src; \
    sed -i 's/^version = ".*"$/version = "99.99.99"/' /dev-src/pyproject.toml; \
    grep -q "pytincture-assets.json" /dev-src/MANIFEST.in \
        || sed -i '1i include wapyt/pytincture-assets.json' /dev-src/MANIFEST.in; \
    python /wapyt/scripts/generate_assets_manifest.py /dev-src; \
    pip wheel --no-cache-dir --no-deps /dev-src -w /wheels/browser; \
    ls /wheels/server/wapyt-*.whl /wheels/browser/wapyt-99.99.99-py3-none-any.whl

# ── the app ──────────────────────────────────────────────────────────────────
FROM ${PYTHON_IMAGE}

WORKDIR /app

# gcc + libffi cover the bcrypt/cryptography C extensions on architectures
# without prebuilt wheels (a no-op on x86_64 and arm64).
RUN apt-get update && apt-get install -y --no-install-recommends gcc libffi-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --from=wapyt-wheels /wheels/server/ /tmp/wapyt/
RUN pip install --no-cache-dir /tmp/wapyt/wapyt-*.whl && rm -rf /tmp/wapyt

COPY service.py manage.py ./
COPY appcode/ appcode/
COPY --from=wapyt-wheels /wheels/browser/wapyt-99.99.99-py3-none-any.whl appcode/

# SQLite database, the Fernet key and the session secret live here, and so do
# folders saved on the server (/data/downloads) unless a host folder is mounted
# at /downloads. Keep it on a named volume: losing secret.key loses every
# stored credential.
RUN mkdir -p /data /drives
VOLUME /data

# RDP shared drives (#76), a volume shared with guacd (compose mounts it and
# sets GANXTERM_DRIVE_DIR). Made here, owned by the app's user, so a new
# volume mounted here first takes that owner; guacd runs as the same uid.

EXPOSE 8765

# GANXTERM_BIND=0.0.0.0 inside the container is what makes a published port
# work; publish it on the host as 127.0.0.1:8765 (see compose.yaml).
# GANXTERM_INSTALL lets About tell Admins how this install is updated.
ENV GANXTERM_DATA_DIR=/data \
    GANXTERM_INSTALL=container \
    GANXTERM_BIND=0.0.0.0 \
    PYTHONUNBUFFERED=1 \
    PORT=8765

# Never run the app as root: it holds every user's SSH credentials.
RUN useradd --system --uid 10001 --home /app iguana && chown -R iguana /app /data \
    && chown 10001:999 /drives && chmod 0770 /drives
USER iguana

CMD ["python", "service.py"]
