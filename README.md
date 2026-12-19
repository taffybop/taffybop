# TaffyBop Cloud Run release

Release 06 prepares the public workspace at `https://app.taffybop.io`. The same Linux AMD64 image serves the web API and the private processing worker. The Cloudflare Worker in `deployment/edge` runs separately and receives no provider or database credentials. The public homepage on Render has its own branch. The release 05 web-access policy here is historical and must not be applied to this release.

## Custom domain checks

- Verify the Git export before building or publishing either service. Run `node --test deployment/edge/worker.test.mjs` and `python -B -m pytest -c /dev/null -p no:cacheprovider deployment/edge/test_ingress.py` from a clean copy with the test dependencies installed.
- The browser origin is the app hostname. The upstream Host is the pinned Google hostname. The route hint only distinguishes old bookmarks from proxied requests. It confers no permissions. Match Auth0 callback and logout URLs exactly, retain the existing fallback URLs and confirm callback query logging stays excluded.
- Preserve all prior migration hashes. Drain work, verify the snapshot, and record the exact source, target and fallback configuration digests before the one-time 031 change. Both successor configurations require the new image. The old image cannot boot against schema 031. Never reset spending windows, unknown-submission reservations or the ledger.
- Verify the private worker, public readiness, real login and logout, session isolation and the absence of cached private responses before promoting links from the homepage. Keep the prior site available until those checks pass.

## Release procedure

1. Review the intended source and revised `release-manifest.json` for each release. Compare against known secrets outside the repository. Keep the credential comparison report private. Review the configuration policy separately from the image.
2. Push a dedicated `codex/cloud-run-release-*` branch. Record the reviewed commit ID and source-set SHA-256 independently. Use a fresh clone of that exact branch from the TaffyBop origin. Check the current remote branch head against the reviewed commit before promotion.
3. Use the reviewed verifier on the fresh clone. Run from its parent and supply an unused directory for the build context.

```sh
git clone --single-branch --no-tags --branch "$BRANCH" https://github.com/taffybop/taffybop.git release
python3 -B release/deployment/cloud-run/git_release.py \
  --repo release --branch "$BRANCH" --commit "$COMMIT" \
  --source-sha256 "$SOURCE_SHA256" --destination context
```

4. Build only from that read-only context using `deployment/cloud-run/Dockerfile` with Linux AMD64. Verify runtime files, locked dependencies, smoke tests and the registry digest. A fresh Docker build can change the base layers. Do not assume an identical image digest from a fresh dependency resolution.
5. Record commit, source digest, registry digest and both revisions in the private release evidence. Require an exact deployment and database configuration match. Verify authentication and application readiness before promotion. Keep the worker internal.
6. The web policy file describes the intended stage. It is never applied by the verifier. Deployment authorization, private secrets, queues, provider access and domain routing are managed separately.

The export excludes this guide, repository instructions, the verifier, the web policy and the manifest. The manifest is copied beside the exported directory. The verifier checks Git objects and the local remote-tracking reference offline. The operator must independently verify the current GitHub branch head.
