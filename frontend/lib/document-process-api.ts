/** One durable user request for parsing, schema discovery and extraction. */
import { isProductId, ProductApiError } from "./product-api.ts";
import type { ProductRequestOptions } from "./product-api.ts";
import { isExtractionModel } from "./extraction-api.ts";
import type { ExtractionModel } from "./extraction-api.ts";
import { extractionSelectionQuery } from "./extraction-selection.ts";

export interface DocumentProcess {
  schema_version: "2.0"; id: string; document_id: string; model: ExtractionModel;
  status: "queued" | "parsing" | "extracting" | "submission_unknown" | "succeeded" | "needs_review" | "failed";
  stage: "parse" | "extract" | "complete"; created_at: string; updated_at: string;
  parse_job_id: string | null; parse_result_id: string | null; template_id: string | null;
  template_version: number | null; extraction_id: string | null; issues: string[]; notes: string[]; raw_available: boolean;
}
export interface DocumentProcessConfig {
  schema_version: "2.0"; enabled: boolean; disabled_reason: string | null; available_models: ExtractionModel[];
}
export interface ProcessRequest { key: string; model: ExtractionModel; parseResultId: string | null; processId: string | null }
type StorageAccess = Pick<Storage, "getItem" | "setItem">;
const object = (v: unknown): v is Record<string, unknown> => v !== null && typeof v === "object" && !Array.isArray(v);
const optionalId = (v: unknown) => v === null || isProductId(v);
const date = (v: unknown) => typeof v === "string" && Number.isFinite(Date.parse(v));
const statuses = new Set(["queued", "parsing", "extracting", "submission_unknown", "succeeded", "needs_review", "failed"]);
const keyValid = (v: unknown): v is string => typeof v === "string" && /^[A-Za-z0-9_-]{1,128}$/.test(v);
const id = (v: string) => { if (!isProductId(v)) throw new ProductApiError("invalid_id", "Choose a valid saved document or process."); return v.toLowerCase(); };
function invalid(): never { throw new ProductApiError("invalid_response", "The processing response could not be verified. Check saved progress before starting again."); }
export const isTerminalDocumentProcess = (value: DocumentProcess) => ["succeeded", "needs_review", "failed"].includes(value.status);
export function isDocumentProcess(value: unknown): value is DocumentProcess {
  if (!object(value) || value.schema_version !== "2.0" || !isProductId(value.id) || !isProductId(value.document_id)
      || !isExtractionModel(value.model) || !statuses.has(value.status as string) || !["parse", "extract", "complete"].includes(value.stage as string)
      || !date(value.created_at) || !date(value.updated_at) || ![value.parse_job_id, value.parse_result_id, value.template_id, value.extraction_id].every(optionalId)
      || !(value.template_version === null || Number.isSafeInteger(value.template_version) && Number(value.template_version) > 0)
      || ![value.issues, value.notes].every((items) => Array.isArray(items) && items.every((item) => typeof item === "string" && item.length <= 2000))
      || typeof value.raw_available !== "boolean" || value.raw_available && !isProductId(value.extraction_id)) return false;
  return !["succeeded", "needs_review"].includes(value.status as string)
    || value.stage === "complete" && [value.parse_result_id, value.template_id, value.extraction_id].every(isProductId) && value.template_version !== null;
}

