"use client";

import { useEffect, useState } from "react";
import { extractionRawUrl, getExtractionRawPreview } from "../lib/extraction-api";
import type { ExtractionRun } from "../lib/extraction-api";
import { getProductRawPreview, getProductResult, productArtifactUrl } from "../lib/product-api";
import type { ProductResult } from "../lib/product-api";

/** Original outputs are loaded only on request; no provider processing occurs. */
export function ExtractionOriginals({ run }: { run: ExtractionRun }) {
  return <Originals key={run.id} run={run} />;
}
function Originals({ run }: { run: ExtractionRun }) {
  const [open, setOpen] = useState(false);
  const [parsed, setParsed] = useState<ProductResult | null>(null);
  const [raw, setRaw] = useState<string | null>(null);
  const [modelRaw, setModelRaw] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    void getProductResult(run.parse_result_id, { signal: controller.signal }).then(async (result) => {
      if (result.document_id !== run.document_id) throw new Error("The original parse does not belong to this document.");
      if (controller.signal.aborted) return;
      setParsed(result);
      const original = await getProductRawPreview(result.raw.id, { signal: controller.signal });
      if (!controller.signal.aborted) setRaw(original);
    }).catch((failure) => { if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : "The original parse could not be opened."); });
    if (run.raw_artifact) void getExtractionRawPreview(run.id, { signal: controller.signal }).then((value) => { if (!controller.signal.aborted) setModelRaw(value); })
      .catch((failure) => { if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : "The original model response could not be opened."); });
    return () => controller.abort();
  }, [open, run.document_id, run.id, run.parse_result_id, run.raw_artifact]);
  return <details className="ex-originals" onToggle={(event) => setOpen(event.currentTarget.open)}><summary>Original parser and model output</summary><p>Saved provider responses remain unchanged. Schema edits and reviewed values are saved separately.</p>
    {run.raw_artifact && <a href={extractionRawUrl(run.id)} download>Download model response</a>}{parsed && <a href={productArtifactUrl(parsed.raw.id, true)} download>Download parser response</a>}
    {error && <p role="alert">{error}</p>}
    <details><summary>Parser JSON</summary><pre>{raw ?? "Loading saved parser response…"}</pre></details>
    <details><summary>Model response</summary><pre>{modelRaw ?? (run.raw_artifact ? "Loading saved response…" : "No model response was captured.")}</pre></details>
    {parsed && <details><summary>Parsed text</summary>{parsed.text.pages.map((page, index) => <div key={index}><p>Page {page.page_number}</p><pre>{page.content}</pre></div>)}</details>}
  </details>;
}
