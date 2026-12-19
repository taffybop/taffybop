# TaffyBop release policy

Always use Git for releases. Commit the reviewed release sources to this repository and push a dedicated release branch first. Fetch it back from GitHub into a clean new clone. Verify the expected commit and the full source digest independently. Build only from the verified Git export and record the commit, image digest and deployed revisions together. Stop on any mismatch. No workstation builds from uncommitted files or direct source uploads.

Keep credentials, runtime settings, customer data, local logs, evidence, backups and provider permissions outside Git. A push does not authorize public access, DNS, billing, IAM changes or provider activation. Preserve the existing preview branch unless an explicit promotion is requested.
