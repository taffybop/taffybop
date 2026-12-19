"use client";

import { AlertCircle, Check, Download, FileText, Loader2, Play, RefreshCw, Rows3 } from "lucide-react";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import {
  createExtraction, extractionExportUrl, extractionRequestKey, getExtraction, getExtractionConfig, isTerminalExtraction,
  isExtractionAvailable, listExtractions, listExtractionReviews, saveExtractionReview, isExtractionModel,
  getPendingExtractionRequest, rememberPendingExtractionRequest, clearPendingExtractionRequest,
} from "../lib/extraction-api";
import type { ExtractionConfig, ExtractionReview, ExtractionRun, ExtractionTemplate, ExtractionValue, PendingExtractionRequest } from "../lib/extraction-api";
import { extractionMatchesModel, extractionModelConfigKey, extractionRejectionIsDefinite, selectedExtractionModel, mergeExtractionRun } from "../lib/extraction-selection";
import type { ExtractionModelChoice } from "../lib/extraction-selection";
import { ProductApiError } from "../lib/product-api";
import type { ProductDocument, ProductHistoryEntry } from "../lib/product-api";
import { JsonDataTree } from "./json-data-tree";
import { ExtractionOriginals } from "./extraction-originals";
import { getDocumentProcess, processIssueMessage } from "../lib/document-process-api";
import type { DocumentProcess } from "../lib/document-process-api";
import "./document-process.css";

const message = (failure: unknown) => failure instanceof Error ? failure.message : "The extraction request could not be completed.";
const labels: Record<ExtractionRun["status"], string> = { queued: "Queued", extracting: "Extracting", submission_unknown: "Submission uncertain", succeeded: "Complete", needs_review: "Needs review", failed: "Failed" };
const outputText = (value: unknown, limit = 200_000) => { const text = JSON.stringify(value, null, 2); return text.length > limit ? `${text.slice(0, limit)}\n… Preview shortened. Download JSON for the complete revision.` : text; };
const valueText = (value: unknown) => value === null ? "No value" : typeof value === "string" ? value : JSON.stringify(value);
const modelName = (model: string) => model === "gemma4" ? "Sarvam Gemma 4 31B" : model === "sarvam-105b" ? "Sarvam 105B" : model;

