"use client";

import { AlertCircle, ArrowRight, Check, Loader2, RefreshCw, Sparkles } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import {
  clearRejectedProcessRequest, completedDocumentProcess, createDocumentProcess, documentProcessPrimaryAction, documentProcessResultUrl, getDocumentProcess, getDocumentProcessConfig,
  isTerminalDocumentProcess, listDocumentProcesses, processIssueMessage, processRejectionIsDefinite, readProcessRequest, saveProcessRequest,
} from "../lib/document-process-api";
import type { DocumentProcess, DocumentProcessConfig, ProcessRequest } from "../lib/document-process-api";
import { extractionRawUrl, isExtractionModel } from "../lib/extraction-api";
import type { ExtractionModel } from "../lib/extraction-api";
import type { ProductDocument } from "../lib/product-api";
import { extractionSelectionQuery } from "../lib/extraction-selection";
import "./document-process.css";

const modelName = (model: ExtractionModel) => model === "gemma4" ? "Gemma · complex documents" : "105B · regular fields and line items";
const labels: Record<DocumentProcess["status"], string> = { queued: "Queued", parsing: "Reading your document", extracting: "Discovering fields and extracting values", submission_unknown: "Checking processing status", succeeded: "Your document data is ready", needs_review: "Your document data is ready to review", failed: "Processing could not finish" };
const message = (error: unknown) => error instanceof Error ? error.message : "Processing could not be completed.";

