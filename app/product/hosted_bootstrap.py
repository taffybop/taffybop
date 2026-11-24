"""Explicit one-time import of a reviewed Render secret bundle onto an empty disk.

Only bootstrap/start run as root. Bootstrap imports fixed private paths, drops
privileges, then qualifies the relocated state. Start never imports or repairs.
Partial imports require a reviewed replacement disk, not removal of the marker.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
from uuid import UUID

from app.product import hosted_staging as staging

MOUNT = Path("/var/lib/taffybop")
BUNDLE = Path("/etc/secrets/taffybop-bootstrap.json")
UID = GID = 10001
MAX_BUNDLE_BYTES = 1024 * 1024
MAX_FILES = 512
STARTED = ".bootstrap-started.json"
COMPLETE = ".bootstrap-complete.json"
INITIAL_CONFIG = "private/staging-bootstrap.json"
FINAL_CONFIG = "private/staging.json"
ATTESTATION = (
    "The source TaffyBop API and worker are stopped, no provider dispatch is in flight, "
    "and they will remain stopped while the hosted writer is active."
)
FIXED_FILES = {
    INITIAL_CONFIG, "private/runtime.env", "private/provider-keys.env",
    "private/storage-qualification.json", "private/llamaparse-account.json",
    "private/sarvam-account.json", "private/transfer-manifest.json",
    "private/cutover.json", "private/source-stop-evidence.json",
    "deletions/.ledger-id", "runtime/provider.lock", "runtime/provider.lock.activity.json",
}
DIRECTORIES = ("private", "artifacts", "deletions", "runtime", "runtime/accepted-submissions")


class BootstrapError(ValueError):
    """No configuration or secret-bearing exception text is printed."""


def _relative_file(name):
    if not isinstance(name, str) or str(PurePosixPath(name)) != name or ".." in PurePosixPath(name).parts:
        return False
    if name in FIXED_FILES:
        return True
    for prefix, suffix in (("deletions/", ""), ("runtime/accepted-submissions/", ".json")):
        if name.startswith(prefix) and (not suffix or name.endswith(suffix)):
            token = name[len(prefix):len(name)-len(suffix) if suffix else None]
            try:
                return str(UUID(token)) == token
            except ValueError:
                return False
    return False


def _read_regular(path, maximum, *, uid=None, mode=None):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= maximum
                or uid is not None and info.st_uid != uid or mode is not None and stat.S_IMODE(info.st_mode) != mode):
            raise BootstrapError("Unsafe bootstrap file")
        return stream.read(maximum + 1)


def _json(raw):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise BootstrapError("Duplicate bundle key")
            value[key] = item
        return value
    return json.loads(raw, object_pairs_hook=unique)


def decode_bundle(raw, expected_sha256):
    """Validate all paths, hashes and cutover bindings before touching the disk."""
    if (not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
            or not 0 < len(raw) <= MAX_BUNDLE_BYTES or sha256(raw).hexdigest() != expected_sha256):
        raise BootstrapError("The reviewed bootstrap bundle hash does not match")
    bundle = _json(raw)
    if (not isinstance(bundle, dict) or set(bundle) != {"version", "bootstrap_id", "uid", "gid", "files"}
            or type(bundle["version"]) is not int or bundle["version"] != 1
            or type(bundle["uid"]) is not int or bundle["uid"] != UID
            or type(bundle["gid"]) is not int or bundle["gid"] != GID
            or not isinstance(bundle["files"], list) or not 1 <= len(bundle["files"]) <= MAX_FILES):
        raise BootstrapError("Invalid bootstrap bundle shape")
    identity = str(UUID(bundle["bootstrap_id"]))
    if identity != bundle["bootstrap_id"]:
        raise BootstrapError("Use a canonical bootstrap identity")
    files, total = {}, 0
    for entry in bundle["files"]:
        if not isinstance(entry, dict) or set(entry) != {"path", "mode", "sha256", "base64"}:
            raise BootstrapError("Invalid bundle file")
        name = entry["path"]
        if not _relative_file(name) or name in files:
            raise BootstrapError("Bundle paths must be unique and explicitly allowlisted")
        required_mode = "0400" if name == "deletions/.ledger-id" else "0600"
        if entry["mode"] != required_mode:
            raise BootstrapError("Invalid private file mode")
        data = base64.b64decode(entry["base64"], validate=True)
        total += len(data)
        if (total > MAX_BUNDLE_BYTES or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
                or sha256(data).hexdigest() != entry["sha256"]
                or not data and name != "runtime/provider.lock"):
            raise BootstrapError("Invalid bundle bytes or aggregate size")
        files[name] = (data, int(required_mode, 8))
    if not FIXED_FILES.issubset(files):
        raise BootstrapError("The initial private workspace bundle is incomplete")
    validate_relationships(identity, files)
    return {"bootstrap_id": identity, "bundle_sha256": expected_sha256, "files": files}


def validate_relationships(identity, files):
    config = staging.StagingConfig.model_validate_json(files[INITIAL_CONFIG][0])
    expected_paths = {
        "env_file": MOUNT / "private/runtime.env", "qualification_file": MOUNT / "private/storage-qualification.json",
        "persistent_root": MOUNT, "provider_keys_file": MOUNT / "private/provider-keys.env",
        "wake_path": MOUNT / "runtime/wake",
    }
    if (any(getattr(config, key) != path for key, path in expected_paths.items())
            or config.account_evidence_paths != {"llamaparse": MOUNT / "private/llamaparse-account.json",
                                                "sarvam": MOUNT / "private/sarvam-account.json"}
            or config.relocation is None or config.relocation.evidence_sha256 is not None):
        raise BootstrapError("Initial configuration must reference only the fixed imported paths")
    relocation = config.relocation
    if (relocation.manifest_file != MOUNT / "private/transfer-manifest.json"
            or relocation.check_file != MOUNT / "private/destination-check.json"
            or relocation.evidence_file != MOUNT / "private/destination-reopen.json"
            or config.env_sha256 != sha256(files["private/runtime.env"][0]).hexdigest()
            or config.qualification_sha256 != sha256(files["private/storage-qualification.json"][0]).hexdigest()
            or relocation.manifest_sha256 != sha256(files["private/transfer-manifest.json"][0]).hexdigest()
            or str(config.ledger_identity).encode() != files["deletions/.ledger-id"][0]):
        raise BootstrapError("Initial configuration evidence changed")
    manifest = _json(files["private/transfer-manifest.json"][0])
    actual = {name: {"sha256": sha256(data).hexdigest(), "size": len(data)}
              for name, (data, _) in files.items() if name.startswith(("deletions/", "runtime/"))}
    if (manifest.get("version") != 1 or manifest.get("ledger_identity") != str(config.ledger_identity)
            or manifest.get("tree_roots") != ["deletions", "runtime"] or manifest.get("files") != actual):
        raise BootstrapError("The entire imported state must match the reviewed byte manifest")
    cutover = _json(files["private/cutover.json"][0])
    source = _json(files["private/source-stop-evidence.json"][0])
    if (cutover.get("version") != 1 or cutover.get("bootstrap_id") != identity
            or cutover.get("source_stop_evidence_sha256") != sha256(files["private/source-stop-evidence.json"][0]).hexdigest()
            or cutover.get("operator_attestation") != ATTESTATION
            or any(source.get(key) is not True for key in
                   ("source_api_stopped", "source_worker_stopped", "no_provider_dispatch_in_flight"))):
        raise BootstrapError("A reviewed stopped-source cutover artifact is required")
    checked, expires = datetime.fromisoformat(cutover["checked_at"]), datetime.fromisoformat(cutover["expires_at"])
    now = datetime.now(timezone.utc)
    if (checked.tzinfo is None or expires.tzinfo is None or not checked <= now < expires
            or not timedelta(0) < expires - checked <= timedelta(hours=1)):
        raise BootstrapError("The stopped-source handover window is stale")


def require_mount(*, empty):
    if MOUNT.resolve() != MOUNT or not MOUNT.is_dir():
        raise BootstrapError("The fixed persistent disk must exist without symlinks")
    # Linux bind mounts are not reliably distinguished by os.path.ismount alone.
    mounted = os.path.ismount(MOUNT)
    if not mounted and Path("/proc/self/mountinfo").is_file():
        mounted = any(len(line.split()) > 4 and line.split()[4] == str(MOUNT)
                      for line in Path("/proc/self/mountinfo").read_text().splitlines())
    if not mounted:
        raise BootstrapError("The private runtime path is not a mounted persistent disk")
    if empty and any(MOUNT.iterdir()):
        raise BootstrapError("Bootstrap requires a completely empty disk; existing or partial imports are never replayed")
    if empty:
        info = MOUNT.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise BootstrapError("The initial empty disk must be owned by root without public write access")
    if not empty:
        info = MOUNT.stat()
        if info.st_uid != UID or info.st_gid != GID or stat.S_IMODE(info.st_mode) != 0o700:
            raise BootstrapError("The existing private mount ownership changed")


def _fsync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_exclusive(path, raw, mode, *, root_import):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(raw)
        if root_import:
            os.fchown(stream.fileno(), UID, GID)
        os.fchmod(stream.fileno(), mode)
        stream.flush()
        os.fsync(stream.fileno())
    _fsync_directory(path.parent)


def import_bundle(bundle):
    """Root-only writes are confined to this previously empty fixed mount."""
    if os.geteuid() != 0:
        raise BootstrapError("Bootstrap needs root only for initial disk ownership")
    require_mount(empty=True)
    # This is deliberately the first authored file and survives every failure.
    started = {"version": 1, "bootstrap_id": bundle["bootstrap_id"], "bundle_sha256": bundle["bundle_sha256"]}
    _write_exclusive(MOUNT / STARTED, json.dumps(started).encode(), 0o600, root_import=False)
    for name in DIRECTORIES:
        path = MOUNT / name
        path.mkdir(mode=0o700)
        os.chmod(path, 0o700, follow_symlinks=False)
        _fsync_directory(path.parent)
    for name, (data, mode) in sorted(bundle["files"].items()):
        _write_exclusive(MOUNT / name, data, mode, root_import=True)
    # Keep all directories root-only until privileged writes are finished.
    # Ownership transfer cannot expose a parent path to a symlink replacement
    # while root still opens files below it.
    for name in sorted(DIRECTORIES, key=lambda item: item.count("/"), reverse=True):
        os.chown(MOUNT / name, UID, GID, follow_symlinks=False)
    os.chown(MOUNT / STARTED, UID, GID, follow_symlinks=False)
    # Claim only the validated empty mount and paths authored by this import.
    os.chown(MOUNT, UID, GID, follow_symlinks=False)
    os.chmod(MOUNT, 0o700, follow_symlinks=False)
    _fsync_directory(MOUNT)
    return started


def drop_privileges():
    if os.geteuid() != 0:
        raise BootstrapError("The entry point must drop privileges from root")
    os.setgroups([])
    os.setgid(GID)
    os.setuid(UID)
    if (os.getuid(), os.geteuid(), os.getgid(), os.getegid()) != (UID, UID, GID, GID) or os.getgroups():
        raise BootstrapError("Privilege drop failed")
    clean = staging.sanitized_environment(os.environ)
    os.environ.clear()
    os.environ.update(clean)


def finish_import(started):
    if os.geteuid() != UID or os.getegid() != GID:
        raise BootstrapError("Storage qualification must run as the application user")
    initial = MOUNT / INITIAL_CONFIG
    # Each command independently validates the exact imported configuration.
    # No worker or provider key loader is started by these commands.
    for phase in ("handover-check", "handover-reopen"):
        result = subprocess.run([sys.executable, "-m", "app.product.hosted_staging", phase,
            "--config", str(initial)], env=staging.sanitized_environment(os.environ),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90, check=False)
        if result.returncode != 0:
            raise BootstrapError("Destination qualification stopped; preserve this disk for review")
    config = _json(_read_regular(initial, 65536, uid=UID, mode=0o600))
    evidence = MOUNT / "private/destination-reopen.json"
    config["relocation"]["evidence_sha256"] = sha256(_read_regular(evidence, 2 * 1024 * 1024, uid=UID, mode=0o600)).hexdigest()
    final_raw = json.dumps(config, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    _write_exclusive(MOUNT / FINAL_CONFIG, final_raw, 0o600, root_import=False)
    staging.load_config(MOUNT / FINAL_CONFIG)  # Offline final-proof gate; no dispatch.
    completed = started | {"final_config_sha256": sha256(final_raw).hexdigest()}
    _write_exclusive(MOUNT / COMPLETE, json.dumps(completed).encode(), 0o600, root_import=False)


def require_complete(*, expected_sha256=None):
    require_mount(empty=False)
    started = _json(_read_regular(MOUNT / STARTED, 65536, uid=UID, mode=0o600))
    complete = _json(_read_regular(MOUNT / COMPLETE, 65536, uid=UID, mode=0o600))
    if (any(complete.get(key) != value for key, value in started.items())
            or started.get("version") != 1 or not re.fullmatch(r"[0-9a-f]{64}", started.get("bundle_sha256", ""))
            or complete.get("final_config_sha256") != sha256(
                _read_regular(MOUNT / FINAL_CONFIG, 65536, uid=UID, mode=0o600)).hexdigest()):
        raise BootstrapError("The completed import or pinned runtime configuration changed")
    if expected_sha256 is not None and started["bundle_sha256"] != expected_sha256:
        raise BootstrapError("The completed disk does not match the reviewed bootstrap pin")


def exec_application():
    os.execv(sys.executable, [sys.executable, "-m", "app.product.hosted_staging", "serve", "--config", str(MOUNT / FINAL_CONFIG)])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("bootstrap", "start"))
    parser.add_argument("--bundle", type=Path, default=BUNDLE)
    args = parser.parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise BootstrapError("Use the image entry point so it can drop privileges")
        if args.command == "bootstrap":
            expected = os.environ.get("TAFFYBOP_BOOTSTRAP_SHA256", "")
            if not re.fullmatch(r"[0-9a-f]{64}", expected):
                raise BootstrapError("Pin the reviewed bootstrap bundle")
            if (MOUNT / STARTED).exists() or (MOUNT / COMPLETE).exists():
                # Render may restart before its explicit command is changed to
                # start. Completed imports are restart-safe; partial ones stop.
                # Never read the bundle or repeat the original cutover window.
                require_complete(expected_sha256=expected)
                drop_privileges()
            else:
                if args.bundle != BUNDLE or args.bundle.resolve() != BUNDLE:
                    raise BootstrapError("Use the fixed Render secret-file bundle")
                raw = _read_regular(args.bundle, MAX_BUNDLE_BYTES)
                bundle = decode_bundle(raw, expected)
                started = import_bundle(bundle)
                drop_privileges()
                finish_import(started)
        else:
            require_complete()
            drop_privileges()
        exec_application()
        return 0
    except Exception as exc:
        print(json.dumps({"bootstrap_error_type": type(exc).__name__}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
