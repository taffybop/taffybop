"""Publish a unique private revocation manifest; never rotate/delete backups."""

from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from app.product.storage import ArtifactStorageError, LocalArtifactStore


def export_backup() -> None:
    roots=[]
    for key in ("TAFFYBOP_DELETION_BACKUP_ROOT","TAFFYBOP_ARTIFACT_ROOT","TAFFYBOP_DELETION_LEDGER_ROOT"):
        root=Path(os.environ.get(key,""))
        if not root.is_absolute() or ".." in root.parts:
            raise ValueError("Private absolute maintenance paths are required")
        roots.append(root)
    backup,artifacts,ledger=roots
    for other in (artifacts,ledger):
        if backup==other or backup.is_relative_to(other) or other.is_relative_to(backup):
            raise ValueError("Revocation backups require a separate directory")
    # Provision the backup mount deliberately; a missing mount must not silently
    # create a new directory on the root filesystem during maintenance.
    if not backup.is_dir():
        raise ValueError("The private revocation backup directory must exist")
    store=LocalArtifactStore(backup)
    stamp=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    name=f"deletions-{stamp}-{uuid4().hex}.json"
    pending="."+name+".partial"
    with store._directory() as directory:
        # Existing management code verifies the current ledger/database binding
        # and creates mode-0600 files with O_EXCL before writing its digest.
        subprocess.run([sys.executable,"-m","app.product.manage","deletions-export",
                        "--file",str(backup/pending)],check=True)
        os.link(pending,name,src_dir_fd=directory,dst_dir_fd=directory,follow_symlinks=False)
        os.unlink(pending,dir_fd=directory)
        os.fsync(directory)
    print("Published one independent revocation manifest.")


def main() -> int:
    try:
        export_backup()
    except (ArtifactStorageError,OSError,ValueError,subprocess.CalledProcessError):
        print("Revocation backup failed; preserve the current ledger and inspect private maintenance configuration.",file=sys.stderr)
        return 1
    return 0


if __name__=="__main__":
    raise SystemExit(main())