export function DocumentProcessAction({ document, parseResultId, hasPendingParse }: { document: ProductDocument; parseResultId: string | null; hasPendingParse: boolean }) {
  return <ProcessAction key={`${document.id}:${document.source.id}`} document={document} parseResultId={parseResultId} hasPendingParse={hasPendingParse} />;
}
function ProcessAction({ document, parseResultId, hasPendingParse }: { document: ProductDocument; parseResultId: string | null; hasPendingParse: boolean }) {
  const [config, setConfig] = useState<DocumentProcessConfig | null>(null);
  const [processes, setProcesses] = useState<DocumentProcess[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [choice, setChoice] = useState<ExtractionModel | null>(null);
  const [identity, setIdentity] = useState<ProcessRequest | null>(null);
  const [ready, setReady] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const action = useRef<AbortController | null>(null);
  const openWhenComplete = useRef(false);
  const current = processes.find((item) => item.id === (selectedId ?? identity?.processId)) ?? processes[0] ?? null;
  const currentId = current?.id, currentStatus = current?.status;
  const pending = processes.find((item) => !isTerminalDocumentProcess(item));
  const unresolvedIdentity = identity !== null && (identity.processId === null || !processes.some((item) => item.id === identity.processId && isTerminalDocumentProcess(item)));
  const model = unresolvedIdentity ? identity.model : choice ?? config?.available_models[0] ?? null;
  const resultUrl = current ? documentProcessResultUrl(current) : null;
  const completedChoice = completedDocumentProcess(processes, model, parseResultId);
  const primaryAction = documentProcessPrimaryAction({ ready, busy, config, model, completedProcess: completedChoice,
    unresolvedIdentity, hasPendingProcess: Boolean(pending), hasPendingParse });

  useEffect(() => {
    const controller = new AbortController();
    void Promise.all([getDocumentProcessConfig({ signal: controller.signal }), listDocumentProcesses(document.id, { signal: controller.signal })]).then(([settings, saved]) => {
      if (controller.signal.aborted) return;
      const retained = readProcessRequest(document.id, document.source.id, window.sessionStorage);
      setConfig(settings); setProcesses(saved); setIdentity(retained); setReady(true); setError(null);
    }).catch((failure) => { if (!controller.signal.aborted) { setError(message(failure)); setReady(false); } });
    return () => controller.abort();
  }, [document.id, document.source.id, attempt]);

  useEffect(() => {
    if (!currentId || !currentStatus || ["succeeded", "needs_review", "failed", "submission_unknown"].includes(currentStatus)) return;
    const controller = new AbortController(); let timer: ReturnType<typeof setTimeout> | undefined;
    const processId = currentId;
    async function poll() {
      try {
        const saved = await getDocumentProcess(processId, document.id, { signal: controller.signal });
        if (controller.signal.aborted) return;
        setProcesses((items) => [saved, ...items.filter((item) => item.id !== saved.id)]);
        const url = documentProcessResultUrl(saved);
        if (url && openWhenComplete.current) { openWhenComplete.current = false; window.location.assign(url); }
        if (!isTerminalDocumentProcess(saved) && saved.status !== "submission_unknown") timer = setTimeout(() => void poll(), 2_000);
      } catch (failure) { if (!controller.signal.aborted) setError(message(failure)); }
    }
    timer = setTimeout(() => void poll(), 1_000);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [currentId, currentStatus, document.id, attempt]);
  useEffect(() => () => action.current?.abort(), []);

  async function process() {
    if (primaryAction.kind === "disabled" || action.current) return;
    if (primaryAction.kind === "open") { window.location.assign(primaryAction.url); return; }
    if (!model) return;
    const controller = new AbortController(); action.current = controller; setBusy(true); setError(null);
    let submitted: ProcessRequest | null = null;
    try {
      const settings = await getDocumentProcessConfig({ signal: controller.signal });
      if (controller.signal.aborted) return;
      setConfig(settings);
      if (!settings.enabled || !settings.available_models.includes(model)) throw new Error(settings.disabled_reason ?? "This model is unavailable. Choose an available model.");
      // Persist the exact input before POST. A lost response only permits recovery
      // with this same identity; it must never create another provider request.
      const request = unresolvedIdentity ? identity : { key: crypto.randomUUID(), model, parseResultId, processId: null };
      saveProcessRequest(document.id, document.source.id, request, window.sessionStorage); setIdentity(request);
      submitted = request;
      const saved = await createDocumentProcess(document.id, request, { signal: controller.signal });
      if (controller.signal.aborted) return;
      setSelectedId(saved.id); setProcesses((items) => [saved, ...items.filter((item) => item.id !== saved.id)]);
      const accepted = { ...request, processId: saved.id };
      saveProcessRequest(document.id, document.source.id, accepted, window.sessionStorage); setIdentity(accepted);
      const url = documentProcessResultUrl(saved);
      if (url) window.location.assign(url); else openWhenComplete.current = true;
    } catch (failure) {
      if (submitted && processRejectionIsDefinite(failure, unresolvedIdentity)) {
        try { clearRejectedProcessRequest(document.id, document.source.id, submitted, window.sessionStorage); if (!controller.signal.aborted) setIdentity(null); }
        catch (storageFailure) { if (!controller.signal.aborted) setError(message(storageFailure)); return; }
      }
      if (!controller.signal.aborted) setError(message(failure));
    }
    finally { if (action.current === controller) action.current = null; if (!controller.signal.aborted) setBusy(false); }
  }

  return <section className="dp-action" aria-label="Automatic document processing">
    <div className="dp-intro"><span className="dp-mark"><Sparkles size={20} /></span><div><h3>From document to structured data</h3><p>Discover fields and repeating sections, extract their values, then refine the schema.</p></div></div>
    <div className="dp-controls"><label>Extraction model<select aria-label="Automatic extraction model" value={model ?? ""} disabled={!ready || busy || Boolean(pending) || unresolvedIdentity} onChange={(event) => { if (isExtractionModel(event.target.value)) setChoice(event.target.value); }}>
      {!model && <option value="">{ready ? "No model available" : "Loading models…"}</option>}
      {model && !config?.available_models.includes(model) && <option value={model}>{modelName(model)} · saved request</option>}
      {config?.available_models.map((item) => <option key={item} value={item}>{modelName(item)}</option>)}
    </select></label><button className="pd-primary" disabled={primaryAction.kind === "disabled"} onClick={() => void process()}>{busy ? <Loader2 size={16} className="pd-spin" /> : <Sparkles size={15} />}{busy ? "Starting…" : primaryAction.kind === "open" ? "Open extracted data" : unresolvedIdentity && !identity?.processId ? "Check submission" : "Process document"}</button></div>
    <p className="dp-hint">{hasPendingParse ? "An existing parse is still running. Check its saved status below." : config && !config.enabled ? config.disabled_reason : parseResultId ? "Uses the saved parse. You can edit fields and instructions after extraction." : "Parses this document and builds its schema automatically. You can edit every field afterward."}</p>
    {error && <div className="dp-error" role="alert"><span>{error}</span><button className="pd-text" onClick={() => setAttempt((value) => value + 1)}>Check saved progress</button></div>}
    {current && <div className="dp-progress" role="status"><div className="dp-progress-status">{current.status === "failed" ? <AlertCircle size={16} /> : isTerminalDocumentProcess(current) ? <Check size={16} /> : <Loader2 size={16} className="pd-spin" />}<strong>{labels[current.status]}</strong><button className="pd-icon" aria-label="Refresh processing progress" onClick={() => setAttempt((value) => value + 1)}><RefreshCw size={14} /></button></div>
      {current.status === "submission_unknown" && <p>We cannot yet confirm the provider outcome. Check saved progress; another submission will not be started.</p>}
      {current.issues.length > 0 && <ul>{current.issues.map((issue, index) => <li key={index}>{processIssueMessage(issue, current.status === "failed" ? "failed" : "result")}</li>)}</ul>}
      {current.status === "failed" && <>
        {current.parse_result_id && <a className="dp-result-link" href={`/extract${extractionSelectionQuery({ documentId: document.id, templateId: null, version: null, parseResultId: current.parse_result_id, tab: "build" })}`}>Create fields from the saved parse <ArrowRight size={14} /></a>}
        {current.issues.some((issue) => /^[a-z][a-z0-9_]{0,79}$/.test(issue)) && <details className="ex-originals"><summary>Technical details</summary><ul>{current.issues.filter((issue) => /^[a-z][a-z0-9_]{0,79}$/.test(issue)).map((issue, index) => <li key={index}><code>{issue}</code></li>)}</ul></details>}
      </>}
      {current.notes.length > 0 && <div><strong>Discovery notes</strong><ul>{current.notes.map((note, index) => <li key={index}>{note}</li>)}</ul></div>}
      {resultUrl && <a className="dp-result-link" href={resultUrl}>Review data and edit schema <ArrowRight size={14} /></a>}
      {current.raw_available && current.extraction_id && !resultUrl && <details className="ex-originals"><summary>Original extraction response</summary><p>The saved response remains available even when a schema could not be created.</p><a href={extractionRawUrl(current.extraction_id)} download>Download original model response</a></details>}
      {processes.length > 1 && <label className="dp-saved">Saved processing<select aria-label="Saved automatic processing" value={current.id} onChange={(event) => setSelectedId(event.target.value)}>{processes.map((item) => <option value={item.id} key={item.id}>{new Date(item.created_at).toLocaleString()} · {labels[item.status]}</option>)}</select></label>}
    </div>}
  </section>;
}
