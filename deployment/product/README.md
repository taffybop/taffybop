# TaffyBop release preparation

This is a prepared product image and operating checklist, not a deployment.
The previous no-database static preview is a separate release. Build identity,
real identity-provider sign-in, provider spending/quality, private object-storage
credentials, backups and hosting remain release gates recorded in the tracker.

## Image and dependencies

Build from a reviewed source export with `docker build -f deployment/product/Dockerfile .`.
The image compiles the normal static frontend and runs the
`app.product.hosted_staging` supervisor: one API, one processing worker and one
nginx proxy in the same container. A child failure stops the other children.
It installs the hash-locked provider dependency set, without Docling/Torch/local
OCR model downloads. No virtualenv, .env, private database, document uploads or
tracker evidence is copied into the image. Use the supplied Docker ignore file
when packaging the build context. The image enters through the fixed
`app.product.hosted_bootstrap` module. It briefly uses root to verify the existing
disk or perform the explicitly selected first-boot import; normal `start` imports nothing and drops to
UID/GID 10001 before starting the supervisor. All three application processes
run without root privileges. Normal start requires an existing private
`/var/lib/taffybop/private/staging.json`; it never prepares a fresh database,
assigns customer allowances or renews provider policies at startup. Read
[HOSTED-STAGING.md](HOSTED-STAGING.md) for configuration and cutover requirements.

Provide `environment.example` values through a secret manager. Configure the
OIDC callback to exactly `<TAFFYBOP_PUBLIC_ORIGIN>/auth/callback`. Only issuer and
subject identify an account; emails are not ownership keys. Use a stable random
session signing secret and private PostgreSQL. All browser requests should share
one HTTPS origin; cross-origin cookies and wildcard CORS are not configured.

The public nginx listener accepts only the configured canonical hostname (with
an optional `:443`). It drops incoming headers and forwards only the application
allowlist, rebuilding Host and HTTPS metadata. Uvicorn binds only to
`127.0.0.1:8081` and trusts proxy headers only from `127.0.0.1`. The proxy template
assumes Render's public edge terminates HTTPS; it is not a general Internet HTTP
server. Every same-workspace/same-region service that can reach Render's private
HTTP listener belongs to the trusted ingress boundary. Inventory those peers and
verify actual edge/Host routing before admitting users. The proxy does not
authenticate a private-network peer and does not trust caller forwarding headers.

Uvicorn and nginx raw access logs are disabled; nginx runtime errors are discarded
to avoid logging request data. Startup/supervisor diagnostics remain content-free.
OAuth callback
queries contain temporary authorization codes. The product emits content-free
JSON request records with a generated `X-Request-ID`, declared route pattern,
method, status and elapsed milliseconds; it logs no document IDs, filenames,
owner identities, query values, bodies, credentials or exception strings.

Run the provider-free package smoke in a fresh image with no credentials:

```sh
docker run --rm --network none --user 10001:10001 --memory=2g --memory-swap=2g --cpus=1 \
  --entrypoint python IMAGE deployment/product/container_smoke.py
```

It exercises lean imports, product routes, bundled UI files and the actual nginx
Host/header/upload boundary using only loopback sockets. The Docker build runs
this same check as UID/GID10001 with `RUN --network=none` and fails if it fails.
No runtime configuration,
credentials or document data is supplied to that build step. It does not qualify
hosted storage, Auth0, provider generation or production capacity. Current local
preparation lacks Docker/nginx, so the real image/proxy check remains pending
until a Linux build runs. No GitHub workflow is included in the release export;
the existing token does not require expanded workflow permissions.

## Migrations and release order

1. Record image digest, source revision plus uncommitted-source manifest, and
   migration checksums. The current working tree is not represented by HEAD alone.
2. Back up the application database and artifact objects. Keep the durable
   deletion ledger outside ordinary restore snapshots; restoring old backups
   must reapply it before the API accepts traffic.
3. Run `python -m app.product.manage migrate` once with the release image and
   private DSN. Migrations are checksum-verified and serialized by PostgreSQL.
4. Start the supervised API, worker and proxy after the exact-target storage
   handover and private configuration checks pass. The API never
   invokes the provider in an HTTP request. Live workers remain gated until
   their finite execution policy, credentials and quality checks are approved.
5. Verify HTTPS login/logout, two-account isolation, upload/template history,
   scoped API keys, quota concurrency, deletion/expiry and recovery against the
   deployed identity. `/healthz` is process liveness. `/readyz` returns 200 only
   when product configuration, private storage, deletion-ledger identity and
   its database binding are available; failures return a sanitized 503.
6. Admit a tightly bounded qualification workload only under the approved
   spending policy. Record raw outputs, actual usage and any exclusions.

Customer plan/resource policies are explicit versioned configuration. There is
no default commercial free tier, paid subscription, or automatic top-up.
Use the administration CLI to register/assign a reviewed policy; user API keys
cannot administer plans. Do not expose the old anonymous `/v1` submitters.

For the proposed Render disk service, disable automatic deploys and stop new
admission before a planned deployment. Drain accepted work before stopping the
single host. Render's 30-second forced-termination window is shorter than a
provider request's 90-second deadline; the supervisor's 25-second cleanup budget
cannot guarantee request completion. Interrupted uncertain work must retain its
reservations and reconciliation state. The disk service has brief deployment
downtime and cannot be horizontally scaled or split into separate API/worker
services with this shared-file ledger design.

## Scheduled maintenance and operating signals

