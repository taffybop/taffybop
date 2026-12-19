/** Owner-scoped template API and the bounded extraction schema shared by the editors. */
import { isProductId, ProductApiError } from "./product-api.ts";
import type { ProductRequestOptions } from "./product-api.ts";

export type FieldType = "string" | "number" | "integer" | "boolean" | "object" | "array";
export type ExtractionModel = "gemma4" | "sarvam-105b";
export const isExtractionModel = (value: unknown): value is ExtractionModel => value === "gemma4" || value === "sarvam-105b";
export interface ExtractionSchema {
  type: FieldType;
  description?: string;
  format?: "date";
  properties?: Record<string, ExtractionSchema>;
  required?: string[];
  additionalProperties?: false;
  items?: ExtractionSchema;
  maxItems?: number;
  maxLength?: number;
}
export interface ExtractionTemplate {
  schema_version: "2.0";
  id: string;
  version_id: string;
  version: number;
  name: string;
  description: string;
  json_schema: ExtractionSchema;
  created_at: string;
  updated_at: string;
}
export interface TemplateDraft { name: string; description: string; json_schema: ExtractionSchema }
export interface TemplateList { schema_version: "2.0"; templates: ExtractionTemplate[]; next_cursor: string | null }
export interface TemplateVersions { schema_version: "2.0"; versions: ExtractionTemplate[]; next_cursor: string | null }
export type ExtractionValue = null | boolean | number | string | ExtractionValue[] | { [key: string]: ExtractionValue };
export interface ExtractionField {
  path: string; value: ExtractionValue; status: "found" | "missing" | "ambiguous" | "invalid";
  evidence: { page_number: number; quote: string }[]; issues: string[];
}
export interface ExtractionRun {
  schema_version: "2.0"; id: string; document_id: string; parse_result_id: string; template_id: string;
  template_version: number; template_version_id: string;
  status: "queued" | "extracting" | "submission_unknown" | "succeeded" | "needs_review" | "failed";
  created_at: string; updated_at: string; values: Record<string, ExtractionValue> | null;
  fields: ExtractionField[]; issues: string[]; review_revision: number; evidence_kind: "simulation" | "unverified";
  raw_artifact: { id: string; sha256: string; size_bytes: number; media_type: string } | null;
  model?: string; provider_model?: string | null;
  usage: {
    input_tokens: number | null; output_tokens: number | null; cost_usd: string | null;
    estimated_cost_inr?: string | null; estimate_price_version?: string | null; billed_cost_inr?: null;
  };
}
export interface ExtractionReview {
  schema_version: "2.0"; id: string; extraction_id: string; revision: number;
  values: Record<string, ExtractionValue>; approved: boolean; created_at: string;
}
export interface ExtractionConfig {
  schema_version: "2.0"; enabled: boolean; disabled_reason: string | null;
  readiness?: "ready" | "blocked" | "needs_review";
  recommended_model?: ExtractionModel | null;
  available_models?: ExtractionModel[];
  selected_model?: ExtractionModel | null;
  modality?: "text" | "images" | null;
  reason_code?: string; reason?: string;
  classification?: "simple" | "complex" | "visual" | null;
  classification_source?: "server_known_source" | "document_structure" | null;
  execution_mode?: "operational";
  execution_authorized?: boolean; expires_at?: string | null;
}

const object = (value: unknown): value is Record<string, unknown> => typeof value === "object" && value !== null && !Array.isArray(value);
const identifier = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/;
const reservedNames = new Set(["__proto__", "prototype", "constructor"]);
const fieldTypes = new Set(["string", "number", "integer", "boolean", "object", "array"]);
const MAX_RESPONSE = 8 * 1024 * 1024;