type ExtractionResultsProps = {
  document: ProductDocument | null; parse: ProductHistoryEntry | undefined; template: ExtractionTemplate | null;
  unsaved: boolean; onEvidence: (page: number) => void; initialExtractionId?: string | null; expectedParseResultId?: string | null; processId?: string | null; onEditSchema?: () => void;
};
export function ExtractionResults(props: ExtractionResultsProps) {
  // A source change aborts old UI work; persisted request identities survive it.
  return <ExtractionResultsWorkspace key={`${props.document?.id ?? "none"}:${props.parse?.job.result_id ?? "none"}`} {...props} />;
}
function ExtractionResultsWorkspace({ document, parse, template, unsaved, onEvidence, initialExtractionId, expectedParseResultId, processId, onEditSchema }: ExtractionResultsProps) {
  const [configState, setConfig] = useState<{ parseResultId: string | null; attempt: number; value: ExtractionConfig } | null>(null);
  const [availabilityTime, setAvailabilityTime] = useState(() => Date.now());
  const [runs, setRuns] = useState<ExtractionRun[]>([]);
  const [historyCursor, setHistoryCursor] = useState<{ documentId: string; cursor: string | null; attempt: number } | null>(null);
  const [selection, setSelection] = useState<{ documentId: string; runId: string } | null>(null);
  const [loaded, setLoaded] = useState<ExtractionRun | null>(null);
  const [reviews, setReviews] = useState<{ runId: string; items: ExtractionReview[] } | null>(null);
  const [revisionChoice, setRevisionChoice] = useState<{ runId: string; revision: "original" | number } | null>(null);
  const [editing, setEditing] = useState<{ runId: string; text: string; approved: boolean } | null>(null);
  const [visibleFields, setVisibleFields] = useState(40);
  const [error, setError] = useState<string | null>(null);
  const [signIn, setSignIn] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState<"run" | "review" | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [loading, setLoading] = useState(false);
  const [modelChoice, setModelChoice] = useState<ExtractionModelChoice | null>(null);
  const [pendingState, setPendingState] = useState<{ templateVersionId: string; value: PendingExtractionRequest | null } | null>(null);
  const [discoveryState, setDiscoveryState] = useState<DocumentProcess | null>(null);
  const modelSelectId = useId();
  const action = useRef<AbortController | null>(null);
  const historyAction = useRef<AbortController | null>(null);
  const documentId = document?.id;
  const parseResultId = parse?.job.result_id ?? null;
  const config = configState?.parseResultId === parseResultId && configState?.attempt === attempt ? configState.value : null;
  const available = isExtractionAvailable(config, availabilityTime);
  const availableModels = config?.available_models ?? [];
  const pendingChecked = Boolean(template && pendingState?.templateVersionId === template.version_id);
  const pendingRequest = pendingChecked ? pendingState?.value ?? null : null;
  const chosenModel = selectedExtractionModel(parseResultId, config, modelChoice, pendingRequest);
  const modelConfigKey = extractionModelConfigKey(parseResultId, config);
  const relevant = useMemo(() => runs.filter((run) => run.document_id === documentId)
    .map((run) => loaded?.id === run.id && loaded.document_id === documentId ? loaded : run), [runs, documentId, loaded]);
  const requestedId = selection && selection.documentId === documentId ? selection.runId : initialExtractionId ?? relevant[0]?.id;
  const selectedRun = loaded && loaded.id === requestedId && loaded.document_id === documentId ? loaded : relevant.find((run) => run.id === requestedId) ?? null;
  const boundParseResultId = expectedParseResultId ?? parseResultId;
  const current = selectedRun && (selectedRun.id !== initialExtractionId || (boundParseResultId === null || selectedRun.parse_result_id === boundParseResultId)
    && (template === null || selectedRun.template_version_id === template.version_id)) ? selectedRun : null;
  const currentReviews = reviews && current && reviews.runId === current.id ? reviews.items : [];
  const revision = revisionChoice && current && revisionChoice.runId === current.id ? revisionChoice.revision : "original";
  const review = currentReviews.find((item) => item.revision === revision);
  const edit = editing && current && editing.runId === current.id ? editing : null;
  const existingRequest = relevant.find((run) => extractionMatchesModel(run, parseResultId, template?.version_id, chosenModel) && run.status !== "failed");
  const unresolvedRun = relevant.find((run) => run.parse_result_id === parseResultId && run.template_version_id === template?.version_id && ["queued", "extracting", "submission_unknown"].includes(run.status));
  const historyReady = historyCursor?.documentId === documentId && historyCursor?.attempt === attempt;
  const canRun = Boolean(available && historyReady && document && parseResultId && template && (!availableModels.length || chosenModel)
    && pendingChecked && !pendingRequest && !unsaved && !busy && !existingRequest && !unresolvedRun);

  function fail(failure: unknown) { setError(message(failure)); if (failure instanceof ProductApiError && failure.status === 401) setSignIn(true); }
  useEffect(() => {
    if (!processId || !documentId) return;
    const controller = new AbortController();
    void getDocumentProcess(processId, documentId, { signal: controller.signal }).then((value) => { if (!controller.signal.aborted) setDiscoveryState(value); })
      .catch((failure) => { if (!controller.signal.aborted) fail(failure); });
    return () => controller.abort();
  }, [processId, documentId]);
  useEffect(() => {
    const controller = new AbortController();
    void getExtractionConfig({ signal: controller.signal }, parseResultId).then((value) => { if (!controller.signal.aborted) { setConfig({ parseResultId, attempt, value }); setAvailabilityTime(Date.now()); } }).catch((failure) => { if (!controller.signal.aborted) fail(failure); });
    return () => controller.abort();
  }, [attempt, parseResultId]);
  useEffect(() => {
    let stopped = false;
    if (!parseResultId || !template?.version_id) return;
    const templateVersionId = template.version_id;
    void Promise.resolve().then(() => {
      if (stopped) return;
      try { setPendingState({ templateVersionId, value: getPendingExtractionRequest(parseResultId, templateVersionId, window.sessionStorage) }); }
      catch (failure) { fail(failure); }
    });
    return () => { stopped = true; };
  }, [parseResultId, template?.version_id, attempt]);
  useEffect(() => {
    if (!pendingRequest || !parseResultId || !template?.version_id) return;
    const resolved = relevant.find((run) => extractionMatchesModel(run, parseResultId, template.version_id, pendingRequest.model) && run.status !== "failed");
    if (!resolved) return;
    let stopped = false;
    const templateVersionId = template.version_id;
    void Promise.resolve().then(() => {
      if (stopped) return;
      try {
        clearPendingExtractionRequest(parseResultId, templateVersionId, pendingRequest, window.sessionStorage);
        setPendingState({ templateVersionId, value: null });
      } catch (failure) { fail(failure); }
    });
    return () => { stopped = true; };
  }, [pendingRequest, parseResultId, template?.version_id, relevant]);
  useEffect(() => {
    if (!config?.enabled || !config.expires_at) return;
    if (Date.parse(config.expires_at) <= availabilityTime) return;
    const remaining = Date.parse(config.expires_at) - Date.now();
    const timer = setTimeout(() => setAvailabilityTime(Date.now()), Math.max(0, Math.min(remaining, 2_147_483_647)));
    return () => clearTimeout(timer);
  }, [config, availabilityTime]);
  useEffect(() => {
    const controller = new AbortController();
    if (documentId) void listExtractions(documentId, { signal: controller.signal }).then((listing) => { if (!controller.signal.aborted) { setRuns(listing.extractions); setHistoryCursor({ documentId, cursor: listing.next_cursor, attempt }); setLoading(false); } }).catch((failure) => { if (!controller.signal.aborted) { fail(failure); setLoading(false); } });
    return () => controller.abort();
  }, [documentId, attempt]);
  useEffect(() => {
    const controller = new AbortController(); let timer: ReturnType<typeof setTimeout> | undefined;
    if (!requestedId || !documentId) return () => controller.abort();
    async function poll() {
      try {
        const run = await getExtraction(requestedId!, { signal: controller.signal });
        if (run.document_id !== documentId || run.id === initialExtractionId && (boundParseResultId !== null && run.parse_result_id !== boundParseResultId || template !== null && run.template_version_id !== template.version_id)) throw new Error("The extraction does not match the selected document, parse and schema version.");
        if (controller.signal.aborted) return;
        setLoaded(run);
        setRuns((items) => mergeExtractionRun(items, run));
        if (run.values !== null && isTerminalExtraction(run)) {
          const history = await listExtractionReviews(run.id, { signal: controller.signal });
          if (!controller.signal.aborted) setReviews({ runId: run.id, items: history });
        }
        if (!controller.signal.aborted && ["queued", "extracting"].includes(run.status)) timer = setTimeout(() => void poll(), 2_000);
      } catch (failure) { if (!controller.signal.aborted) fail(failure); }
    }
    void poll();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [documentId, requestedId, attempt, initialExtractionId, boundParseResultId, template]);
  useEffect(() => () => { action.current?.abort(); historyAction.current?.abort(); }, []);
  useEffect(() => {
    if (!editing) return;
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [editing]);

  async function run() {
    if (!canRun || action.current || !isExtractionAvailable(config) || !template || !parse?.job.result_id || !document) return;
    const sourceId = parse.job.result_id, templateId = template.id, templateVersion = template.version;
    const templateVersionId = template.version_id, sourceDocumentId = document.id, model = chosenModel;
    const controller = new AbortController(); action.current = controller; setBusy("run"); setError(null); setNotice(null);
    let pending: PendingExtractionRequest | null = null, submissionStarted = false;
    try {
      const fresh = await getExtractionConfig({ signal: controller.signal }, sourceId);
      if (controller.signal.aborted) return;
      setConfig({ parseResultId: sourceId, attempt, value: fresh });
      if (!isExtractionAvailable(fresh) || model !== null && !fresh.available_models?.includes(model)
          || model === null && Boolean(fresh.available_models?.length)) {
        throw new ProductApiError("extraction_unavailable", fresh.disabled_reason ?? "Extraction availability changed. Review the available models before running.");
      }
      const failed = relevant.find((item) => extractionMatchesModel(item, sourceId, templateVersionId, model) && item.status === "failed");
      const key = extractionRequestKey(sourceId, templateVersionId, window.sessionStorage, failed?.id, model ?? undefined);
      pending = { model, idempotencyKey: key };
      rememberPendingExtractionRequest(sourceId, templateVersionId, pending, window.sessionStorage);
      setPendingState({ templateVersionId, value: pending });
      submissionStarted = true;
      const accepted = await createExtraction(sourceId, templateId, templateVersion, key, { signal: controller.signal }, model ?? undefined);
      clearPendingExtractionRequest(sourceId, templateVersionId, pending, window.sessionStorage);
      if (!controller.signal.aborted) { setPendingState({ templateVersionId, value: null }); setRuns((items) => mergeExtractionRun(items, accepted)); setLoaded(accepted); setSelection({ documentId: sourceDocumentId, runId: accepted.id }); setNotice("Extraction saved. You can leave this page and reopen its progress."); }
    } catch (failure) {
      if (pending && (!submissionStarted || extractionRejectionIsDefinite(failure))) {
        try { clearPendingExtractionRequest(sourceId, templateVersionId, pending, window.sessionStorage); if (!controller.signal.aborted) setPendingState({ templateVersionId, value: getPendingExtractionRequest(sourceId, templateVersionId, window.sessionStorage) }); }
        catch (storageFailure) { if (!controller.signal.aborted) fail(storageFailure); }
      }
      if (!controller.signal.aborted) fail(failure);
    }
    finally { if (action.current === controller) action.current = null; if (!controller.signal.aborted) setBusy(null); }
  }
  async function moreRuns() {
    if (!documentId || historyCursor?.documentId !== documentId || !historyCursor.cursor || loading) return;
    const controller = new AbortController(); historyAction.current = controller; setLoading(true);
    try { const listing = await listExtractions(documentId, { signal: controller.signal }, historyCursor.cursor); if (!controller.signal.aborted) { setRuns((items) => [...items, ...listing.extractions.filter((item) => !items.some((previous) => previous.id === item.id))]); setHistoryCursor({ documentId, cursor: listing.next_cursor, attempt }); } }
    catch (failure) { if (!controller.signal.aborted) fail(failure); }
    finally { if (!controller.signal.aborted) setLoading(false); }
  }
  async function saveReview() {
    if (!current || !edit || busy) return;
    let values: Record<string, ExtractionValue>;
    try {
      const decoded: unknown = JSON.parse(edit.text);
      if (!decoded || typeof decoded !== "object" || Array.isArray(decoded)) throw new Error();
      values = decoded as Record<string, ExtractionValue>;
    } catch { setError("Review values must be a valid JSON object. The original output has not changed."); return; }
    const controller = new AbortController(); action.current = controller; setBusy("review"); setError(null); setNotice(null);
    try {
      const saved = await saveExtractionReview(current.id, current.review_revision, values, edit.approved, { signal: controller.signal });
      if (!controller.signal.aborted) {
        setReviews({ runId: current.id, items: [saved, ...currentReviews] }); setLoaded({ ...current, review_revision: saved.revision });
        setRevisionChoice({ runId: current.id, revision: saved.revision }); setEditing(null); setNotice(`Review ${saved.revision} saved separately. Original output is unchanged.`);
      }
    } catch (failure) { if (!controller.signal.aborted) fail(failure); }
    finally { if (action.current === controller) action.current = null; if (!controller.signal.aborted) setBusy(null); }
  }
  const runDisabledReason = !config ? "Checking extraction availability…" : !config.enabled ? config.disabled_reason : !available ? "Extraction is currently unavailable. Refresh to check again." : !document ? "Choose a document to extract from." : !parseResultId ? "Choose a document with a successful saved parse." : !template ? "Save a template before running extraction." : !historyReady ? "Checking saved extraction history…" : !pendingChecked ? "Checking previous extraction requests…" : pendingRequest ? "A previous request may have been accepted. Check saved status before changing models or starting another run." : unresolvedRun ? "An extraction is still pending for this parse and template. Check its saved status before starting another run." : unsaved ? "Save template changes before running extraction." : existingRequest ? "This parse, template version and model already have a saved run. Select it below." : "Uses the saved parse. No new parse is requested.";

  return <div className="ex-results">
    <div className="ex-model-choice">
      <label htmlFor={modelSelectId}>Extraction model</label>
      <select id={modelSelectId} value={chosenModel ?? ""} aria-describedby={`${modelSelectId}-help`} disabled={!availableModels.length || busy !== null || Boolean(template && !pendingChecked) || Boolean(pendingRequest || unresolvedRun)}
        onChange={(event) => { if (modelConfigKey && isExtractionModel(event.target.value) && availableModels.includes(event.target.value)) setModelChoice({ configKey: modelConfigKey, model: event.target.value }); }}>
        {!chosenModel && <option value="" disabled>{config ? "No model selected" : "Checking available models…"}</option>}
        {chosenModel && !availableModels.includes(chosenModel) && <option value={chosenModel} disabled>{modelName(chosenModel)} · pending request</option>}
        {availableModels.map((model) => <option key={model} value={model}>{modelName(model)}{config?.recommended_model === model ? " · recommended" : ""}</option>)}
      </select>
      <div id={`${modelSelectId}-help`} className="ex-model-guidance">
        {config?.recommended_model && <p><strong>Recommended: {modelName(config.recommended_model)}.</strong>{!availableModels.includes(config.recommended_model) && " This model is currently unavailable."}</p>}
        <p>Gemma: complex text. 105B: regular fields and line items. Both use saved parse text; direct image extraction is unavailable.</p>
      </div>
    </div>
    <div className="ex-results-run"><div><strong>{template ? `Template version ${template.version}` : "Save a template to begin"}</strong><p>{runDisabledReason}</p></div><button className="ex-primary" disabled={!canRun} onClick={() => void run()}>{busy === "run" ? <Loader2 size={13} className="ex-spin" /> : <Play size={12} />}{current?.values ? "Re-extract" : "Run extraction"}</button></div>
    {config?.modality && <details className="ex-output-details"><summary>Input details</summary><p>Source: {config.modality === "images" ? "Page images · extraction unavailable" : "Saved parse text"}</p>{template && <p>Template version: {template.version}</p>}</details>}
    {pendingRequest && <div className="ex-error" role="status"><span>Checking whether extraction with {pendingRequest.model ? modelName(pendingRequest.model) : "the selected model"} started. This request will not be submitted again automatically.</span><button className="ex-text" onClick={() => setAttempt((value) => value + 1)}>Check saved status</button></div>}
    {error && <div className="ex-error" role="alert"><AlertCircle size={15} /><span>{error}{signIn && <a className="ex-text" href="/auth/login">Sign in to your workspace</a>}</span><button className="ex-icon" aria-label="Refresh extraction state" onClick={() => { setError(null); setAttempt((value) => value + 1); }}><RefreshCw size={14} /></button></div>}
    {notice && <div className="ex-success" role="status"><Check size={14} />{notice}</div>}
    {document && <label className="ex-run-select">Saved extraction<select value={requestedId ?? ""} disabled={busy !== null} onChange={(event) => { setSelection({ documentId: document.id, runId: event.target.value }); setEditing(null); setVisibleFields(40); setError(null); }}><option value="" disabled>{loading ? "Loading runs…" : "No saved runs"}</option>{relevant.map((item) => <option key={item.id} value={item.id}>{new Date(item.created_at).toLocaleString()} · {labels[item.status]} · template v{item.template_version}</option>)}</select></label>}
    {historyCursor?.documentId === documentId && historyCursor?.cursor && <button className="ex-text" disabled={loading} onClick={() => void moreRuns()}>{loading ? "Loading…" : "Load older runs"}</button>}
    {!current ? <div className="ex-results-empty"><div className="ex-results-icon"><Rows3 size={29} strokeWidth={1.25} /></div><h3>No extraction results yet</h3><p>Saved results will show values, source evidence and review states here.</p><div className="ex-run-checklist"><span><span className={template ? "ex-check-ready" : ""}>{template ? <Check size={13} /> : "1"}</span>{template ? `Template version ${template.version} saved` : "Save your template"}</span><span><span className={parseResultId ? "ex-check-ready" : ""}>{parseResultId ? <Check size={13} /> : "2"}</span>{parseResultId ? "Saved parse selected" : "Choose a document with a saved parse"}</span><span><span className={available ? "ex-check-ready" : ""}>{available ? <Check size={13} /> : "3"}</span>{available ? "Extraction available" : "Extraction is unavailable"}</span></div></div> : <>
      <div className="ex-result-summary"><div><span className={`ex-result-status ex-result-status-${current.status}`}>{labels[current.status]}</span>{current.evidence_kind === "simulation" && <span className="ex-result-provenance">Simulation — not a live extraction</span>}</div><p className="ex-result-model">Model used: <strong>{current.model ? modelName(current.model) : "Not recorded"}</strong></p><p>Run used template version {current.template_version}. {template && template.version_id !== current.template_version_id ? "The editor currently shows a different version." : ""}</p></div>
      {current.status === "submission_unknown" && <div className="ex-error"><span>We’re checking whether extraction started. Check its saved status before trying again.</span><button className="ex-text" onClick={() => setAttempt((value) => value + 1)}>Check saved status</button></div>}
      {current.issues.length > 0 && <ul className="ex-validation">{current.issues.map((issue, index) => <li key={index}>{processIssueMessage(issue, current.status === "failed" ? "failed" : "result")}</li>)}</ul>}
      {discoveryState && discoveryState.id === processId && discoveryState.extraction_id === current.id && discoveryState.parse_result_id === current.parse_result_id && discoveryState.template_id === current.template_id && discoveryState.template_version === current.template_version && discoveryState.notes.length > 0 && <div className="ex-output-details"><strong>Discovery notes</strong><ul>{discoveryState.notes.map((note, index) => <li key={index}>{note}</li>)}</ul></div>}
      {current.values !== null && <><div className="ex-revision-toolbar"><label>Output revision<select value={revision} disabled={busy !== null || !!edit} onChange={(event) => setRevisionChoice({ runId: current.id, revision: event.target.value === "original" ? "original" : Number(event.target.value) })}><option value="original">Original output</option>{currentReviews.map((item) => <option key={item.id} value={item.revision}>Review {item.revision}{item.approved ? " · approved" : ""}</option>)}</select></label><div className="ex-export-links"><a href={extractionExportUrl(current.id, "json", revision)} download><Download size={12} />JSON</a><a href={extractionExportUrl(current.id, "csv", revision)} download>CSV</a></div></div>
      {revision === "original" ? <><div className="ex-result-data-heading"><h3>Document data</h3>{onEditSchema && <button className="ex-text" onClick={onEditSchema}>Edit fields and instructions</button>}</div><JsonDataTree key={`${current.id}:original`} value={current.values} /><details className="ex-output-details"><summary>Source evidence and field checks</summary><div className="ex-result-fields">{current.fields.slice(0, visibleFields).map((field) => <article className="ex-result-field" key={field.path}><div><code>{field.path}</code><span className={`ex-value-status ex-value-${field.status}`}>{field.status}</span></div><p className={field.value === null ? "ex-null-value" : ""}>{valueText(field.value).slice(0, 2000)}{valueText(field.value).length > 2000 ? "…" : ""}</p>{field.evidence.map((evidence, index) => <button key={index} className="ex-evidence" disabled={!document || evidence.page_number > document.page_count} onClick={() => onEvidence(evidence.page_number)}><FileText size={12} /><span><strong>Page {evidence.page_number}</strong> “{evidence.quote}”</span></button>)}{field.issues.length > 0 && <ul>{field.issues.map((issue, index) => <li key={index}>{issue}</li>)}</ul>}</article>)}</div>{visibleFields < current.fields.length && <button className="ex-text" onClick={() => setVisibleFields((value) => value + 40)}>Show more fields ({current.fields.length - visibleFields} remaining)</button>}</details><details className="ex-output-details"><summary>JSON source</summary><pre>{outputText(current.values)}</pre></details></> : review ? <div className="ex-reviewed-values"><p>Review {review.revision} · {review.approved ? "Approved by reviewer" : "Not approved"} · {new Date(review.created_at).toLocaleString()}</p><JsonDataTree key={`${current.id}:${review.revision}`} value={review.values} /><details className="ex-output-details"><summary>JSON source</summary><pre>{outputText(review.values)}</pre></details><span>Human corrections are separate from the original field checks and source evidence.</span></div> : <div className="ex-error">This review revision is not available. Select the original output or refresh.</div>}
      {edit ? <div className="ex-review-editor"><label>Review values<textarea className="ex-code" spellCheck={false} value={edit.text} onChange={(event) => setEditing({ ...edit, text: event.target.value })} disabled={busy !== null} maxLength={1_000_000} /></label><label className="ex-checkbox"><input type="checkbox" checked={edit.approved} disabled={busy !== null} onChange={(event) => setEditing({ ...edit, approved: event.target.checked })} />I reviewed these values against the source</label><div><button className="ex-secondary" disabled={busy !== null} onClick={() => setEditing(null)}>Discard review draft</button><button className="ex-primary" disabled={busy !== null} onClick={() => void saveReview()}>{busy === "review" ? "Saving…" : "Save review revision"}</button></div></div> : <button className="ex-secondary ex-review-button" onClick={() => setEditing({ runId: current.id, text: JSON.stringify(review?.values ?? current.values, null, 2), approved: false })}>Review and correct values</button>}
      </>}
      <ExtractionOriginals run={current} />
      <details className="ex-output-details"><summary>Saved run details</summary>
        <p>Selected model: {current.model ? modelName(current.model) : "unknown"}</p>
        {current.provider_model && <p>Reported model: {modelName(current.provider_model)}</p>}
        <div className="ex-extraction-usage"><span>Input tokens: {current.usage.input_tokens ?? "unknown"}</span><span>Output tokens: {current.usage.output_tokens ?? "unknown"}</span><span>{current.usage.billed_cost_inr === null ? "Billed provider cost (INR): unknown" : `Observed cost: ${current.usage.cost_usd === null ? "unknown" : `$${current.usage.cost_usd}`}`}</span>
          {current.usage.estimated_cost_inr !== undefined && <span>Estimated provider cost (INR): {current.usage.estimated_cost_inr === null ? "unknown" : `₹${current.usage.estimated_cost_inr}`}</span>}
        </div>
        {current.usage.estimate_price_version && <p>Estimate rate version: {current.usage.estimate_price_version}. This estimate is not a bill.</p>}
      </details>
    </>}
  </div>;
}
