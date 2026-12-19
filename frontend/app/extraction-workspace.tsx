"use client";
/* eslint-disable @next/next/no-img-element -- Private source Blobs are verified locally and must not be sent to an image optimizer. */

import { AlertCircle, ArrowLeft, Braces, Check, ChevronDown, FileText, Layers3, Loader2, Plus, RefreshCw, Save, Trash2 } from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import type { KeyboardEvent, MouseEvent } from "react";
import {
  archiveTemplate, createTemplate, emptySchema, getTemplate, getTemplateVersion, listTemplates,
  listTemplateVersions, parseSchema, saveTemplateVersion, schemaIssues,
} from "../lib/extraction-api";
import type { ExtractionSchema, ExtractionTemplate, TemplateDraft } from "../lib/extraction-api";
import { getProductDocument, getProductHistory, getProductSource, listProductDocuments } from "../lib/product-api";
import type { ProductDocument, ProductHistoryEntry } from "../lib/product-api";
import { ProductApiError } from "../lib/product-api";
import { changesTemplateSelection, extractionSelectionQuery, parseExtractionSelection, templateSelectionKey } from "../lib/extraction-selection";
import type { ExtractionSelection, ExtractionTab } from "../lib/extraction-selection";
import { ExtractionResults } from "./extraction-results";
import { SchemaBuilder } from "./schema-builder";
import { schemaStats } from "../lib/schema-builder";
import { ProductPdfPreview } from "./product-pdf-preview";
import "./extraction-workspace.css";

const message = (failure: unknown) => failure instanceof Error ? failure.message : "The request could not be completed.";
const pretty = (value: unknown) => JSON.stringify(value, null, 2);
const date = (value: string) => new Date(value).toLocaleDateString(undefined, { month: "short", day: "numeric" });
const fingerprint = (draft: TemplateDraft) => JSON.stringify(draft);
const selectionEvent = "taffybop:extraction-selection";
const subscribeQuery = (callback: () => void) => {
  window.addEventListener("popstate", callback); window.addEventListener(selectionEvent, callback);
  return () => { window.removeEventListener("popstate", callback); window.removeEventListener(selectionEvent, callback); };
};
function writeSelection(selection: ExtractionSelection, replace = false) {
  const url = `${window.location.pathname}${extractionSelectionQuery(selection)}`;
  if (url !== `${window.location.pathname}${window.location.search}`) window.history[replace ? "replaceState" : "pushState"](window.history.state, "", url);
  window.dispatchEvent(new Event(selectionEvent));
}
const querySnapshot = () => window.location.search;
const serverQuery = () => "";

