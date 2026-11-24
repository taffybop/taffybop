import { isProductId, isTerminalProductJob, ProductApiError } from "./product-api.ts";
import type { ProductDocument, ProductJob, ProductMode } from "./product-api.ts";

type SavedSource = Pick<ProductDocument, "id" | "source">;
type RequestStorage = Pick<Storage, "getItem" | "setItem">;
export interface ParseRequestIdentity {
  document_id: string; source_id: string; source_sha256: string;
  mode: ProductMode; key: string; job_id: string | null; retry_of: string | null;
}
const fail = () => new ProductApiError("request_identity_unavailable", "The browser cannot safely retain this parsing request. Restore session storage before submitting.");
function location(document: SavedSource): string {
  if (!isProductId(document.id) || !isProductId(document.source.id) || !/^[a-f0-9]{64}$/.test(document.source.sha256)) throw fail();
  return `taffybop.parse.request:${document.id.toLowerCase()}:${document.source.id.toLowerCase()}:${document.source.sha256}`;
}
export function readParseRequest(document: SavedSource, storage: RequestStorage): ParseRequestIdentity | null {
  try {
    const text = storage.getItem(location(document));
    if (text === null) return null;
    const value = JSON.parse(text) as ParseRequestIdentity;
    if (!value || typeof value !== "object" || Object.keys(value).sort().join() !== "document_id,job_id,key,mode,retry_of,source_id,source_sha256"
      || value.document_id !== document.id.toLowerCase() || value.source_id !== document.source.id.toLowerCase() || value.source_sha256 !== document.source.sha256
      || !["fast", "cost_effective", "agentic"].includes(value.mode) || typeof value.key !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(value.key)
      || !(value.job_id === null || isProductId(value.job_id)) || !(value.retry_of === null || isProductId(value.retry_of))) throw fail();
    return value;
  } catch { throw fail(); }
}
function write(document: SavedSource, value: ParseRequestIdentity, storage: RequestStorage): ParseRequestIdentity {
  try {
    storage.setItem(location(document), JSON.stringify(value));
    const persisted = readParseRequest(document, storage);
    if (!persisted || JSON.stringify(persisted) !== JSON.stringify(value)) throw fail();
    return persisted;
  } catch { throw fail(); }
}
/** A lost response keeps its mode and key, including across reloads. */
export function prepareParseRequest(document: SavedSource, mode: ProductMode, storage: RequestStorage, previous: ProductJob | null): ParseRequestIdentity {
  if (!["fast", "cost_effective", "agentic"].includes(mode)) throw fail();
  const saved = readParseRequest(document, storage);
  if (saved) {
    if (saved.job_id === null) {
      if (saved.mode !== mode) throw new ProductApiError("submission_unresolved", "Check the earlier parsing submission before changing its mode.");
      return saved;
    }
    if (!previous || previous.id !== saved.job_id || previous.document_id !== document.id.toLowerCase() || !isTerminalProductJob(previous)) {
      throw new ProductApiError("submission_unresolved", "Refresh the saved job before starting another parsing request.");
    }
    if (saved.mode === mode && previous.status === "succeeded") return saved;
  }
  return write(document, { document_id: document.id.toLowerCase(), source_id: document.source.id.toLowerCase(), source_sha256: document.source.sha256,
    mode, key: crypto.randomUUID(), job_id: null, retry_of: saved?.job_id ?? null }, storage);
}
export function recordParseAcceptance(document: SavedSource, request: ParseRequestIdentity, job: ProductJob, storage: RequestStorage): ParseRequestIdentity {
  const saved = readParseRequest(document, storage);
  if (!saved || saved.key !== request.key || job.document_id !== saved.document_id || job.settings.mode !== saved.mode || !isProductId(job.id)) throw fail();
  return write(document, { ...saved, job_id: job.id }, storage);
}
