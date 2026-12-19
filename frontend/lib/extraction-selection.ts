import { isProductId } from "./product-api.ts";
import { ProductApiError } from "./product-api.ts";
import type { ExtractionConfig, ExtractionModel, ExtractionRun } from "./extraction-api.ts";

export interface ExtractionModelChoice { configKey: string; model: ExtractionModel }
/** A choice cannot migrate to another parse or a changed server model scope. */
export function extractionModelConfigKey(parseResultId: string | null, config: ExtractionConfig | null): string | null {
  return parseResultId && config ? JSON.stringify([parseResultId, config.available_models ?? [], config.selected_model ?? null,
    config.recommended_model ?? null, config.modality ?? null, config.expires_at ?? null]) : null;
}
export function selectedExtractionModel(parseResultId: string | null, config: ExtractionConfig | null, choice: ExtractionModelChoice | null, pending?: { model: ExtractionModel | null } | null): ExtractionModel | null {
  if (pending) return pending.model;
  const options = config?.available_models ?? [];
  if (choice && choice.configKey === extractionModelConfigKey(parseResultId, config) && options.includes(choice.model)) return choice.model;
  if (config?.selected_model && options.includes(config.selected_model)) return config.selected_model;
  if (config?.recommended_model && options.includes(config.recommended_model)) return config.recommended_model;
  return null;
}
export function extractionMatchesModel(run: ExtractionRun, parseResultId: string | null, templateVersionId: string | undefined, model: ExtractionModel | null): boolean {
  return run.parse_result_id === parseResultId && run.template_version_id === templateVersionId
    && (model === null || run.model === model || run.model === undefined);
}
export function mergeExtractionRun(runs: ExtractionRun[], updated: ExtractionRun): ExtractionRun[] {
  return runs.some((run) => run.id === updated.id) ? runs.map((run) => run.id === updated.id ? updated : run) : [updated, ...runs];
}
export function extractionRejectionIsDefinite(failure: unknown): boolean {
  return failure instanceof ProductApiError && failure.status !== null
    && ((failure.status >= 400 && failure.status < 500 && ![408, 409].includes(failure.status))
      || failure.status === 503 && ["owner_out_of_scope", "admission_expired", "customer_limits_unavailable", "select_parse",
        "source_classification_required", "image_adapter_unavailable", "model_out_of_scope", "parsed_text_unavailable",
        "extraction_input_limit", "extraction_unavailable"].includes(failure.code));
}

export type ExtractionTab = "build" | "json" | "results";
export interface ExtractionSelection { documentId: string | null; templateId: string | null; version: number | null; tab: ExtractionTab; parseResultId?: string | null; extractionId?: string | null; processId?: string | null }
export interface ParsedExtractionSelection { selection: ExtractionSelection; error: string | null }
const keys = ["document", "template", "version", "tab", "parse_result", "extraction", "process"] as const;

/** URL values select saved resources only; draft contents never enter history. */
export function parseExtractionSelection(query: string): ParsedExtractionSelection {
  const params = new URLSearchParams(query);
  const invalid = keys.filter((key) => params.getAll(key).length > 1);
  const identity = (key: "document" | "template" | "parse_result" | "extraction" | "process") => {
    const value = params.get(key);
    if (value === null) return null;
    if (invalid.includes(key) || !isProductId(value)) { invalid.push(key); return null; }
    return value.toLowerCase();
  };
  const documentId = identity("document");
  let templateId = identity("template");
  let version: number | null = null;
  const rawVersion = params.get("version");
  if (rawVersion !== null) {
    if (invalid.includes("version") || !templateId || !/^[1-9]\d{0,9}$/.test(rawVersion) || Number(rawVersion) > 2_147_483_647) {
      invalid.push("version"); templateId = null;
    } else version = Number(rawVersion);
  }
  const rawTab = params.get("tab");
  let tab: ExtractionTab = "build";
  if (rawTab !== null) {
    if (invalid.includes("tab") || !["build", "json", "results"].includes(rawTab)) invalid.push("tab");
    else tab = rawTab as ExtractionTab;
  }
  const parseResultId = params.has("parse_result") ? identity("parse_result") : undefined;
  const extractionId = params.has("extraction") ? identity("extraction") : undefined;
  const processId = params.has("process") ? identity("process") : undefined;
  if ((parseResultId || extractionId || processId) && !documentId) invalid.push("document");
  return { selection: { documentId, templateId, version, tab, ...(parseResultId === undefined ? {} : { parseResultId }), ...(extractionId === undefined ? {} : { extractionId }), ...(processId === undefined ? {} : { processId }) }, error: invalid.length ? "This workspace link has an invalid selection. Choose a saved template or document to continue." : null };
}

export function extractionSelectionQuery(selection: ExtractionSelection): string {
  const params = new URLSearchParams();
  if (selection.documentId) params.set("document", selection.documentId);
  if (selection.templateId) {
    params.set("template", selection.templateId);
    if (selection.version !== null) params.set("version", String(selection.version));
  }
  if (selection.tab !== "build") params.set("tab", selection.tab);
  if (selection.parseResultId) params.set("parse_result", selection.parseResultId);
  if (selection.extractionId) params.set("extraction", selection.extractionId);
  if (selection.processId) params.set("process", selection.processId);
  const query = params.toString();
  if (parseExtractionSelection(query).error) throw new Error("Invalid workspace selection");
  return query ? `?${query}` : "";
}

export function templateSelectionKey(selection: Pick<ExtractionSelection, "templateId" | "version">): string {
  return selection.templateId ? `${selection.templateId}:${selection.version ?? "latest"}` : "new";
}

export function changesTemplateSelection(previous: ExtractionSelection, next: ExtractionSelection): boolean {
  return templateSelectionKey(previous) !== templateSelectionKey(next);
}