async function request(path: string, init: RequestInit, options: ProductRequestOptions): Promise<unknown> {
  if (options.signal?.aborted) throw new DOMException("Request stopped.", "AbortError");
  const controller = new AbortController(), abort = () => controller.abort();
  options.signal?.addEventListener("abort", abort, { once: true });
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; controller.abort(); }, options.timeoutMs ?? 30_000);
  try {
    const response = await fetch(path, { ...init, cache: "no-store", credentials: "same-origin", redirect: "error", signal: controller.signal });
    const maximum = 1024 * 1024;
    if (Number(response.headers.get("content-length")) > maximum) { await response.body?.cancel(); invalid(); }
    const reader = response.body?.getReader(), chunks: Uint8Array[] = []; let size = 0;
    try {
      if (reader) while (true) { const part = await reader.read(); if (part.done) break; size += part.value.length; if (size > maximum) { await reader.cancel(); invalid(); } chunks.push(part.value); }
    } finally { reader?.releaseLock(); }
    const bytes = new Uint8Array(size); let offset = 0;
    for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.length; }
    let value: unknown;
    try { value = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)); } catch { invalid(); }
    if (!response.ok) {
      const error = object(value) && object(value.error) ? value.error : null;
      throw new ProductApiError(typeof error?.code === "string" ? error.code : "request_failed",
        typeof error?.message === "string" && error.message.length <= 2000 ? error.message : "Processing could not be started. Check saved progress.", response.status);
    }
    return value;
  } catch (error) {
    if (options.signal?.aborted) throw new DOMException("Request stopped.", "AbortError");
    if (timedOut) throw new ProductApiError("request_timeout", "The server took too long to respond. Check this same request before starting another.");
    if (error instanceof ProductApiError) throw error;
    throw new ProductApiError("network_error", "Could not reach the server. Your saved request identifier will be reused.");
  } finally { clearTimeout(timer); options.signal?.removeEventListener("abort", abort); }
}
export async function getDocumentProcessConfig(options: ProductRequestOptions = {}): Promise<DocumentProcessConfig> {
  const value = await request("/v2/document-processes/config", {}, options);
  if (!object(value) || value.schema_version !== "2.0" || typeof value.enabled !== "boolean"
      || !(value.disabled_reason === null || typeof value.disabled_reason === "string")
      || !value.enabled && !value.disabled_reason
      || !Array.isArray(value.available_models) || !value.available_models.every(isExtractionModel)
      || new Set(value.available_models).size !== value.available_models.length || value.available_models.length > 2
      || value.enabled && !value.available_models.length) invalid();
  return value as unknown as DocumentProcessConfig;
}
export async function listDocumentProcesses(documentId: string, options: ProductRequestOptions = {}): Promise<DocumentProcess[]> {
  const expected = id(documentId), value = await request(`/v2/document-processes?${new URLSearchParams({ document_id: expected })}`, {}, options);
  if (!object(value) || value.schema_version !== "2.0" || value.next_cursor !== null || !Array.isArray(value.processes)
      || !value.processes.every((item) => isDocumentProcess(item) && item.document_id === expected)) invalid();
  return value.processes as DocumentProcess[];
}
export async function getDocumentProcess(processId: string, documentId: string, options: ProductRequestOptions = {}): Promise<DocumentProcess> {
  const expected = id(processId), ownerDocument = id(documentId), value = await request(`/v2/document-processes/${expected}`, {}, options);
  if (!isDocumentProcess(value) || value.id !== expected || value.document_id !== ownerDocument) invalid(); return value;
}
export async function createDocumentProcess(documentId: string, identity: ProcessRequest, options: ProductRequestOptions = {}): Promise<DocumentProcess> {
  const expected = id(documentId);
  if (!isProcessRequest(identity)) throw new ProductApiError("invalid_request", "The saved processing request is invalid.");
  const value = await request(`/v2/documents/${expected}/process`, { method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": identity.key },
    body: JSON.stringify({ model: identity.model, ...(identity.parseResultId ? { parse_result_id: identity.parseResultId } : {}) }) }, options);
  if (!isDocumentProcess(value) || value.document_id !== expected || value.model !== identity.model
      || identity.parseResultId !== null && value.parse_result_id !== identity.parseResultId
      || identity.processId !== null && value.id !== identity.processId) invalid(); return value;
}
const storageKey = (documentId: string, sourceId: string) => `taffybop.process.request:${id(documentId)}:${id(sourceId)}`;
function isProcessRequest(value: unknown): value is ProcessRequest {
  return object(value) && Object.keys(value).length === 4 && keyValid(value.key) && isExtractionModel(value.model)
    && optionalId(value.parseResultId) && optionalId(value.processId);
}
export function readProcessRequest(documentId: string, sourceId: string, storage: StorageAccess): ProcessRequest | null {
  const key = storageKey(documentId, sourceId);
  try { const raw = storage.getItem(key); if (!raw) return null; const value: unknown = JSON.parse(raw); if (!isProcessRequest(value)) throw new Error(); return value; }
  catch { throw new ProductApiError("request_identity_unavailable", "This browser cannot verify the earlier processing request. Check saved progress before starting again."); }
}
export function saveProcessRequest(documentId: string, sourceId: string, value: ProcessRequest, storage: StorageAccess): void {
  const key = storageKey(documentId, sourceId);
  if (!isProcessRequest(value)) throw new ProductApiError("invalid_request", "The processing request is invalid.");
  try { const text = JSON.stringify(value); storage.setItem(key, text); if (storage.getItem(key) !== text) throw new Error(); }
  catch { throw new ProductApiError("request_identity_unavailable", "This browser cannot retain the request identifier. Enable session storage before processing."); }
}
export function clearRejectedProcessRequest(documentId: string, sourceId: string, value: ProcessRequest, storage: StorageAccess): void {
  const current = readProcessRequest(documentId, sourceId, storage);
  if (JSON.stringify(current) !== JSON.stringify(value)) return;
  try { const key = storageKey(documentId, sourceId); storage.setItem(key, ""); if (storage.getItem(key)) throw new Error(); }
  catch { throw new ProductApiError("request_identity_unavailable", "The declined request could not be cleared. Check saved progress before another request."); }
}
/** A later denial cannot resolve whether an earlier uncertain POST was accepted. */
export function processRejectionIsDefinite(error: unknown, recovering: boolean): boolean {
  return !recovering && error instanceof ProductApiError && error.status !== null
    && error.status >= 400 && error.status < 500 && ![408, 409].includes(error.status);
}
export function documentProcessResultUrl(value: DocumentProcess): string | null {
  if (!["succeeded", "needs_review"].includes(value.status) || !value.template_id || !value.template_version || !value.parse_result_id || !value.extraction_id) return null;
  return `/extract${extractionSelectionQuery({ documentId: value.document_id, templateId: value.template_id, version: value.template_version,
    parseResultId: value.parse_result_id, extractionId: value.extraction_id, processId: value.id, tab: "results" })}`;
}
export function completedDocumentProcess(processes: DocumentProcess[], model: ExtractionModel | null, parseResultId: string | null): DocumentProcess | undefined {
  return processes.find((item) => item.model === model && (!parseResultId || item.parse_result_id === parseResultId) && documentProcessResultUrl(item));
}
/** Opening saved data does not require permission to dispatch another extraction. */
export function documentProcessPrimaryAction(state: {
  ready: boolean; busy: boolean; config: DocumentProcessConfig | null; model: ExtractionModel | null;
  completedProcess: DocumentProcess | undefined; unresolvedIdentity: boolean; hasPendingProcess: boolean; hasPendingParse: boolean;
}): { kind: "open"; url: string } | { kind: "submit" } | { kind: "disabled" } {
  if (!state.ready || state.busy) return { kind: "disabled" };
  const url = state.completedProcess && !state.unresolvedIdentity ? documentProcessResultUrl(state.completedProcess) : null;
  if (url) return { kind: "open", url };
  if (state.config?.enabled && state.model && state.config.available_models.includes(state.model)
      && !state.hasPendingProcess && !state.hasPendingParse) return { kind: "submit" };
  return { kind: "disabled" };
}
export function processIssueMessage(code: string, context: "result" | "failed" = "result"): string {
  const messages: Record<string, string> = {
    discovered_schema_review_required: "Review the automatically discovered fields and repeating sections against your document.",
    discovery_descriptions_incomplete: "Some generated fields or sections need clearer instructions. Add descriptions before re-extracting.",
    discovery_incomplete: "Some document content could not be fully structured. Review the notes and add any missing fields before re-extracting.",
    extraction_input_limit: "This document exceeds the model’s supported input size. Split it into smaller documents to extract all content.",
    discovery_input_limit: "This document is too large for automatic field discovery in one pass. Split it into smaller documents.",
    parsed_text_unavailable: "The saved parse has no usable text for extraction.",
    parse_failed: "Parsing did not complete. Open the saved parsing run for details.",
    process_parse_failed: "Parsing did not complete. Open the saved parsing run for details.",
    source_unavailable: "The source document is no longer available for processing.",
    extraction_failed: "Extraction did not complete. The saved parse is still available.",
    extraction_incomplete_response: "The model stopped before completing its response. No usable result was saved.",
    provider_disconnect_confirmed: "The provider reports that this attempt ended after the connection closed. No result was saved.",
    extraction_output_limit: "The model reached its response limit before finishing. No usable result was saved.",
    extraction_invalid_response: "The model response could not be read as valid data. No usable result was saved.",
    extraction_invalid_output: "The response did not contain a usable schema and supported values. No usable result was saved.",
    extraction_provider_rejected: "The provider declined this extraction request. No usable result was saved.",
    extraction_rate_limited: "The provider is currently limiting requests. No usable result was saved; check availability before trying again.",
    extraction_quota_exhausted: "The provider’s available credits are exhausted. No usable result was saved.",
    provider_error: "The extraction provider could not complete this request.",
    submission_unknown: "The provider outcome is not yet confirmed. Check saved progress before trying again.",
  };
  return messages[code] ?? (context === "failed" ? "Processing stopped before a usable result could be saved. Your document and any completed parsing are still available."
    : code.includes(" ") ? code : "Review this result against the source document before using it.");
}