/** Return actionable draft errors without changing or normalizing the user's schema. */
export function schemaIssues(value: unknown): string[] {
  const issues: string[] = [];
  let fields = 0;
  if (new TextEncoder().encode(JSON.stringify(value) ?? "").length > 65_536) return ["The schema must be 64 KiB or smaller."];
  function inspect(node: unknown, path: string, depth: number) {
    if (issues.length >= 8) return;
    if (depth > 5) { issues.push(`${path}: use no more than five nested levels.`); return; }
    if (!object(node) || !fieldTypes.has(node.type as string)) { issues.push(`${path}: choose a supported field type.`); return; }
    const allowed = new Set(["type", "description", ...(node.type === "object" ? ["properties", "required", "additionalProperties"] : node.type === "array" ? ["items", "maxItems"] : node.type === "string" ? ["format", "maxLength"] : [])]);
    if (Object.keys(node).some((key) => !allowed.has(key))) issues.push(`${path}: the schema contains an unsupported keyword.`);
    if (node.description !== undefined && (typeof node.description !== "string" || node.description.length > 1000)) issues.push(`${path}: descriptions must be 1,000 characters or fewer.`);
    if (node.type === "string" && node.format !== undefined && node.format !== "date") issues.push(`${path}: only the date format is supported.`);
    if (node.type === "string" && node.maxLength !== undefined && (!Number.isSafeInteger(node.maxLength) || Number(node.maxLength) < 1 || Number(node.maxLength) > 10_000)) issues.push(`${path}: choose a text length from 1 to 10,000.`);
    if (node.type === "object") {
      if (!object(node.properties)) { issues.push(`${path}: define an object of named properties.`); return; }
      if (node.additionalProperties !== undefined && node.additionalProperties !== false) issues.push(`${path}: additionalProperties must be false.`);
      const names = Object.keys(node.properties);
      if (!names.length) issues.push(`${path}: add at least one field.`);
      fields += names.length;
      if (node.required !== undefined && (!Array.isArray(node.required) || node.required.some((name) => typeof name !== "string" || !names.includes(name)) || new Set(node.required).size !== node.required.length)) issues.push(`${path}: required fields must name unique existing properties.`);
      for (const [name, field] of Object.entries(node.properties)) {
        if (!identifier.test(name) || reservedNames.has(name)) issues.push(`${path}: field names must be safe identifiers with up to 64 letters, digits or underscores.`);
        inspect(field, `${path}.${name}`, depth + 1);
      }
    }
    if (node.type === "array") {
      if (!object(node.items) || node.items.type !== "object") { issues.push(`${path}: repeating rows must contain an object of columns.`); return; }
      if (node.maxItems !== undefined && (!Number.isSafeInteger(node.maxItems) || Number(node.maxItems) < 1 || Number(node.maxItems) > 100)) issues.push(`${path}: choose a row limit from 1 to 100.`);
      inspect(node.items, `${path}[]`, depth + 1);
    }
  }
  if (!object(value) || value.type !== "object") return ["The top-level schema must be an object."];
  inspect(value, "Schema", 0);
  if (fields > 100) issues.push("Use no more than 100 fields and columns in total.");
  return issues.slice(0, 8);
}

export function parseSchema(text: string): { schema: ExtractionSchema | null; issues: string[] } {
  if (new TextEncoder().encode(text).length > 262_144) return { schema: null, issues: ["The JSON draft is too large. Keep it under 256 KiB, including formatting."] };
  let value: unknown;
  try { value = JSON.parse(text); } catch { return { schema: null, issues: ["Enter valid JSON. Your last valid field layout is preserved."] }; }
  const issues = schemaIssues(value);
  return { schema: issues.length ? null : value as ExtractionSchema, issues };
}

export function emptySchema(): ExtractionSchema { return { type: "object", properties: {}, required: [], additionalProperties: false }; }

/** Rename in place so column order and required membership survive editor changes. */
export function renameSchemaField(schema: ExtractionSchema, oldName: string, newName: string): ExtractionSchema {
  if (!identifier.test(newName) || reservedNames.has(newName)) throw new Error("Use a safe field name starting with a letter or underscore, with up to 64 letters, digits or underscores.");
  if (oldName !== newName && Object.hasOwn(schema.properties ?? {}, newName)) throw new Error("Another field already uses that name.");
  return { ...schema, properties: Object.fromEntries(Object.entries(schema.properties ?? {}).map(([name, field]) => [name === oldName ? newName : name, field])), required: (schema.required ?? []).map((name) => name === oldName ? newName : name) };
}

