"use client";

import { useState } from "react";
import type { ExtractionValue } from "../lib/extraction-api";

/** Lazy expandable data: large repeating sections do not mount all rows at once. */
export function JsonDataTree({ value }: { value: Record<string, ExtractionValue> }) {
  return <div className="ex-data-tree" aria-label="Extracted JSON data">{Object.entries(value).map(([name, item]) => <DataNode key={name} name={name} value={item} depth={0} />)}</div>;
}
function DataNode({ name, value, depth }: { name: string; value: ExtractionValue; depth: number }) {
  const [open, setOpen] = useState(depth === 0);
  const [limit, setLimit] = useState(40);
  if (value === null || typeof value !== "object") return <div className="ex-data-leaf"><strong>{name}:</strong><span className={value === null ? "ex-data-null" : undefined}>{value === null ? "null · no supported value" : typeof value === "string" ? JSON.stringify(value) : String(value)}</span></div>;
  const array = Array.isArray(value), entries = Object.entries(value);
  return <details className="ex-data-node" open={open} onToggle={(event) => setOpen(event.currentTarget.open)}><summary>{name}<small>{entries.length} {array ? "records" : "fields"}{entries.length === 0 ? " · empty" : ""}</small></summary>
    {open && <div className="ex-data-children">{entries.slice(0, limit).map(([key, item]) => <DataNode key={key} name={array ? `Record ${Number(key) + 1}` : key} value={item} depth={depth + 1} />)}
      {entries.length > limit && <button className="ex-data-paging" onClick={() => setLimit((previous) => previous + 40)}>Show more ({entries.length - limit} remaining)</button>}</div>}
  </details>;
}
