# syntax=docker/dockerfile:1
# Build from repository root: docker build -f deployment/product/Dockerfile .
FROM node:24-bookworm-slim AS frontend-dependencies
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
FROM frontend-dependencies AS frontend
COPY frontend/ ./
RUN npm run build:static

FROM python:3.13-slim-bookworm AS product
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PARSER_UI_DIST_PATH=/opt/taffybop/public \
    TAFFYBOP_PRODUCT_MODE=oidc TAFFYBOP_RUNTIME_PROFILE=disabled \
    PARSER_LATENCY_PREWARM_ENABLED=false
WORKDIR /opt/taffybop
COPY deployment/product/requirements.lock ./requirements.lock
RUN apt-get update \
    && apt-get install --yes --no-install-recommends nginx-light \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir --require-hashes -r requirements.lock \
    && groupadd --gid 10001 taffybop \
    && useradd --uid 10001 --gid taffybop --no-create-home --home /opt/taffybop taffybop
COPY app/ ./app/
COPY deployment/product/backup_deletions.py ./deployment/product/backup_deletions.py
COPY deployment/product/nginx.conf.template ./deployment/product/nginx.conf.template
COPY deployment/product/container_smoke.py ./deployment/product/container_smoke.py
COPY --from=frontend /build/frontend/dist-static/ ./public/
USER 10001:10001
# Fail the build if the real unprivileged proxy or lean product package breaks.
# The probe uses synthetic loopback traffic and receives no runtime credentials.
RUN --network=none python deployment/product/container_smoke.py
# The fixed entry point uses root only for the explicit first-boot disk import,
# then permanently drops to10001 before serving. Normal start imports nothing.
USER 0:0
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=240s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8081/healthz', timeout=3)" || exit 1
CMD ["python", "-m", "app.product.hosted_bootstrap", "start"]
