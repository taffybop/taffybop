"""Explicit control-state publication for a stopped-source cutover only.

The caller supplies the reviewed marker digest separately and must keep all
writers stopped throughout the audit and activation. Strong LIST/GET consistency
is required. No clients, authority, credentials or deployment are created here.
A failed verification never grants permission to start a writer, even if a
conditional create succeeded and its acknowledgement was lost.
"""
from collections.abc import Mapping
from hashlib import sha256
from uuid import UUID

from app.product.control_storage import (
    ControlConflictError, ControlStorageError, ImmutableControlStore, MAX_IMPORT_BYTES,
    MAX_IMPORT_OBJECTS, ObjectPage, PreparedControlImport, _digest, _manifest, _namespace,
    _receipt, _revocation, _uuid,
)
from app.product.submission_journal import canonical


_COLLECTIONS = ("revocations", "submissions")
_PAGE_SIZE = 256


def _validate(store, prepared, pin):
    if (not isinstance(prepared, PreparedControlImport) or not isinstance(prepared.ledger_identity, UUID)
            or not isinstance(prepared.objects, Mapping) or len(prepared.objects) > MAX_IMPORT_OBJECTS
            or _digest(pin) != prepared.ready_manifest_sha256):
        raise ControlStorageError()
    manifest = _manifest(prepared.ready_bytes)
    if (sha256(prepared.ready_bytes).hexdigest() != pin or canonical(manifest) != prepared.ready_bytes
            or manifest["ledger_id"] != str(prepared.ledger_identity)
            or _namespace(store.namespace) != manifest["namespace"]):
        raise ControlStorageError()
    # A frozen dataclass does not imply an immutable backing mapping. Snapshot
    # the approved bytes and validate every envelope before the first store I/O.
    objects = dict(prepared.objects)
    if objects.keys() != manifest["objects"].keys():
        raise ControlStorageError()
    size = 0
    for name, raw in objects.items():
        if type(raw) is not bytes or size + len(raw) > MAX_IMPORT_BYTES:
            raise ControlStorageError()
        size += len(raw)
        if sha256(raw).hexdigest() != manifest["objects"][name]:
            raise ControlStorageError()
        collection, filename = name.split("/")
        validate = _revocation if collection == "revocations" else _receipt
        validate(raw, _uuid(filename[:-5]))
    return manifest, objects


def _listed(store, objects):
    """Require unique, bounded pagination and agreement of every GET and LIST."""
    seen = set()
    for collection in _COLLECTIONS:
        cursor, cursors = None, set()
        # A truncated page must account for at least one unseen, expected name.
        # This also bounds calls for a malicious stream of distinct cursors.
        for _ in range(len(objects) + 1):
            page = store.list_page(collection, limit=_PAGE_SIZE, cursor=cursor)
            if (not isinstance(page, ObjectPage) or not isinstance(page.names, tuple)
                    or len(page.names) > _PAGE_SIZE):
                raise ControlStorageError()
            for name in page.names:
                if (not isinstance(name, str) or name not in objects or not name.startswith(collection + "/")
                        or name in seen):
                    raise ControlConflictError()
                seen.add(name)
            cursor = page.next_cursor
            if cursor is None:
                break
            if (not page.names or not isinstance(cursor, str) or not 0 < len(cursor) <= 8192
                    or not cursor.isprintable()):
                raise ControlStorageError()
            token = sha256(cursor.encode()).digest()
            if token in cursors:
                raise ControlStorageError()
            cursors.add(token)
        else:
            raise ControlStorageError()
    return seen


def _inventory(store, objects, *, allow_partial):
    seen = _listed(store, objects)
    missing = []
    for name, raw in sorted(objects.items()):
        actual = store.read(name)
        if actual is None and name not in seen and allow_partial:
            missing.append(name)
        elif actual is None or name not in seen:
            raise ControlStorageError()
        elif actual != raw:
            raise ControlConflictError()
    return missing


def verify_stopped_inventory(ledger, *, source_handover_sha256):
    """Before the first writer starts, even an extra control object is unexpected."""
    manifest = ledger._ready()
    expected = manifest["objects"]
    if (manifest["source_handover_sha256"] != source_handover_sha256
            or _listed(ledger.store, expected) != set(expected)):
        raise ControlStorageError()
    return ledger.verify_import(limit=len(expected))


def publish_verified_import(store: ImmutableControlStore, prepared: PreparedControlImport, *,
                            expected_ready_sha256: str) -> dict:
    """Resume only an unpublished matching subset. A ready state is read-only.

    Counts describe conditional creates attempted successfully in this call.
    No uncertain writes are retried. On failure, check the destination and use
    the same independently pinned package for any explicit resumption.
    """
    manifest, objects = _validate(store, prepared, expected_ready_sha256)

    def marker_present():
        if _namespace(store.namespace) != manifest["namespace"]:
            raise ControlStorageError()
        raw = store.read("ready.json")
        if raw is not None and raw != prepared.ready_bytes:
            raise ControlConflictError()
        return raw is not None

    ready = marker_present()
    missing = _inventory(store, objects, allow_partial=not ready)
    if not ready:
        for name in missing:
            # Another publisher or a changed target is a cutover error. Never
            # repair an object under a marker, even if our import began first.
            if marker_present():
                raise ControlConflictError()
            store.create(name, objects[name])
        _inventory(store, objects, allow_partial=False)
        if marker_present():
            raise ControlConflictError()
        store.create("ready.json", prepared.ready_bytes)
        if not marker_present():
            raise ControlStorageError()
        _inventory(store, objects, allow_partial=False)
    if not marker_present():
        raise ControlStorageError()
    return {
        "ledger_identity": manifest["ledger_id"],
        "ready_manifest_sha256": expected_ready_sha256,
        "source_handover_sha256": manifest["source_handover_sha256"],
        "objects_verified": len(objects),
        "objects_created": len(missing),
        "published": not ready,
        **{collection: sum(name.startswith(collection + "/") for name in objects)
           for collection in _COLLECTIONS},
    }