function idPath(value: string): string {
  if (!isProductId(value)) throw new ProductApiError("invalid_id", "This template identifier is invalid.");
  return value.toLowerCase();
}
const positive = (value: unknown): value is number => typeof value === "number" && Number.isSafeInteger(value) && value > 0;
const date = (value: unknown) => typeof value === "string" && Number.isFinite(Date.parse(value));
function template(value: unknown): value is ExtractionTemplate {
  return object(value) && value.schema_version === "2.0" && isProductId(value.id) && isProductId(value.version_id)
    && positive(value.version) && typeof value.name === "string" && value.name.length > 0 && value.name.length <= 120
    && typeof value.description === "string" && value.description.length <= 2000 && date(value.created_at) && date(value.updated_at)
    && schemaIssues(value.json_schema).length === 0;
}
function invalid(): never { throw new ProductApiError("invalid_response", "The template server returned an unsupported response."); }

async function request(path: string, init: RequestInit = {}, options: ProductRequestOptions = {}, raw = false): Promise<unknown> {
  if (options.signal?.aborted) throw new DOMException("Request stopped.", "AbortError");
  const controller = new AbortController();
  const abort = () => controller.abort();
  options.signal?.addEventListener("abort", abort, { once: true });
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; controller.abort(); }, options.timeoutMs ?? 30_000);
  try {
    const response = await fetch(path, { ...init, cache: "no-store", credentials: "same-origin", redirect: "error", signal: controller.signal });
    if (Number(response.headers.get("content-length")) > MAX_RESPONSE) { await response.body?.cancel(); throw new ProductApiError("response_too_large", "The template response is too large to open."); }
    const reader = response.body?.getReader();
    const parts: Uint8Array[] = []; let size = 0;
    try {
      if (reader) while (true) {
        const part = await reader.read(); if (part.done) break;
        size += part.value.byteLength;
        if (size > MAX_RESPONSE) { await reader.cancel(); throw new ProductApiError("response_too_large", "The template response is too large to open."); }
        parts.push(part.value);
      }
    } finally { reader?.releaseLock(); }
    const bytes = new Uint8Array(size); let offset = 0;
    for (const part of parts) { bytes.set(part, offset); offset += part.byteLength; }
    let value: unknown = null;
    try {
      const decoded = new TextDecoder("utf-8", { fatal: true, ignoreBOM: raw }).decode(bytes);
      if (response.ok && raw) return decoded;
      if (size) value = JSON.parse(decoded);
    } catch { if (response.ok) invalid(); }
    if (!response.ok) {
      const detail = object(value) && object(value.error) ? value.error : null;
      throw new ProductApiError(detail && typeof detail.code === "string" ? detail.code : "request_failed", detail && typeof detail.message === "string" && detail.message.length <= 2000 ? detail.message : `The template request failed (HTTP ${response.status}).`, response.status);
    }
    if (response.status === 204) return null;
    return value;
  } catch (failure) {
    if (options.signal?.aborted) throw new DOMException("Request stopped.", "AbortError");
    if (timedOut) throw new ProductApiError("request_timeout", "The server took too long to respond. Refresh the template list before saving again.");
    if (failure instanceof ProductApiError) throw failure;
    throw new ProductApiError("network_error", "The template server could not be reached. Check your connection and try again.");
  } finally { clearTimeout(timer); options.signal?.removeEventListener("abort", abort); }
}
function jsonBody(value: unknown): RequestInit { return { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(value) }; }
function validatedDraft(draft: TemplateDraft): TemplateDraft {
  if (typeof draft.name !== "string" || !draft.name.trim() || draft.name.length > 120 || /[\u0000-\u001f\u007f]/u.test(draft.name)
      || typeof draft.description !== "string" || draft.description.length > 2000) throw new ProductApiError("invalid_template", "Provide a template name and a description of 2,000 characters or fewer.");
  const issues = schemaIssues(draft.json_schema);
  if (issues.length) throw new ProductApiError("invalid_schema", issues.join(" "));
  return { name: draft.name, description: draft.description, json_schema: draft.json_schema };
}
const cursorValid = (value: unknown) => value === null || typeof value === "string" && value.length > 0 && value.length <= 2048;

