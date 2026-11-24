"""Explicit server-side artifact backend selection; no provisioning or fallback."""

import os
from pathlib import Path
from typing import Mapping

from app.product.storage import ArtifactStore, ArtifactStorageError, LocalArtifactStore


def create_artifact_store(local_root: Path, *, environ: Mapping[str, str] | None = None) -> ArtifactStore:
    env = os.environ if environ is None else environ
    backend = env.get("TAFFYBOP_ARTIFACT_BACKEND", "local")
    if backend == "local":
        return LocalArtifactStore(local_root)
    if backend != "r2":
        raise ArtifactStorageError("Unknown artifact storage backend")
    # Explicit credentials only; never search AWS profiles, instance metadata,
    # browser sessions or unrelated environment variables for credentials.
    from app.product.r2_storage import R2ArtifactStore
    return R2ArtifactStore(
        endpoint_url=env.get("TAFFYBOP_R2_ENDPOINT_URL", ""),
        bucket=env.get("TAFFYBOP_R2_BUCKET", ""),
        prefix=env.get("TAFFYBOP_R2_PREFIX", ""),
        access_key_id=env.get("TAFFYBOP_R2_ACCESS_KEY_ID", ""),
        secret_access_key=env.get("TAFFYBOP_R2_SECRET_ACCESS_KEY", ""),
    )
