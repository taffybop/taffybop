# TaffyBop public site

This static release lives under `public-site/`. The previous preview at the repository root is historical. Do not serve the repository root, source files, build tools, logs or local settings.

1. Confirm HTTPS on `app.taffybop.io` and verify sign-in, sign-up, session isolation, and sign-out before switching the homepage.
2. Run `python3 deploy/verify-public-site.py`. For intentional edits only, refresh the manifest with `python3 deploy/verify-public-site.py --write`, then review the exact changed files.
3. Push the reviewed dedicated branch to the TaffyBop GitHub repository. Fetch a new clean clone and verify the expected Git SHA and manifest again. Keep the separate application branch intact.
4. On the existing Render static site, point to the verified GitHub branch, leave the build command blank and set the publish directory to `public-site`. Keep the repository root as the service root directory. Preserve the existing domains. Never switch only the branch while Render still publishes `.`.
5. Check `https://taffybop.io/`, `/privacy`, the www domain and the old workspace paths. Confirm the public `/site-manifest.json` and its files match the reviewed bytes. Verify the application links and that private paths cannot be retrieved. Confirm the public homepage does not request account data. Check the service for existing redirect rules that may override static routes.

If promotion fails, restore the prior successful static deployment and its matching branch and publish settings. Do not point a static service at the Cloud Run build context. No authentication secrets or application environment variables are needed on this site.