export async function listTemplates(cursor: string | null = null, options: ProductRequestOptions = {}): Promise<TemplateList> {
  if (!cursorValid(cursor)) throw new ProductApiError("invalid_cursor", "The template page identifier is invalid.");
  const query = new URLSearchParams({ limit: "25" }); if (cursor) query.set("cursor", cursor);
  const value = await request(`/v2/templates?${query}`, {}, options);
  if (!object(value) || value.schema_version !== "2.0" || !Array.isArray(value.templates) || value.templates.length > 25 || !value.templates.every(template) || !cursorValid(value.next_cursor)) invalid();
  return value as unknown as TemplateList;
}
export async function getTemplate(id: string, options: ProductRequestOptions = {}): Promise<ExtractionTemplate> {
  const expected = idPath(id); const value = await request(`/v2/templates/${expected}`, {}, options);
  if (!template(value) || value.id !== expected) invalid(); return value;
}
export async function createTemplate(draft: TemplateDraft, options: ProductRequestOptions = {}): Promise<ExtractionTemplate> {
  const value = await request("/v2/templates", jsonBody(validatedDraft(draft)), options);
  if (!template(value) || value.version !== 1) invalid(); return value;
}
export async function saveTemplateVersion(id: string, expectedVersion: number, draft: TemplateDraft, options: ProductRequestOptions = {}): Promise<ExtractionTemplate> {
  const expected = idPath(id);
  if (!positive(expectedVersion)) throw new ProductApiError("invalid_version", "Choose a valid saved template version.");
  const value = await request(`/v2/templates/${expected}/versions`, jsonBody({ ...validatedDraft(draft), expected_version: expectedVersion }), options);
  if (!template(value) || value.id !== expected || value.version !== expectedVersion + 1) invalid(); return value;
}
export async function listTemplateVersions(id: string, options: ProductRequestOptions = {}, cursor: string | null = null): Promise<TemplateVersions> {
  if (!cursorValid(cursor)) throw new ProductApiError("invalid_cursor", "The template history identifier is invalid.");
  const expected = idPath(id); const query = cursor ? `?${new URLSearchParams({ cursor })}` : "";
  const value = await request(`/v2/templates/${expected}/versions${query}`, {}, options);
  if (!object(value) || value.schema_version !== "2.0" || !Array.isArray(value.versions) || !value.versions.every((item) => template(item) && item.id === expected) || !cursorValid(value.next_cursor)) invalid();
  return value as unknown as TemplateVersions;
}
export async function getTemplateVersion(id: string, version: number, options: ProductRequestOptions = {}): Promise<ExtractionTemplate> {
  const expected = idPath(id);
  if (!positive(version)) throw new ProductApiError("invalid_version", "Choose a valid saved template version.");
  const value = await request(`/v2/templates/${expected}/versions/${version}`, {}, options);
  if (!template(value) || value.id !== expected || value.version !== version) invalid(); return value;
}
export async function archiveTemplate(id: string, options: ProductRequestOptions = {}): Promise<void> {
  const value = await request(`/v2/templates/${idPath(id)}`, { method: "DELETE" }, options);
  if (value !== null) invalid();
}