export function ExtractionWorkspace({ view = "extract" }: { view?: "extract" | "templates" }) {
  const query = useSyncExternalStore(subscribeQuery, querySnapshot, serverQuery);
  const { selection, error: selectionError } = parseExtractionSelection(query);
  const documentId = selection.documentId ?? "";
  const selectedTemplateId = selection.templateId;
  const selectedVersion = selection.version;
  const tab = selection.tab;
  const [templates, setTemplates] = useState<ExtractionTemplate[]>([]);
  const [nextTemplateCursor, setNextTemplateCursor] = useState<string | null>(null);
  const [templatesLoading, setTemplatesLoading] = useState(true);
  const [libraryError, setLibraryError] = useState<string | null>(null);
  const [signInRequired, setSignInRequired] = useState(false);
  const [templateAttempt, setTemplateAttempt] = useState(0);
  const [active, setActive] = useState<ExtractionTemplate | null>(null);
  const [revision, setRevision] = useState<ExtractionTemplate | null>(null);
  const [versions, setVersions] = useState<ExtractionTemplate[]>([]);
  const [versionCursor, setVersionCursor] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [schema, setSchema] = useState<ExtractionSchema>(emptySchema);
  const [json, setJson] = useState(() => pretty(emptySchema()));
  const [jsonErrors, setJsonErrors] = useState<string[]>([]);
  const [loadedFingerprint, setLoadedFingerprint] = useState(() => fingerprint({ name: "", description: "", json_schema: emptySchema() }));
  const [busy, setBusy] = useState<"load" | "save" | "archive" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [archiveConfirm, setArchiveConfirm] = useState(false);
  const [selectionAttempt, setSelectionAttempt] = useState(0);
  const loadedSelection = useRef("new");
  const approvedNavigation = useRef<string | null>(null);
  const [mobilePanel, setMobilePanel] = useState<"source" | "editor">("editor");
  const [documents, setDocuments] = useState<ProductDocument[]>([]);
  const [documentCursor, setDocumentCursor] = useState<string | null>(null);
  const [documentLoading, setDocumentLoading] = useState(true);
  const [documentError, setDocumentError] = useState<string | null>(null);
  const [document, setDocument] = useState<ProductDocument | null>(null);
  const [history, setHistory] = useState<ProductHistoryEntry[]>([]);
  const [source, setSource] = useState<{ id: string; url: string; blob: Blob } | null>(null);
  const [page, setPage] = useState(1);
  const actionController = useRef<AbortController | null>(null);
  const paginationController = useRef<AbortController | null>(null);
  const documentsController = useRef<AbortController | null>(null);
  const draft: TemplateDraft = { name, description, json_schema: schema };
  const dirty = fingerprint(draft) !== loadedFingerprint || jsonErrors.length > 0;
  const validation = schemaIssues(schema);
  const fieldCount = schemaStats(schema).fields;
  const jsonValidation = jsonErrors.length ? jsonErrors : validation;
  const selectionResolved = templateSelectionKey(selection) === templateSelectionKey({ templateId: revision?.id ?? null, version: revision?.version ?? null });
  const selectionPending = !selectionResolved && !selectionError && !error;
  const savable = name.trim().length > 0 && !jsonErrors.length && !validation.length && !busy && dirty && selectionResolved && !selectionError;
  const currentDocument = document?.id === documentId ? document : null;
  const sourceUrl = source?.id === currentDocument?.source.id ? source?.url : null;
  const savedParse = history.find((entry) => entry.job.document_id === documentId && entry.job.status === "succeeded" && entry.job.result_id
    && (!selection.parseResultId || entry.job.result_id === selection.parseResultId));

  const loadDraft = useCallback((value: ExtractionTemplate | null) => {
    const next = value ? { name: value.name, description: value.description, json_schema: value.json_schema } : { name: "", description: "", json_schema: emptySchema() };
    setName(next.name); setDescription(next.description); setSchema(next.json_schema); setJson(pretty(next.json_schema));
    setJsonErrors([]); setLoadedFingerprint(fingerprint(next)); setRevision(value); setError(null); setNotice(null); setArchiveConfirm(false);
  }, [setName, setDescription, setSchema, setJson, setJsonErrors, setLoadedFingerprint, setRevision, setError, setNotice, setArchiveConfirm]);

  useEffect(() => {
    const requested = { templateId: selectedTemplateId, version: selectedVersion };
    const key = templateSelectionKey(requested);
    if (loadedSelection.current === key) return;
    actionController.current?.abort();
    loadedSelection.current = "";
    const controller = new AbortController(); actionController.current = controller;
    void Promise.resolve().then(async () => {
      if (controller.signal.aborted) return;
      setBusy("load"); setActive(null); setVersions([]); setVersionCursor(null); loadDraft(null);
      if (!selectedTemplateId) { loadedSelection.current = "new"; setBusy(null); return; }
      try {
        const [current, listing, chosen] = await Promise.all([
          getTemplate(selectedTemplateId, { signal: controller.signal }),
          listTemplateVersions(selectedTemplateId, { signal: controller.signal }),
          selectedVersion === null ? Promise.resolve(null) : getTemplateVersion(selectedTemplateId, selectedVersion, { signal: controller.signal }),
        ]);
        if (controller.signal.aborted) return;
        const saved = chosen ?? current;
        loadedSelection.current = templateSelectionKey({ templateId: saved.id, version: saved.version });
        setActive(current); loadDraft(saved);
        setVersions(listing.versions.some((item) => item.version_id === saved.version_id) ? listing.versions : [...listing.versions, saved]);
        setVersionCursor(listing.next_cursor);
        writeSelection({ ...parseExtractionSelection(window.location.search).selection, templateId: saved.id, version: saved.version }, true);
      } catch (failure) {
        if (!controller.signal.aborted) { setError(message(failure)); if (failure instanceof ProductApiError && failure.status === 401) setSignInRequired(true); }
      } finally { if (!controller.signal.aborted) setBusy(null); }
    });
    return () => controller.abort();
  }, [selectedTemplateId, selectedVersion, selectionAttempt, loadDraft]);

  useEffect(() => {
    const previous = parseExtractionSelection(query).selection;
    const previousUrl = `${window.location.pathname}${query}${window.location.hash}`;
    const guardHistory = () => {
      const approved = approvedNavigation.current; approvedNavigation.current = null;
      if (approved === `${window.location.pathname}${window.location.search}`) return;
      const next = parseExtractionSelection(window.location.search).selection;
      if (!changesTemplateSelection(previous, next)) return;
      const mutating = busy === "save" || busy === "archive";
      if (mutating || (dirty && !window.confirm("Discard unsaved template changes?"))) {
        window.history.replaceState(window.history.state, "", previousUrl);
        window.dispatchEvent(new Event(selectionEvent));
        if (mutating) setNotice("Wait for this operation to finish before switching templates.");
      }
    };
    window.addEventListener("popstate", guardHistory, true);
    return () => window.removeEventListener("popstate", guardHistory, true);
  }, [query, dirty, busy]);

  useEffect(() => {
    const controller = new AbortController();
    void listTemplates(null, { signal: controller.signal }).then((listing) => {
      if (!controller.signal.aborted) { setTemplates(listing.templates); setNextTemplateCursor(listing.next_cursor); setLibraryError(null); }
    }).catch((failure: unknown) => { if (!controller.signal.aborted) { setLibraryError(message(failure)); if (failure instanceof ProductApiError && failure.status === 401) setSignInRequired(true); } }).finally(() => { if (!controller.signal.aborted) setTemplatesLoading(false); });
    return () => controller.abort();
  }, [templateAttempt]);

  useEffect(() => {
    const controller = new AbortController();
    void listProductDocuments(null, { signal: controller.signal }).then((listing) => {
      if (!controller.signal.aborted) { setDocuments(listing.documents); setDocumentCursor(listing.next_cursor); }
    }).catch((failure: unknown) => { if (!controller.signal.aborted) setDocumentError(message(failure)); }).finally(() => { if (!controller.signal.aborted) setDocumentLoading(false); });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    if (documentId) void Promise.all([getProductDocument(documentId, { signal: controller.signal }), getProductHistory(documentId, { signal: controller.signal })]).then(([selected, entries]) => {
      if (!controller.signal.aborted) { setDocument(selected); setHistory(entries.jobs); setDocumentError(null); }
    }).catch((failure: unknown) => { if (!controller.signal.aborted) setDocumentError(message(failure)); });
    return () => controller.abort();
  }, [documentId]);

  useEffect(() => {
    const controller = new AbortController(); let objectUrl: string | null = null;
    if (currentDocument) void getProductSource(currentDocument.source, { signal: controller.signal }).then((blob) => {
      if (!controller.signal.aborted) { objectUrl = URL.createObjectURL(blob); setSource({ id: currentDocument.source.id, url: objectUrl, blob }); }
    }).catch((failure: unknown) => { if (!controller.signal.aborted) setDocumentError(message(failure)); });
    return () => { controller.abort(); if (objectUrl) URL.revokeObjectURL(objectUrl); };
  }, [currentDocument]);

  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);
  useEffect(() => () => { actionController.current?.abort(); paginationController.current?.abort(); documentsController.current?.abort(); }, []);

  function chooseDocument(id: string) {
    writeSelection({ ...selection, documentId: id || null, parseResultId: null, extractionId: null, processId: null }); setPage(1); setDocumentError(null);
  }
  function setTab(next: ExtractionTab) { writeSelection({ ...selection, tab: next }); }
  function discardAllowed() { return !dirty || window.confirm("Discard unsaved template changes?"); }
  function leaveWorkspace(event: MouseEvent<HTMLElement>) {
    const link = (event.target as HTMLElement).closest("a");
    if (event.defaultPrevented || !link) return;
    if (!discardAllowed()) event.preventDefault();
    else { const target = new URL(link.href, window.location.href); approvedNavigation.current = `${target.pathname}${target.search}`; }
  }
  function switchTab(event: KeyboardEvent<HTMLDivElement>) {
    const tabs = ["build", "json", "results"] as const;
    const index = tabs.indexOf(tab);
    const next = event.key === "ArrowRight" ? (index + 1) % tabs.length : event.key === "ArrowLeft" ? (index + tabs.length - 1) % tabs.length : event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : null;
    if (next === null) return;
    event.preventDefault(); setTab(tabs[next]); event.currentTarget.querySelector<HTMLButtonElement>(`#ex-${tabs[next]}-tab`)?.focus();
  }
  function newTemplate() { if (busy || !discardAllowed()) return; actionController.current?.abort(); loadedSelection.current = "new"; setActive(null); setVersions([]); setVersionCursor(null); loadDraft(null); writeSelection({ ...selection, templateId: null, version: null, extractionId: null, tab: "build" }); }
  function editSchema(next: ExtractionSchema) { setSchema(next); setJson(pretty(next)); setJsonErrors([]); setError(null); setNotice(null); }
  function openTemplate(id: string) {
    if (busy || !discardAllowed()) return;
    loadedSelection.current = "";
    writeSelection({ ...selection, templateId: id, version: null, extractionId: null }); setSelectionAttempt((value) => value + 1);
  }
  function openVersion(version: number) {
    if (!active || busy || !discardAllowed()) return;
    loadedSelection.current = "";
    writeSelection({ ...selection, templateId: active.id, version, extractionId: null }); setSelectionAttempt((value) => value + 1);
  }
  async function moreVersions() {
    if (!active || !versionCursor || busy) return;
    const controller = new AbortController(); actionController.current = controller; setBusy("load");
    try { const listing = await listTemplateVersions(active.id, { signal: controller.signal }, versionCursor); if (!controller.signal.aborted) { setVersions((items) => [...items, ...listing.versions.filter((item) => !items.some((previous) => previous.version_id === item.version_id))]); setVersionCursor(listing.next_cursor); } }
    catch (failure) { if (!controller.signal.aborted) setError(message(failure)); }
    finally { if (!controller.signal.aborted) setBusy(null); }
  }
  async function save() {
    if (!savable) return;
    const controller = new AbortController(); actionController.current = controller;
    setBusy("save"); setError(null); setNotice(null);
    try {
      const payload = { ...draft, name: name.trim() };
      const saved = active ? await saveTemplateVersion(active.id, active.version, payload, { signal: controller.signal }) : await createTemplate(payload, { signal: controller.signal });
      if (!controller.signal.aborted) {
        loadedSelection.current = templateSelectionKey({ templateId: saved.id, version: saved.version });
        setActive(saved); loadDraft(saved); setVersions((current) => [saved, ...current]);
        writeSelection({ ...parseExtractionSelection(window.location.search).selection, templateId: saved.id, version: saved.version, extractionId: null }, !active);
        setTemplates((current) => [saved, ...current.filter((item) => item.id !== saved.id)]);
        setNotice(`Version ${saved.version} saved. Earlier versions remain unchanged.`);
      }
    } catch (failure) { if (!controller.signal.aborted) setError(message(failure)); }
    finally { if (!controller.signal.aborted) setBusy(null); }
  }
  async function archive() {
    if (!active || busy) return;
    const controller = new AbortController(); actionController.current = controller; setBusy("archive");
    try {
      await archiveTemplate(active.id, { signal: controller.signal });
      if (!controller.signal.aborted) { loadedSelection.current = "new"; setTemplates((current) => current.filter((item) => item.id !== active.id)); setActive(null); setVersions([]); setVersionCursor(null); loadDraft(null); writeSelection({ ...parseExtractionSelection(window.location.search).selection, templateId: null, version: null }, true); setNotice("Template archived. Existing run history keeps its original version."); }
    } catch (failure) { if (!controller.signal.aborted) setError(message(failure)); }
    finally { if (!controller.signal.aborted) setBusy(null); }
  }
  async function moreTemplates() {
    if (!nextTemplateCursor || templatesLoading) return;
    const controller = new AbortController(); paginationController.current = controller; setTemplatesLoading(true);
    try { const listing = await listTemplates(nextTemplateCursor, { signal: controller.signal }); if (!controller.signal.aborted) { setTemplates((current) => [...current, ...listing.templates.filter((item) => !current.some((previous) => previous.id === item.id))]); setNextTemplateCursor(listing.next_cursor); } }
    catch (failure) { if (!controller.signal.aborted) setLibraryError(message(failure)); }
    finally { if (!controller.signal.aborted) setTemplatesLoading(false); }
  }
  async function moreDocuments() {
    if (!documentCursor || documentLoading) return;
    const controller = new AbortController(); documentsController.current = controller; setDocumentLoading(true);
    try { const listing = await listProductDocuments(documentCursor, { signal: controller.signal }); if (!controller.signal.aborted) { setDocuments((current) => [...current, ...listing.documents.filter((item) => !current.some((previous) => previous.id === item.id))]); setDocumentCursor(listing.next_cursor); } }
    catch (failure) { if (!controller.signal.aborted) setDocumentError(message(failure)); }
    finally { if (!controller.signal.aborted) setDocumentLoading(false); }
  }

  return <main className="ex-workspace">
    <header className="ex-header" onClickCapture={leaveWorkspace}><Link href="/" className="ex-brand"><Layers3 size={22} aria-hidden="true" />TaffyBop</Link><nav aria-label="Workspace"><Link href="/documents">Documents</Link><Link href="/extract" aria-current={view === "extract" ? "page" : undefined}>Extract</Link><Link href="/templates" aria-current={view === "templates" ? "page" : undefined}>Templates</Link><Link href="/account">Account</Link></nav></header>
    <div className="ex-layout">
      <aside className="ex-library"><div className="ex-library-heading"><div><p className="ex-eyebrow">YOUR WORKSPACE</p><h1>Templates</h1></div><button className="ex-icon" aria-label="Refresh templates" disabled={templatesLoading || !!busy} onClick={() => { setTemplatesLoading(true); setTemplateAttempt((value) => value + 1); }}><RefreshCw size={16} className={templatesLoading ? "ex-spin" : ""} /></button></div>
        <p className="ex-subtitle">Define once. Reuse across documents.</p><button className="ex-primary ex-new" onClick={newTemplate} disabled={!!busy}><Plus size={16} />New template</button>
        {libraryError && <div className="ex-error" role="alert">{libraryError}{signInRequired ? <a className="ex-text" href="/auth/login">Sign in to your workspace</a> : <button className="ex-text" onClick={() => { setTemplatesLoading(true); setTemplateAttempt((value) => value + 1); }}>Try again</button>}</div>}
        <div className="ex-template-list" aria-busy={templatesLoading}>{templates.map((item) => <button key={item.id} className={`ex-template ${active?.id === item.id ? "ex-template-selected" : ""}`} disabled={!!busy} onClick={() => void openTemplate(item.id)}><Braces size={17} /><span><strong>{item.name}</strong><small>Version {item.version} · {date(item.updated_at)}</small></span></button>)}
          {!templates.length && !templatesLoading && !libraryError && <p className="ex-library-empty">Your saved templates will appear here.</p>}
          {templatesLoading && !templates.length && <p className="ex-library-empty" role="status">Loading your templates…</p>}
        </div>{nextTemplateCursor && <button className="ex-text ex-more" disabled={templatesLoading} onClick={() => void moreTemplates()}>{templatesLoading ? "Loading…" : "Load more templates"}<ChevronDown size={13} /></button>}
        <div className="ex-library-note"><Layers3 size={16} /><p>Every save creates a version. Previous runs keep the fields they used.</p></div>
      </aside>
      <section className="ex-main">
        <div className="ex-main-heading"><div><p className="ex-eyebrow">{view === "templates" ? "TEMPLATE LIBRARY" : "DOCUMENT EXTRACTION"}</p><h2>{active ? active.name : "Build your extraction template"}</h2></div><div className="ex-heading-actions">{active && <button className="ex-icon" aria-label="Archive template" title="Archive template" disabled={!!busy} onClick={() => setArchiveConfirm((value) => !value)}><Trash2 size={17} /></button>}<button className="ex-primary" onClick={() => void save()} disabled={!savable}>{busy === "save" ? <Loader2 size={15} className="ex-spin" /> : <Save size={15} />}{active ? "Save new version" : "Save template"}</button></div></div>
        <div className="ex-draft-meta"><span className={`ex-draft-status ${dirty ? "ex-draft-status-edited" : ""}`}>{dirty ? "Unsaved changes" : revision ? `Saved version ${revision.version}` : "New template"}</span>{active && <label className="ex-version">Version <select value={revision?.version ?? active.version} disabled={!!busy} onChange={(event) => void openVersion(Number(event.target.value))}>{versions.map((item) => <option key={item.version_id} value={item.version}>{item.version}{item.version === active.version ? " · latest" : ""}</option>)}</select></label>}{versionCursor && <button className="ex-text" disabled={!!busy} onClick={() => void moreVersions()}>Load older versions</button>}{revision && active && revision.version !== active.version && <span>Viewing an earlier version. Saving creates version {active.version + 1}.</span>}</div>
        {archiveConfirm && <div className="ex-archive-confirm"><div><strong>Archive this template?</strong><p>It will leave your template list. Saved run history keeps its original schema.</p></div><button className="ex-secondary" disabled={!!busy} onClick={() => setArchiveConfirm(false)}>Keep template</button><button className="ex-danger" disabled={!!busy} onClick={() => void archive()}>{busy === "archive" ? "Archiving…" : "Archive"}</button></div>}
        {selectionError && <div className="ex-error" role="alert">{selectionError}</div>}
        {selectionPending && <p className="ex-library-empty" role="status">Opening the saved template version…</p>}
        {error && <div className="ex-error" role="alert"><AlertCircle size={16} /><span>{error}</span></div>}
        {notice && <div className="ex-success" role="status"><Check size={15} />{notice}</div>}
        <div className="ex-template-details"><label><span>Template name</span><input value={name} onChange={(event) => { setName(event.target.value); setNotice(null); }} placeholder="Name your template" maxLength={120} disabled={!!busy || selectionPending} /></label><label><span>Description <small>optional</small></span><input value={description} onChange={(event) => { setDescription(event.target.value); setNotice(null); }} placeholder="What is this template used for?" maxLength={2000} disabled={!!busy || selectionPending} /></label></div>
        <div className="ex-mobile-panels" aria-label="Workspace panel"><button aria-pressed={mobilePanel === "editor"} onClick={() => setMobilePanel("editor")}>Template</button><button aria-pressed={mobilePanel === "source"} onClick={() => setMobilePanel("source")}>Source document</button></div>
        <div className="ex-panels" data-mobile-panel={mobilePanel}>
          <section className="ex-source-panel"><div className="ex-panel-toolbar"><h3><FileText size={15} />Source document</h3><Link href="/documents">Open library</Link></div><div className="ex-document-select"><label><span>Document to preview</span><select value={documentId} onChange={(event) => chooseDocument(event.target.value)} disabled={documentLoading && !documents.length}><option value="">{documentLoading ? "Loading documents…" : "Choose a saved document"}</option>{currentDocument && !documents.some((item) => item.id === currentDocument.id) && <option value={currentDocument.id}>{currentDocument.display_name}</option>}{documents.map((item) => <option key={item.id} value={item.id}>{item.display_name}</option>)}</select></label>{documentCursor && <button className="ex-text" disabled={documentLoading} onClick={() => void moreDocuments()}>Load more</button>}</div>
            {documentError && <div className="ex-error" role="alert">{documentError}</div>}
            {currentDocument && <div className="ex-preview-toolbar"><span>{currentDocument.source.media_type === "application/pdf" ? "PDF" : "Image"} · {currentDocument.page_count} {currentDocument.page_count === 1 ? "page" : "pages"}{sourceUrl && <> · <a href={sourceUrl} target="_blank" rel="noreferrer">Open source</a></>}</span><label>Page <select value={page} onChange={(event) => setPage(Number(event.target.value))}>{Array.from({ length: currentDocument.page_count }, (_, index) => <option key={index} value={index + 1}>{index + 1}</option>)}</select></label></div>}
            <div className="ex-preview">{currentDocument && sourceUrl ? currentDocument.source.media_type === "application/pdf" ? <ProductPdfPreview key={currentDocument.source.id} blob={source!.blob} page={page} name={currentDocument.display_name} url={sourceUrl} /> : <img src={sourceUrl} alt={`Source: ${currentDocument.display_name}`} /> : <div className="ex-source-empty"><div className="ex-paper-icon"><FileText size={36} strokeWidth={1.3} /></div><h3>{documentId ? "Opening your document…" : "Keep your source in view"}</h3><p>{documentId ? "Loading the saved original." : "Choose a document to build fields while reading it. You can also create a template without a document."}</p>{!documentId && <Link className="ex-secondary" href="/documents">Choose or upload a document</Link>}</div>}</div>
            {currentDocument && <div className="ex-source-status"><span className={`ex-dot ${savedParse ? "ex-dot-ready" : ""}`} />{savedParse ? savedParse.evidence_kind === "simulation" ? "Saved parse is a simulation" : "Saved parse ready" : "No successful saved parse"}<Link href={`/documents?document=${currentDocument.id}`}>View parsing</Link></div>}
          </section>
          <section className="ex-editor-panel"><div className="ex-panel-toolbar"><div className="ex-tabs" role="tablist" aria-label="Template editor" onKeyDown={switchTab}><button role="tab" id="ex-build-tab" aria-selected={tab === "build"} tabIndex={tab === "build" ? 0 : -1} aria-controls="ex-editor-content" onClick={() => setTab("build")}>Build</button><button role="tab" id="ex-json-tab" aria-selected={tab === "json"} tabIndex={tab === "json" ? 0 : -1} aria-controls="ex-editor-content" onClick={() => setTab("json")}><Braces size={13} />JSON</button><button role="tab" id="ex-results-tab" aria-selected={tab === "results"} tabIndex={tab === "results" ? 0 : -1} aria-controls="ex-editor-content" onClick={() => setTab("results")}>Results</button></div><span className="ex-field-count">{fieldCount} {fieldCount === 1 ? "field" : "fields"}</span></div>
            <div id="ex-editor-content" role="tabpanel" aria-labelledby={`ex-${tab}-tab`} className="ex-editor-content">
              {tab === "build" && <><div className="ex-editor-intro"><h3>Your fields, your structure</h3><p>Describe each field and repeating section. Save changes, then re-extract from the same document.</p></div>{jsonErrors.length > 0 && <div className="ex-error" role="alert">Your JSON draft has errors. This is the last valid field layout.<button className="ex-text" onClick={() => setTab("json")}>Fix JSON before editing fields</button></div>}<fieldset className="ex-fields-boundary" disabled={!!busy || selectionPending || jsonErrors.length > 0}><SchemaBuilder key={`${selectedTemplateId ?? "new"}:${selectedVersion ?? "latest"}`} value={schema} onChange={editSchema} onError={setError} /></fieldset>{validation.length > 0 && <ul className="ex-validation" role="alert">{validation.map((issue) => <li key={issue}>{issue}</li>)}</ul>}<p className="ex-required-note">Required fields are checked during review. Missing values should remain empty, never guessed.</p></>}
              {tab === "json" && <div className="ex-json-editor"><div className="ex-editor-intro"><h3>JSON Schema</h3><p>The same fields as the builder, with a structured view.</p></div><label className="ex-sr-only" htmlFor="ex-json">Template JSON Schema</label><textarea id="ex-json" className="ex-code" spellCheck={false} value={json} maxLength={262_144} disabled={!!busy || selectionPending} onChange={(event) => { const text = event.target.value; setJson(text); const checked = parseSchema(text); setJsonErrors(checked.issues); if (checked.schema) setSchema(checked.schema); setNotice(null); }} aria-invalid={jsonValidation.length > 0} aria-describedby="ex-json-status" /><div id="ex-json-status" className={jsonValidation.length ? "ex-json-invalid" : "ex-json-valid"}>{jsonValidation.length ? <ul>{jsonValidation.map((issue) => <li key={issue}>{issue}</li>)}</ul> : <><Check size={14} />Valid schema · synchronized with Build</>}</div><button className="ex-text" disabled={jsonErrors.length > 0 || !!busy} onClick={() => setJson(pretty(schema))}>Format JSON</button></div>}
              {tab === "results" && <ExtractionResults document={currentDocument} parse={savedParse} template={selectionResolved ? revision : null} unsaved={dirty || !selectionResolved} processId={selection.processId ?? null} initialExtractionId={selection.extractionId ?? null} expectedParseResultId={selection.parseResultId ?? null} onEditSchema={() => setTab("build")} onEvidence={(evidencePage) => { setPage(evidencePage); setMobilePanel("source"); }} />}
            </div><div className="ex-editor-footer"><span>{revision ? `Version ${revision.version} · ${date(revision.updated_at)}` : "Draft · not saved yet"}</span><span>Up to 100 fields</span></div>
          </section>
        </div>
        <div className="ex-run-bar"><div><span className="ex-run-icon"><Layers3 size={18} /></span><div><strong>From saved fields to reviewed values.</strong><p>Open Results to check availability, run extraction and review saved output.</p></div></div><button className="ex-secondary" onClick={() => { setTab("results"); setMobilePanel("editor"); }}>Open results</button></div>
        <footer className="ex-footer"><Link href="/documents"><ArrowLeft size={12} />Back to documents</Link><Link href="/privacy">Privacy &amp; retention</Link></footer>
      </section>
    </div>
  </main>;
}
