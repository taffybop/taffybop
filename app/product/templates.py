"""Owner-scoped immutable extraction templates and a bounded JSON Schema subset.

Templates describe extraction; saving one never calls a provider or creates a
result. Archived templates remain in storage so existing run snapshots can keep
their exact version references, but cannot be selected for a new run.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from typing import Annotated, Any
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, StringConstraints, field_validator
from psycopg.types.json import Jsonb

from app.product.contracts import Contract, Resource
from app.product.database import Database
from app.product.repository import ResourceNotFound, _owner


MAX_SCHEMA_BYTES = 65_536
MAX_FIELDS = 100
MAX_DEPTH = 5
FIELD_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
RESERVED_FIELDS = {"__proto__", "prototype", "constructor"}


class TemplateConflict(ValueError):
    """The caller edited a version that is no longer current."""


class InvalidTemplateCursor(ValueError):
    pass


def validate_schema(value: Any) -> dict[str, Any]:
    """Validate, copy and bound a non-executable JSON Schema extraction subset."""
    if not isinstance(value, dict):
        raise ValueError("Schema must be an object")
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > MAX_SCHEMA_BYTES:
            raise ValueError("Schema exceeds 64 KiB")
        clean = json.loads(encoded)
    except (TypeError, OverflowError, RecursionError, UnicodeError):
        raise ValueError("Schema must contain bounded JSON data") from None

    count = 0

    def inspect(node: Any, depth: int, *, root: bool = False):
        nonlocal count
        if not isinstance(node, dict) or depth > MAX_DEPTH:
            raise ValueError("Schema exceeds the supported depth")
        kind = node.get("type")
        if not isinstance(kind, str) or kind not in {"string", "number", "integer", "boolean", "object", "array"}:
            raise ValueError("Unsupported field type")
        if root and kind != "object":
            raise ValueError("The root schema must be an object")
        allowed = {"type", "description"}
        if kind == "object":
            allowed |= {"properties", "required", "additionalProperties"}
        elif kind == "array":
            allowed |= {"items", "maxItems"}
        elif kind == "string":
            allowed |= {"format", "maxLength"}
        if set(node) - allowed:
            raise ValueError("Unsupported schema keyword")
        description = node.get("description", "")
        if not isinstance(description, str) or len(description) > 1000 or any(
            not c.isprintable() and c not in "\n\r\t" for c in description
        ):
            raise ValueError("Invalid field description")
        if kind == "object":
            properties = node.get("properties")
            if not isinstance(properties, dict) or not properties:
                raise ValueError("Objects require at least one property")
            count += len(properties)
            if count > MAX_FIELDS:
                raise ValueError("Schema exceeds 100 fields")
            for name, child in properties.items():
                if not FIELD_NAME.fullmatch(name) or name in RESERVED_FIELDS:
                    raise ValueError("Field names must be safe identifiers")
                inspect(child, depth + 1)
            required = node.get("required", [])
            if (not isinstance(required, list) or any(not isinstance(name, str) for name in required)
                    or len(set(required)) != len(required) or set(required) - properties.keys()):
                raise ValueError("Required fields must name unique properties")
            if "additionalProperties" in node and node["additionalProperties"] is not False:
                raise ValueError("Additional properties are not supported")
        elif kind == "array":
            items = node.get("items")
            if not isinstance(items, dict) or items.get("type") != "object":
                raise ValueError("Repeating rows require object items")
            maximum = node.get("maxItems", 100)
            if type(maximum) is not int or not 1 <= maximum <= 100:
                raise ValueError("Repeating rows must be bounded to 1-100 items")
            inspect(items, depth + 1)
        elif kind == "string":
            if "format" in node and node["format"] != "date":
                raise ValueError("Only the date string format is supported")
            maximum = node.get("maxLength", 10_000)
            if type(maximum) is not int or not 1 <= maximum <= 10_000:
                raise ValueError("String length must be bounded to 1-10000")

    inspect(clean, 0, root=True)
    return clean


class TemplateInput(Contract):
    name: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=120)]
    description: Annotated[str, StringConstraints(strict=True, max_length=2000)] = ""
    json_schema: dict[str, Any]

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        if not value.strip() or any(not char.isprintable() for char in value):
            raise ValueError("Template names must be printable")
        return value

    @field_validator("description")
    @classmethod
    def valid_description(cls, value: str) -> str:
        if any(not char.isprintable() and char not in "\n\r\t" for char in value):
            raise ValueError("Template descriptions cannot contain controls")
        return value

    @field_validator("json_schema", mode="before")
    @classmethod
    def valid_schema(cls, value):
        return validate_schema(value)


class TemplateUpdate(TemplateInput):
    expected_version: Annotated[int, Field(strict=True, ge=1)]


class TemplateVersion(Resource, TemplateInput):
    id: UUID
    version_id: UUID
    version: Annotated[int, Field(strict=True, ge=1)]
    created_at: AwareDatetime
    updated_at: AwareDatetime


class TemplateList(Resource):
    templates: tuple[TemplateVersion, ...]
    next_cursor: str | None = None


class TemplateVersionList(Resource):
    versions: tuple[TemplateVersion, ...]
    next_cursor: str | None = None


def _fingerprint(schema: dict[str, Any]) -> str:
    return sha256(json.dumps(schema, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _property_order(schema, location=""):
    if schema["type"] == "object":
        result = {location: list(schema["properties"])}
        for name, child in schema["properties"].items():
            result.update(_property_order(child, location + "/properties/" + name))
        return result
    if schema["type"] == "array":
        return _property_order(schema["items"], location + "/items")
    return {}


def _ordered_schema(schema, order, location=""):
    value = dict(schema)
    if schema["type"] == "object":
        names = order.get(location, list(schema["properties"]))
        if len(names) != len(set(names)) or set(names) != set(schema["properties"]):
            raise ValueError("Stored template order does not match its schema")
        value["properties"] = {name: _ordered_schema(schema["properties"][name], order, location + "/properties/" + name)
                               for name in names}
    elif schema["type"] == "array":
        value["items"] = _ordered_schema(schema["items"], order, location + "/items")
    return value


class TemplateRepository:
    def __init__(self, database: Database, *, enforce_resource_limits: bool = False):
        self.database = database
        self.enforce_resource_limits = enforce_resource_limits

    @staticmethod
    def _template(conn, owner: str, template_id: UUID, *, lock=False, include_archived=False):
        row = conn.execute(
            "SELECT * FROM product.templates WHERE owner_key=%s AND id=%s"
            + ("" if include_archived else " AND archived_at IS NULL")
            + (" FOR UPDATE" if lock else ""), (owner, template_id),
        ).fetchone()
        if row is None:
            raise ResourceNotFound()
        return row

    @staticmethod
    def _model(template, version) -> TemplateVersion:
        return TemplateVersion(id=template["id"], version_id=version["id"], version=version["version"],
            name=version["name"], description=version["description"],
            json_schema=_ordered_schema(version["json_schema"], version["property_order"]),
            created_at=template["created_at"].astimezone(timezone.utc),
            updated_at=version["created_at"].astimezone(timezone.utc))

    @staticmethod
    def _version(conn, owner, template_id, version):
        row = conn.execute("""SELECT v.*,o.property_order FROM product.template_versions v
            JOIN product.template_property_orders o ON o.version_id=v.id
            WHERE v.owner_key=%s AND v.template_id=%s AND v.version=%s""", (owner, template_id, version)).fetchone()
        if row is None:
            raise ResourceNotFound()
        return row

    @staticmethod
    def schema_for_version(conn, version_id):
        row = conn.execute("""SELECT v.json_schema,o.property_order FROM product.template_versions v
            JOIN product.template_property_orders o ON o.version_id=v.id WHERE v.id=%s""", (version_id,)).fetchone()
        if row is None:
            raise ResourceNotFound()
        return _ordered_schema(row["json_schema"], row["property_order"])

    def create(self, owner: str, value: TemplateInput) -> TemplateVersion:
        owner = _owner(owner)
        value = TemplateInput.model_validate(value.model_dump())
        identity, version_id, now = uuid4(), uuid4(), datetime.now(timezone.utc)
        with self.database.connect() as conn:
            conn.execute("INSERT INTO product.owners(owner_key) VALUES (%s) ON CONFLICT DO NOTHING", (owner,))
            if self.enforce_resource_limits:
                from app.product.retention import admit_template
                admit_template(conn, owner)
            conn.execute("""INSERT INTO product.templates(id,owner_key,current_version,created_at,updated_at)
                VALUES (%s,%s,1,%s,%s)""", (identity, owner, now, now))
            self._insert_version(conn, owner, identity, version_id, 1, value, now)
            return self._model(self._template(conn, owner, identity), self._version(conn, owner, identity, 1))

    @staticmethod
    def _insert_version(conn, owner, template_id, identity, version, value, now):
        conn.execute("""INSERT INTO product.template_versions
            (id,owner_key,template_id,version,name,description,json_schema,schema_sha256,created_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (identity, owner, template_id, version, value.name, value.description,
             Jsonb(value.json_schema), _fingerprint(value.json_schema), now))
        conn.execute("INSERT INTO product.template_property_orders(version_id,property_order) VALUES (%s,%s)",
                     (identity, Jsonb(_property_order(value.json_schema))))

    def update(self, owner: str, template_id: UUID, value: TemplateUpdate) -> TemplateVersion:
        owner = _owner(owner)
        value = TemplateUpdate.model_validate(value.model_dump())
        with self.database.connect() as conn:
            template = self._template(conn, owner, template_id, lock=True)
            if template["current_version"] != value.expected_version:
                raise TemplateConflict("The template changed. Reload before saving a new version.")
            version, now = template["current_version"] + 1, datetime.now(timezone.utc)
            self._insert_version(conn, owner, template_id, uuid4(), version, value, now)
            conn.execute("UPDATE product.templates SET current_version=%s,updated_at=%s WHERE id=%s",
                         (version, now, template_id))
            return self._model(template, self._version(conn, owner, template_id, version))

    def get(self, owner: str, template_id: UUID, version: int | None = None, *, include_archived=False) -> TemplateVersion:
        owner = _owner(owner)
        with self.database.connect() as conn:
            template = self._template(conn, owner, template_id, include_archived=include_archived)
            selected = template["current_version"] if version is None else version
            if type(selected) is not int or selected < 1:
                raise ResourceNotFound()
            return self._model(template, self._version(conn, owner, template_id, selected))

    def archive(self, owner: str, template_id: UUID) -> None:
        with self.database.connect() as conn:
            template = self._template(conn, _owner(owner), template_id, lock=True, include_archived=True)
            if template["archived_at"] is None:
                conn.execute("UPDATE product.templates SET archived_at=clock_timestamp() WHERE id=%s", (template_id,))

    @staticmethod
    def _encode_cursor(owner, namespace, values):
        payload = [sha256(owner.encode()).hexdigest(), namespace, *values]
        return base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")

    @staticmethod
    def _decode_cursor(owner, namespace, cursor):
        try:
            if not isinstance(cursor, str) or not cursor or len(cursor) > 2048 or not cursor.isascii():
                raise ValueError()
            values = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
            if not isinstance(values, list) or values[:2] != [sha256(owner.encode()).hexdigest(), namespace]:
                raise ValueError()
            return values[2:]
        except (ValueError, TypeError, UnicodeError):
            raise InvalidTemplateCursor("The template cursor is invalid.") from None

    def list(self, owner: str, *, limit: int = 25, cursor: str | None = None) -> TemplateList:
        owner = _owner(owner)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid page limit")
        before = None
        if cursor is not None:
            try:
                stamp, identity = self._decode_cursor(owner, "templates", cursor)
                stamp = datetime.fromisoformat(stamp)
                if stamp.tzinfo is None:
                    raise ValueError()
                before = (stamp, UUID(identity))
            except (ValueError, TypeError, OverflowError):
                raise InvalidTemplateCursor("The template cursor is invalid.") from None
        with self.database.connect() as conn:
            rows = conn.execute("""SELECT * FROM product.templates WHERE owner_key=%s AND archived_at IS NULL"""
                + (" AND (created_at,id)<(%s,%s)" if before else "")
                + " ORDER BY created_at DESC,id DESC LIMIT %s", (owner, *(before or ()), limit + 1)).fetchall()
            items = tuple(self._model(row, self._version(conn, owner, row["id"], row["current_version"])) for row in rows[:limit])
        next_cursor = (self._encode_cursor(owner, "templates", [rows[limit-1]["created_at"].isoformat(), str(rows[limit-1]["id"])])
                       if len(rows) > limit else None)
        return TemplateList(templates=items, next_cursor=next_cursor)

    def versions(self, owner: str, template_id: UUID, *, limit: int = 25, cursor: str | None = None) -> TemplateVersionList:
        owner = _owner(owner)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid page limit")
        before = None
        if cursor is not None:
            values = self._decode_cursor(owner, str(template_id), cursor)
            if len(values) != 1 or type(values[0]) is not int or values[0] < 1:
                raise InvalidTemplateCursor("The template cursor is invalid.")
            before = values[0]
        with self.database.connect() as conn:
            template = self._template(conn, owner, template_id)
            rows = conn.execute("""SELECT v.*,o.property_order FROM product.template_versions v
                JOIN product.template_property_orders o ON o.version_id=v.id WHERE v.owner_key=%s AND v.template_id=%s"""
                + (" AND v.version<%s" if before else "") + " ORDER BY v.version DESC LIMIT %s",
                (owner, template_id, *((before,) if before else ()), limit + 1)).fetchall()
            items = tuple(self._model(template, row) for row in rows[:limit])
        next_cursor = (self._encode_cursor(owner, str(template_id), [rows[limit-1]["version"]]) if len(rows) > limit else None)
        return TemplateVersionList(versions=items, next_cursor=next_cursor)