const nonnegative = (value: unknown): value is number => typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
const stringList = (value: unknown): value is string[] => Array.isArray(value) && value.every((item) => typeof item === "string");
const boundedText = (value: unknown, maximum = 200) => typeof value === "string" && value.length > 0 && value.length <= maximum;
const optionalAmount = (value: unknown) => value === undefined || value === null || typeof value === "string" && value.length <= 64 && /^\d+(\.\d+)?([Ee][+-]?\d+)?$/.test(value) && Number.isFinite(Number(value));
function safeValues(value: unknown): boolean {
  const pending: { value: unknown; depth: number }[] = [{ value, depth: 0 }]; let visited = 0;
  while (pending.length) {
    const item = pending.pop()!;
    if (++visited > 100_000 || item.depth > 12) return false;
    if (item.value === null || typeof item.value === "boolean" || typeof item.value === "string") continue;
    if (typeof item.value === "number") { if (!Number.isFinite(item.value) || Number.isInteger(item.value) && !Number.isSafeInteger(item.value)) return false; continue; }
    if (!Array.isArray(item.value) && !object(item.value)) return false;
    for (const child of Object.values(item.value)) pending.push({ value: child, depth: item.depth + 1 });
  }
  return true;
}
function field(value: unknown): value is ExtractionField {
  return object(value) && typeof value.path === "string" && value.path.startsWith("/") && Object.hasOwn(value, "value") && safeValues(value.value)
    && ["found", "missing", "ambiguous", "invalid"].includes(value.status as string) && stringList(value.issues)
    && Array.isArray(value.evidence) && value.evidence.every((item) => object(item) && positive(item.page_number) && typeof item.quote === "string");
}
function run(value: unknown): value is ExtractionRun {
  return object(value) && value.schema_version === "2.0" && [value.id, value.document_id, value.parse_result_id, value.template_id, value.template_version_id].every(isProductId)
    && positive(value.template_version) && date(value.created_at) && date(value.updated_at)
    && ["queued", "extracting", "submission_unknown", "succeeded", "needs_review", "failed"].includes(value.status as string)
    && (value.values === null || object(value.values) && safeValues(value.values)) && Array.isArray(value.fields) && value.fields.length <= 10_000 && value.fields.every(field)
    && stringList(value.issues) && nonnegative(value.review_revision) && ["simulation", "unverified"].includes(value.evidence_kind as string)
    && (value.model === undefined || boundedText(value.model))
    && (value.provider_model === undefined || value.provider_model === null || boundedText(value.provider_model))
    && (value.raw_artifact === null || object(value.raw_artifact) && isProductId(value.raw_artifact.id) && typeof value.raw_artifact.sha256 === "string" && /^[a-f0-9]{64}$/.test(value.raw_artifact.sha256) && positive(value.raw_artifact.size_bytes) && value.raw_artifact.media_type === "application/json")
    && object(value.usage) && (value.usage.input_tokens === null || nonnegative(value.usage.input_tokens))
    && (value.usage.output_tokens === null || nonnegative(value.usage.output_tokens))
    && (value.usage.cost_usd === null || typeof value.usage.cost_usd === "string" && /^\d+(\.\d+)?([Ee][+-]?\d+)?$/.test(value.usage.cost_usd))
    && optionalAmount(value.usage.estimated_cost_inr)
    && (value.usage.estimate_price_version === undefined || value.usage.estimate_price_version === null || boundedText(value.usage.estimate_price_version))
    && (value.usage.billed_cost_inr === undefined || value.usage.billed_cost_inr === null);
}
function review(value: unknown): value is ExtractionReview {
  return object(value) && value.schema_version === "2.0" && isProductId(value.id) && isProductId(value.extraction_id)
    && positive(value.revision) && object(value.values) && safeValues(value.values) && typeof value.approved === "boolean" && date(value.created_at);
}
export const isTerminalExtraction = (value: ExtractionRun) => ["succeeded", "needs_review", "failed"].includes(value.status);
export function isExtractionAvailable(config: ExtractionConfig | null, now = Date.now()): boolean {
  return Boolean(config?.enabled && (config.readiness === undefined || config.readiness === "ready")
    && (config.execution_mode !== "operational" || config.execution_authorized === true)
    && (!config.expires_at || Date.parse(config.expires_at) > now));
}
export async function getExtractionConfig(options: ProductRequestOptions = {}, parseResultId: string | null = null): Promise<ExtractionConfig> {
  const query = parseResultId === null ? "" : `?${new URLSearchParams({ parse_result_id: idPath(parseResultId) })}`;
  const value = await request(`/v2/extractions/config${query}`, {}, options);
  if (!object(value) || value.schema_version !== "2.0" || typeof value.enabled !== "boolean"
      || !(value.disabled_reason === null || typeof value.disabled_reason === "string")
      || (!value.enabled && !value.disabled_reason)
      || (value.readiness !== undefined && (!["ready", "blocked", "needs_review"].includes(value.readiness as string) || value.enabled !== (value.readiness === "ready")))
      || (value.recommended_model !== undefined && value.recommended_model !== null && !isExtractionModel(value.recommended_model))
      || ((value.available_models === undefined) !== (value.selected_model === undefined))
      || (value.available_models !== undefined && (!Array.isArray(value.available_models)
          || value.available_models.length > 2 || !value.available_models.every(isExtractionModel)
          || new Set(value.available_models).size !== value.available_models.length
          || !(value.selected_model === null || isExtractionModel(value.selected_model) && value.available_models.includes(value.selected_model))
          || value.enabled && value.available_models.length > 0 && value.selected_model === null))
      || (value.modality !== undefined && value.modality !== null && !["text", "images"].includes(value.modality as string))
      || (value.reason_code !== undefined && !boundedText(value.reason_code))
      || (value.reason !== undefined && !boundedText(value.reason, 2000))
      || (value.classification !== undefined && value.classification !== null && !["simple", "complex", "visual"].includes(value.classification as string))
      || (value.classification_source !== undefined && value.classification_source !== null
          && value.classification_source !== "server_known_source"
          && !(value.classification_source === "document_structure" && value.execution_mode === "operational"))
      || (value.execution_mode !== undefined && value.execution_mode !== "operational")
      || (value.execution_authorized !== undefined && typeof value.execution_authorized !== "boolean")
      || (value.execution_authorized === true && (value.execution_mode !== "operational" || !value.enabled || value.readiness !== "ready"))
      || (value.expires_at !== undefined && value.expires_at !== null && !date(value.expires_at))) invalid();
  return value as unknown as ExtractionConfig;
}
export async function listExtractions(documentId: string, options: ProductRequestOptions = {}, cursor: string | null = null): Promise<{ schema_version: "2.0"; extractions: ExtractionRun[]; next_cursor: string | null }> {
  if (!cursorValid(cursor)) throw new ProductApiError("invalid_cursor", "The extraction history identifier is invalid.");
  const expected = idPath(documentId); const query = new URLSearchParams({ document_id: expected }); if (cursor) query.set("cursor", cursor);
  const value = await request(`/v2/extractions?${query}`, {}, options);
  if (!object(value) || value.schema_version !== "2.0" || !Array.isArray(value.extractions) || !value.extractions.every((item) => run(item) && item.document_id === expected) || !cursorValid(value.next_cursor)) invalid();
  return value as unknown as { schema_version: "2.0"; extractions: ExtractionRun[]; next_cursor: string | null };
}
export async function getExtraction(id: string, options: ProductRequestOptions = {}): Promise<ExtractionRun> {
  const expected = idPath(id); const value = await request(`/v2/extractions/${expected}`, {}, options);
  if (!run(value) || value.id !== expected) invalid(); return value;
}
export async function createExtraction(parseResultId: string, templateId: string, templateVersion: number, idempotencyKey: string, options: ProductRequestOptions = {}, model?: ExtractionModel): Promise<ExtractionRun> {
  const parsed = idPath(parseResultId); const selected = idPath(templateId);
  if (!positive(templateVersion) || !/^[A-Za-z0-9_-]{1,128}$/.test(idempotencyKey)) throw new ProductApiError("invalid_request", "Choose a valid template version and request identifier.");
  if (model !== undefined && !isExtractionModel(model)) throw new ProductApiError("invalid_model", "Choose an available extraction model.");
  const init = jsonBody({ parse_result_id: parsed, template_id: selected, template_version: templateVersion, ...(model === undefined ? {} : { model }) });
  const value = await request("/v2/extractions", { ...init, headers: { ...init.headers, "Idempotency-Key": idempotencyKey } }, options);
  if (!run(value) || value.parse_result_id !== parsed || value.template_id !== selected || value.template_version !== templateVersion
      || model !== undefined && value.model !== model) invalid(); return value;
}
export async function listExtractionReviews(id: string, options: ProductRequestOptions = {}): Promise<ExtractionReview[]> {
  const expected = idPath(id); const value = await request(`/v2/extractions/${expected}/reviews`, {}, options);
  if (!object(value) || value.schema_version !== "2.0" || !Array.isArray(value.reviews) || !value.reviews.every((item) => review(item) && item.extraction_id === expected)) invalid();
  return value.reviews as ExtractionReview[];
}
export async function saveExtractionReview(id: string, expectedRevision: number, values: Record<string, ExtractionValue>, approved: boolean, options: ProductRequestOptions = {}): Promise<ExtractionReview> {
  const expected = idPath(id);
  if (!nonnegative(expectedRevision) || !object(values) || !safeValues(values) || typeof approved !== "boolean") throw new ProductApiError("invalid_review", "Provide a valid review revision and values. Whole numbers must stay within the supported exact range.");
  const value = await request(`/v2/extractions/${expected}/reviews`, jsonBody({ expected_revision: expectedRevision, values, approved }), options);
  if (!review(value) || value.extraction_id !== expected || value.revision !== expectedRevision + 1) invalid(); return value;
}
export function extractionExportUrl(id: string, format: "json" | "csv", revision: "original" | number = "original"): string {
  if (!["json", "csv"].includes(format) || !(revision === "original" || positive(revision))) throw new ProductApiError("invalid_revision", "Choose a valid export format and revision.");
  return `/v2/extractions/${idPath(id)}/export?${new URLSearchParams({ format, revision: String(revision) })}`;
}
export function extractionRawUrl(id: string): string { return `/v2/extractions/${idPath(id)}/raw`; }
export async function getExtractionRawPreview(id: string, options: ProductRequestOptions = {}): Promise<string> {
  const value = await request(extractionRawUrl(id), {}, options, true);
  if (typeof value !== "string") invalid(); return value;
}

