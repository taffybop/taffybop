# TaffyBop Cloud Run release

This branch contains the complete image build context for the web API and the private worker. The same Linux AMD64 image serves both roles. Release 05 was originally deployed privately from a local snapshot. Its Git baseline preserves the exact 321 source files and hashes for comparison before browser access. This branch does not change the static preview.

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
