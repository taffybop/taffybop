# Build the verified source snapshot with BuildKit, targeting linux/amd64. Both services use
# this one image digest and must explicitly select either "api" or "worker".
ARG BASE_PREFIX=docker.io/library
# Vite produces platform-independent assets. Build those on the builder's
# native architecture to keep Node and esbuild out of CPU emulation.
FROM --platform=$BUILDPLATFORM ${BASE_PREFIX}/node:24-bookworm-slim AS frontend
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
ARG NPM_REGISTRY=https://registry.npmjs.org
RUN npm ci --no-audit --no-fund --registry="$NPM_REGISTRY" --replace-registry-host=npmjs
COPY frontend/ ./
RUN --network=none TAFFYBOP_STATIC_MODE=api npm run build:static

FROM ${BASE_PREFIX}/python:3.13-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PARSER_UI_DIST_PATH=/opt/taffybop/public \
    PARSER_LATENCY_PREWARM_ENABLED=false
WORKDIR /opt/taffybop
COPY deployment/product/requirements.lock ./requirements.lock
RUN pip install --no-cache-dir --require-hashes -r requirements.lock \
    && pip check \
    && groupadd --gid 10001 taffybop \
    && useradd --uid 10001 --gid taffybop --no-create-home --home /opt/taffybop taffybop
COPY --chmod=u=rwX,go=rX app/ ./app/
COPY --chmod=u=rwX,go=rX deployment/cloud-run/migrations/ ./deployment/cloud-run/migrations/
COPY --from=frontend /build/frontend/dist-static/ ./public/
USER 10001:10001
# Smoke the real factories and compiled UI offline. No credentials or writable
# app tree. The synthetic smoke harness itself is absent from the final image.
RUN --network=none --mount=type=bind,source=deployment/cloud-run/container_smoke.py,target=/opt/taffybop/container_smoke.py \
    python container_smoke.py
EXPOSE 8080
ENTRYPOINT ["python", "-m", "app.product.cloud_run_launcher"]