/** Persist request identity before POST so refresh cannot turn an uncertain create into a duplicate. */
export function extractionRequestKey(parseResultId: string, templateVersionId: string, storage: Pick<Storage, "getItem" | "setItem">, retryOf?: string, model?: ExtractionModel): string {
  if (model !== undefined && !isExtractionModel(model)) throw new ProductApiError("invalid_model", "Choose an available extraction model.");
  const key = `taffybop.extraction.request:${idPath(parseResultId)}:${idPath(templateVersionId)}${model ? `:model:${model}` : ""}${retryOf ? `:${idPath(retryOf)}` : ""}`;
  try {
    const saved = storage.getItem(key);
    if (saved && /^[A-Za-z0-9_-]{1,128}$/.test(saved)) return saved;
    const fresh = crypto.randomUUID(); storage.setItem(key, fresh);
    if (storage.getItem(key) !== fresh) throw new Error();
    return fresh;
  } catch { throw new ProductApiError("request_identity_unavailable", "This browser cannot retain the request identifier. Enable session storage before starting an extraction."); }
}

export interface PendingExtractionRequest { model: ExtractionModel | null; idempotencyKey: string }
type RequestStorage = Pick<Storage, "getItem" | "setItem">;
const pendingRequestKey = (parseResultId: string, templateVersionId: string) => `taffybop.extraction.pending:${idPath(parseResultId)}:${idPath(templateVersionId)}`;
const validPendingRequest = (value: unknown): value is PendingExtractionRequest => object(value)
  && Object.keys(value).length === 2 && (value.model === null || isExtractionModel(value.model))
  && typeof value.idempotencyKey === "string" && /^[A-Za-z0-9_-]{1,128}$/.test(value.idempotencyKey);
