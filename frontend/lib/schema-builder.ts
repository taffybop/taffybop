/** Pure ordered schema edits. Drafts may have empty sections; saving still uses schemaIssues. */
import { emptySchema, renameSchemaField } from "./extraction-api.ts";
import type { ExtractionSchema, FieldType } from "./extraction-api.ts";

export type BuilderKind = "field" | "section" | "repeating";
export type BuilderType = FieldType | "date";
export const BUILDER_MAX_FIELDS = 100;
export const BUILDER_MAX_DEPTH = 5;

export function schemaStats(value: ExtractionSchema) {
  let fields = 0, sections = 0, repeating = 0, maxDepth = 0;
  function inspect(node: ExtractionSchema, depth: number) {
    maxDepth = Math.max(maxDepth, depth);
    if (node.type === "object") {
      for (const child of Object.values(node.properties ?? {})) {
        fields += 1;
        if (child.type === "object") sections += 1;
        if (child.type === "array") repeating += 1;
        inspect(child, depth + 1);
      }
    } else if (node.type === "array" && node.items) inspect(node.items, depth + 1);
  }
  inspect(value, 0);
  return { fields, sections, repeating, maxDepth, bytes: new TextEncoder().encode(JSON.stringify(value)).length };
}

export function builderLimitIssue(value: ExtractionSchema): string | null {
  const stats = schemaStats(value);
  if (stats.fields > BUILDER_MAX_FIELDS) return "This change would exceed 100 fields and columns. Remove a field first.";
  if (stats.maxDepth > BUILDER_MAX_DEPTH) return "This change would exceed five nested levels. Add this section closer to the top.";
  if (stats.bytes > 65_536) return "This change would exceed the 64 KiB template limit. Shorten descriptions or remove fields.";
  return null;
}

export function builderType(field: ExtractionSchema): BuilderType {
  return field.type === "string" && field.format === "date" ? "date" : field.type;
}

export function childSchema(field: ExtractionSchema): ExtractionSchema | undefined {
  return field.type === "object" ? field : field.type === "array" ? field.items : undefined;
}

export function uniqueFieldName(schema: ExtractionSchema, base: string): string {
  const used = schema.properties ?? {};
  let name = base.slice(0, 64), suffix = 2;
  while (Object.hasOwn(used, name)) {
    const ending = `_${suffix++}`;
    name = base.slice(0, 64 - ending.length) + ending;
  }
  return name;
}

function fieldsOf(schema: ExtractionSchema): [string, ExtractionSchema][] {
  if (schema.type !== "object") throw new Error("Fields must belong to a section or a repeating row.");
  return Object.entries(schema.properties ?? {});
}

function ordered(schema: ExtractionSchema, fields: [string, ExtractionSchema][], required = schema.required ?? []): ExtractionSchema {
  return { ...schema, properties: Object.fromEntries(fields), required: fields.map(([name]) => name).filter((name) => required.includes(name)) };
}

export function addSchemaField(schema: ExtractionSchema, kind: BuilderKind): ExtractionSchema {
  const base = kind === "section" ? "section" : kind === "repeating" ? "rows" : "field";
  const name = uniqueFieldName(schema, base);
  const field: ExtractionSchema = kind === "section" ? emptySchema() : kind === "repeating"
    ? { type: "array", description: "", items: emptySchema(), maxItems: 100 }
    : { type: "string", description: "" };
  return ordered(schema, [...fieldsOf(schema), [name, field]]);
}

export function replaceSchemaField(schema: ExtractionSchema, name: string, field: ExtractionSchema): ExtractionSchema {
  const fields = fieldsOf(schema);
  if (!fields.some(([key]) => key === name)) throw new Error("This field is no longer in the draft.");
  return ordered(schema, fields.map(([key, value]) => [key, key === name ? field : value]));
}

export function removeSchemaField(schema: ExtractionSchema, name: string): ExtractionSchema {
  return ordered(schema, fieldsOf(schema).filter(([key]) => key !== name));
}

export function moveSchemaField(schema: ExtractionSchema, name: string, direction: -1 | 1): ExtractionSchema {
  const fields = fieldsOf(schema), from = fields.findIndex(([key]) => key === name), to = from + direction;
  if (from < 0 || to < 0 || to >= fields.length) return schema;
  [fields[from], fields[to]] = [fields[to], fields[from]];
  return ordered(schema, fields);
}

export function duplicateSchemaField(schema: ExtractionSchema, name: string): ExtractionSchema {
  const fields = fieldsOf(schema), index = fields.findIndex(([key]) => key === name);
  if (index < 0) throw new Error("This field is no longer in the draft.");
  const copyName = uniqueFieldName(schema, `${name.slice(0, 59)}_copy`);
  fields.splice(index + 1, 0, [copyName, structuredClone(fields[index][1])]);
  return ordered(schema, fields, schema.required?.includes(name) ? [...schema.required, copyName] : schema.required);
}

export function setSchemaRequired(schema: ExtractionSchema, name: string, required: boolean): ExtractionSchema {
  const fields = fieldsOf(schema);
  return ordered(schema, fields, required ? [...(schema.required ?? []), name] : (schema.required ?? []).filter((key) => key !== name));
}

export { renameSchemaField };

/** Return the specific metadata removed by a conversion, so the UI can require confirmation. */
export function typeChangeWarnings(field: ExtractionSchema, type: BuilderType): string[] {
  if (builderType(field) === type) return [];
  const warnings: string[] = [], children = childSchema(field);
  if (children && type !== "object" && type !== "array") {
    const count = schemaStats(children).fields;
    if (count) warnings.push(`Removes ${count} nested ${count === 1 ? "field" : "fields"}.`);
  }
  if (field.type === "array" && type !== "array") warnings.push("Removes the repeating-row setting and row limit.");
  if (field.type === "array" && field.items?.description && type !== "array") warnings.push("Removes the separate row-object description.");
  if (field.type === "string" && field.format === "date" && type !== "date") warnings.push("Removes the date format.");
  if (field.type === "string" && field.maxLength !== undefined && !["string", "date"].includes(type)) warnings.push("Removes the text-length limit.");
  return warnings;
}

export function changeSchemaFieldType(field: ExtractionSchema, type: BuilderType): ExtractionSchema {
  if (builderType(field) === type) return field;
  const description = field.description === undefined ? {} : { description: field.description };
  const children = childSchema(field);
  if (type === "object") return { ...(children ? structuredClone(children) : emptySchema()), ...description, type: "object" };
  if (type === "array") return { type: "array", ...description, items: children ? structuredClone(children) : emptySchema(), maxItems: field.maxItems ?? 100 };
  const textLimit = field.type === "string" && field.maxLength !== undefined && ["string", "date"].includes(type) ? { maxLength: field.maxLength } : {};
  if (type === "date") return { type: "string", format: "date", ...textLimit, ...description };
  return { type, ...textLimit, ...description };
}

export function canAddKind(kind: BuilderKind, objectDepth: number, remainingFields: number): boolean {
  // Empty group drafts are allowed, but a newly added group must have room for at least one child.
  const minimumDepth = kind === "field" ? 1 : kind === "section" ? 2 : 3;
  return objectDepth + minimumDepth <= BUILDER_MAX_DEPTH && remainingFields >= (kind === "field" ? 1 : 2);
}