The supplied `taffybop-maintenance.service` and `.timer` are **uninstalled host
examples**, not active jobs. They assume the reviewed source/package at
`/opt/taffybop`, its hash-locked Python environment at `.venv`, and a dedicated
`taffybop` OS user. For a container installation, run the same commands inside
the selected image with the same private mounts; the host unit does not start
Docker or install a Python environment.

Before an authorized deployment, provision the three absolute directories in
`maintenance.env.example` as separate mode-0700 paths owned by `taffybop`.
Keep the current deletion ledger on persistent storage independent of database
and document snapshot rollback. Place `/var/backups/taffybop-revocations` on the
selected independent backup destination; a different directory on the same disk
alone does not protect against disk loss. Supply the private DSN in root-owned
mode-0600 `/etc/taffybop/maintenance.env`, and adapt both the environment and unit
mount/write-path lists to the actual installation. Never point these at a user
library while testing the example.

The timer runs every five minutes, with a small randomized delay and one
catch-up invocation after downtime. A single oneshot service cannot overlap
itself. Each invocation runs these bounded commands, in order:

```sh
python -m app.product.manage status
python -m deployment.product.backup_deletions
python -m app.product.manage retention-sweep --limit 100
python -m app.product.manage orphans-collect --limit 100 --min-age-seconds 3600
python -m deployment.product.backup_deletions
python -m app.product.manage status
```

These commands never call a provider. Expiry/deletion already revoke reads;
scheduled cleanup removes eligible bytes and document-derived content. Active
and uncertain jobs keep their required bytes, slots and reservations. The
100-document batches and one-hour orphan grace period are explicit example
operating choices; increase cadence or reviewed batch limits if backlog grows.
Do not force-delete uncertain work to make those counters fall.

`status` is an operator-only, read-only aggregate snapshot with state counts,
held slots, expired leases, oldest queued age, parse admission pause, recorded
poll failures and cleanup backlog/bytes. It prints no owners, document/provider
IDs, filenames or source values. It does not verify provider availability or
claim a final bill. Monitor nonzero maintenance exit status, unknown submissions,
paused admission, growing queue age and cleanup backlog. Configure the hosting
monitor to alert the operator; this package sends no external notifications.
Use `/healthz` for process liveness and `/readyz` for API data-store readiness.

`backup_deletions` verifies the database/ledger binding through the management
CLI and publishes a new mode-0600 `deletions-<UTC>-<unique-id>.json` manifest.
Publication uses a private partial file, fsync and an atomic no-replace link;
successful existing manifests are never overwritten or rotated. Failed
`.partial` files are not restore inputs. The service stops on failure, leaving
the current ledger intact. Monitor backup age and capacity, and configure a
separate reviewed backup-retention policy rather than deleting files here.

The five-minute manifests are recovery copies, not a replacement for the
**current** independent ledger. A stale manifest may omit recent deletions.
After any content/database restore, keep API and workers stopped, restore the
current ledger (or its verified current manifest), run `deletions-reapply`, then
bounded sweep/orphan cleanup, and verify revoked reads before reopening traffic.
Never restore the older ledger packaged with an old content snapshot. See the
[retention recovery procedure](../../tracker/parse-extract-v1/RETENTION.md).

No service/timer has been installed or enabled by this preparation. Validate
the adapted units with the target Linux host's `systemd-analyze verify` and
exercise them only against an isolated staging library before enabling the timer.

## Storage and rollback boundaries

The default local storage adapter remains a private persistent filesystem.
Set `TAFFYBOP_ARTIFACT_BACKEND=r2` only with the dedicated private R2 account
endpoint, bucket, prefix and server credentials in `environment.example`.
The API, workers and administration commands use the same backend factory.
The adapter uses conditional writes, checks exact read bytes, does not create
buckets or public URLs, and fails ambiguous writes without an automatic retry.
Its isolated tests use real PostgreSQL and a fake object service; hosted R2
credentials, network behavior, permissions, recovery and billing remain unverified.

`TAFFYBOP_DATABASE_BACKEND=neon` requires a Neon DNS endpoint with verified TLS.
A pooled runtime endpoint disables automatic prepared statements. Migrations
must use a direct endpoint (`TAFFYBOP_MIGRATION_DATABASE_URL`); they remain explicit.
Keep development and production in separate projects/buckets, and never copy
user content into a test project. Existing local socket DSNs continue to work
with `TAFFYBOP_DATABASE_BACKEND=local`.

The independent deletion ledger and provider lock still require one shared,
durable private host/volume. Do not move the ledger into the content bucket or
Neon snapshot, remove it, or make the application multi-host merely because the
database/files are remote. A missing/wrong ledger must stop readiness.

Remote orphan cleanup scans one bounded first page (at most 1,000 keys) in the
configured UUID namespace under the database publication lock. It does not scan
all pages, so large buckets need a reviewed cursor-based sweep before release.
Retained or uncertain references are preserved. Backups, ledger recovery and
physical deletion windows remain explicit release checks. See
`tracker/parse-extract-v1/STORAGE-DECISION.md` and `HOSTED-STORAGE-PROPOSAL.md`.

Roll back the image only to one that understands all applied schema versions.
Migration checks reject missing/modified earlier files. Do not erase new schema
or uncertain provider jobs to make an older image start. If a schema rollback
is unavoidable, stop admission, preserve all accepted job identities and current
deletion records, restore a reviewed backup, replay deletion revocations, and
reconcile provider work before resuming. Never retry unknown submissions as new
jobs merely because an old database snapshot lacks their completion.

Provider quota windows and TaffyBop customer credits are different controls.
Neither this image nor customer reservations guarantee a provider's final bill.