export function getPendingExtractionRequest(parseResultId: string, templateVersionId: string, storage: RequestStorage): PendingExtractionRequest | null {
  const key = pendingRequestKey(parseResultId, templateVersionId);
  try {
    const raw = storage.getItem(key); if (!raw) return null;
    const value: unknown = JSON.parse(raw); if (!validPendingRequest(value)) throw new Error();
    return value;
  } catch { throw new ProductApiError("request_identity_unavailable", "The pending extraction request cannot be verified. Check saved runs before starting another extraction."); }
}
export function rememberPendingExtractionRequest(parseResultId: string, templateVersionId: string, request: PendingExtractionRequest, storage: RequestStorage): void {
  const key = pendingRequestKey(parseResultId, templateVersionId);
  if (!validPendingRequest(request)) throw new ProductApiError("invalid_request", "The extraction request identity is invalid.");
  const existing = getPendingExtractionRequest(parseResultId, templateVersionId, storage);
  if (existing && (existing.idempotencyKey !== request.idempotencyKey || existing.model !== request.model)) {
    throw new ProductApiError("extraction_pending", "A previous extraction request is unresolved. Check its saved status before changing models.");
  }
  try {
    const value = JSON.stringify(request); storage.setItem(key, value);
    if (storage.getItem(key) !== value) throw new Error();
  } catch { throw new ProductApiError("request_identity_unavailable", "This browser cannot retain the selected model and request identifier. Enable session storage before starting an extraction."); }
}
export function clearPendingExtractionRequest(parseResultId: string, templateVersionId: string, request: PendingExtractionRequest, storage: RequestStorage): void {
  const current = getPendingExtractionRequest(parseResultId, templateVersionId, storage);
  if (current?.idempotencyKey === request.idempotencyKey && current.model === request.model) {
    try { const key = pendingRequestKey(parseResultId, templateVersionId); storage.setItem(key, ""); if (storage.getItem(key)) throw new Error(); }
    catch { throw new ProductApiError("request_identity_unavailable", "The saved request was received, but its browser record could not be cleared. Refresh saved status before another extraction."); }
  }
}
