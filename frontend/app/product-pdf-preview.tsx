"use client";

import { useEffect, useRef, useState } from "react";
import type { PDFDocumentLoadingTask, PDFDocumentProxy, RenderTask } from "pdfjs-dist";
import { pdfPreviewLayout } from "../lib/pdf-preview-layout";
import "./product-pdf-preview.css";

/** A single controlled page from bytes already verified by getProductSource. */
export function ProductPdfPreview({ blob, page, name, url }: { blob: Blob; page: number; name: string; url: string }) {
  const container = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const [width, setWidth] = useState(0);
  const [loaded, setLoaded] = useState<{ blob: Blob; pdf: PDFDocumentProxy } | null>(null);
  const [finished, setFinished] = useState<{ blob: Blob; page: number; width: number; error: boolean } | null>(null);
  const [failed, setFailed] = useState<Blob | null>(null);
  const pdf = loaded?.blob === blob ? loaded.pdf : null;
  const complete = finished?.blob === blob && finished.page === page && finished.width === width;
  const error = failed === blob || (complete && finished.error);

  useEffect(() => {
    const element = container.current;
    if (!element) return;
    const observer = new ResizeObserver(([entry]) => { if (entry) setWidth(Math.floor(entry.contentRect.width) + 32); });
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    let cancelled = false;
    let task: PDFDocumentLoadingTask | undefined;
    void Promise.all([import("pdfjs-dist"), blob.arrayBuffer()]).then(async ([pdfjs, bytes]) => {
      if (cancelled) return;
      pdfjs.GlobalWorkerOptions.workerSrc = "/pdf.worker.min.mjs";
      task = pdfjs.getDocument({ data: new Uint8Array(bytes), isEvalSupported: false, enableXfa: false, maxImageSize: 20_000_000, stopAtErrors: true });
      const document = await task.promise;
      if (document.numPages > 10) throw new Error("Preview page limit");
      if (!cancelled) setLoaded({ blob, pdf: document });
    }).catch(() => { if (!cancelled) setFailed(blob); });
    return () => { cancelled = true; if (task) void task.destroy().catch(() => {}); };
  }, [blob]);

  useEffect(() => {
    if (!pdf || width <= 0) return;
    let cancelled = false;
    let render: RenderTask | undefined;
    void pdf.getPage(page).then(async (pdfPage) => {
      const target = canvas.current;
      if (cancelled || !target) return;
      const base = pdfPage.getViewport({ scale: 1 });
      const layout = pdfPreviewLayout(base.width, base.height, width, window.devicePixelRatio || 1);
      const viewport = pdfPage.getViewport({ scale: layout.scale });
      target.width = layout.width; target.height = layout.height;
      target.style.width = `${layout.cssWidth}px`; target.style.height = `${layout.cssHeight}px`;
      render = pdfPage.render({ canvas: target, viewport });
      await render.promise;
      if (!cancelled) setFinished({ blob, page, width, error: false });
    }).catch(() => { if (!cancelled) setFinished({ blob, page, width, error: true }); });
    return () => { cancelled = true; render?.cancel(); };
  }, [blob, page, pdf, width]);

  return <div className="product-pdf-preview" ref={container} aria-label={`Source PDF: ${name}, page ${page}`} data-rendered={complete && !error ? "true" : "false"}>
    {error ? <p className="product-pdf-message" role="alert">This page could not be previewed. <a href={url} target="_blank" rel="noreferrer">Open the original PDF</a>.</p> : !complete && <p className="product-pdf-message" role="status">Rendering page {page}…</p>}
    <canvas key={`${page}-${width}`} ref={canvas} className={complete && !error ? "" : "product-pdf-hidden"} role="img" aria-label={`${name}, page ${page}`} />
  </div>;
}
