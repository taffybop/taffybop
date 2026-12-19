"use client";

import { memo, useState } from "react";
import { MarkdownPreview } from "../lib/markdown-preview";
import "./markdown-result.css";

const Preview = memo(MarkdownPreview);

export function MarkdownResult({ content }: { content: string }) {
  const [view, setView] = useState<"preview" | "source">("preview");
  return <div className="md-result" data-testid="result-page-content">
    <div className="md-view-toolbar">
      <div className="md-view-switch" role="group" aria-label="Markdown display">
        <button type="button" aria-pressed={view === "preview"} onClick={() => setView("preview")}>Preview</button>
        <button type="button" aria-pressed={view === "source"} onClick={() => setView("source")}>Source</button>
      </div>
    </div>
    {view === "preview" ? <Preview content={content} /> : <pre className="md-source">{content}</pre>}
  </div>;
}
