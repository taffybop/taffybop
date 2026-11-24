"use client";

import { ArrowDown, ArrowUp, Braces, ChevronDown, ChevronRight, Copy, Plus, Rows3, Trash2, Type, Undo2 } from "lucide-react";
import { useId, useState } from "react";
import type { ExtractionSchema } from "../lib/extraction-api";
import {
  addSchemaField, builderLimitIssue, builderType, canAddKind, changeSchemaFieldType, childSchema,
  duplicateSchemaField, moveSchemaField, removeSchemaField, renameSchemaField, replaceSchemaField,
  schemaStats, setSchemaRequired, typeChangeWarnings,
} from "../lib/schema-builder";
import type { BuilderKind, BuilderType } from "../lib/schema-builder";

const errorMessage = (failure: unknown) => failure instanceof Error ? failure.message : "This change could not be applied.";
const kinds: { kind: BuilderKind; label: string; help: string; icon: typeof Type }[] = [
  { kind: "field", label: "Add field", help: "One value, like invoice_number", icon: Type },
  { kind: "section", label: "Add section", help: "One group of details, like supplier", icon: Braces },
  { kind: "repeating", label: "Add repeating section", help: "Rows, like line_items or visits", icon: Rows3 },
];

function AddActions({ depth, remaining, onAdd }: { depth: number; remaining: number; onAdd: (kind: BuilderKind) => void }) {
  return <div className={`ex-builder-add-actions${depth ? " is-nested" : ""}`} aria-label={depth ? "Add to this section" : "Add to your template"}>
    {kinds.map(({ kind, label, help, icon: Icon }) => <button type="button" className="ex-builder-add" key={kind}
      disabled={!canAddKind(kind, depth, remaining)} title={canAddKind(kind, depth, remaining) ? help : "The field count or nesting limit has been reached."}
      onClick={() => onAdd(kind)}><Icon size={18} aria-hidden="true" /><span><strong>{label}</strong><small>{help}</small></span><Plus size={14} aria-hidden="true" /></button>)}
  </div>;
}

interface FieldsProps {
  value: ExtractionSchema;
  onChange: (value: ExtractionSchema) => void;
  onError: (message: string) => void;
  path: string;
  depth: number;
  remaining: number;
}

function SchemaFields({ value, onChange, onError, path, depth, remaining }: FieldsProps) {
  const fields = Object.entries(value.properties ?? {});
  return <div className="ex-schema-fields" data-depth={depth}>
    {!fields.length && <div className="ex-schema-empty">
      {depth ? <Braces size={24} aria-hidden="true" /> : <Type size={30} aria-hidden="true" />}
      <h3>{depth ? "Add the fields in this section" : "What would you like to extract?"}</h3>
      <p>{depth ? "Add at least one field. Its name becomes a key or column in your output." : "Start with a single value, group related details, or define a table of repeating rows."}</p>
    </div>}
    {fields.map(([name, field], index) => <SchemaNode key={name} name={name} field={field} index={index} count={fields.length}
      parent={value} path={`${path}.${name}`} depth={depth} remaining={remaining} onChange={onChange} onError={onError} />)}
    <AddActions depth={depth} remaining={remaining} onAdd={(kind) => onChange(addSchemaField(value, kind))} />
    {depth === 0 && <p className="ex-schema-help">Names become output keys. Use letters, numbers and underscores; start with a letter or underscore.</p>}
  </div>;
}

function SchemaNode({ name, field, parent, index, count, path, depth, remaining, onChange, onError }: {
  name: string; field: ExtractionSchema; parent: ExtractionSchema; index: number; count: number;
  path: string; depth: number; remaining: number; onChange: (schema: ExtractionSchema) => void; onError: (message: string) => void;
}) {
  const [collapsed, setCollapsed] = useState(false);
  const [confirmation, setConfirmation] = useState<{ type: "remove" } | { type: "convert"; next: BuilderType } | null>(null);
  const [nameError, setNameError] = useState<string | null>(null);
  const bodyId = useId();
  const nested = childSchema(field), kind = field.type === "array" ? "repeating" : field.type === "object" ? "section" : "field";
  const label = kind === "repeating" ? "Repeating section" : kind === "section" ? "Section" : "Field";
  const children = nested ? Object.keys(nested.properties ?? {}).length : 0;
  const nestedTotal = nested ? schemaStats(nested).fields : 0;
  const Icon = kind === "repeating" ? Rows3 : kind === "section" ? Braces : Type;
  function update(next: ExtractionSchema) { onChange(replaceSchemaField(parent, name, next)); }
  function changeType(next: BuilderType) {
    if (typeChangeWarnings(field, next).length) setConfirmation({ type: "convert", next });
    else { setConfirmation(null); update(changeSchemaFieldType(field, next)); setCollapsed(false); }
  }
  function rename(input: HTMLInputElement) {
    try {
      if (input.value !== name) onChange(renameSchemaField(parent, name, input.value));
      // A parent size/depth guard may reject the draft without replacing this
      // keyed input. Keep its visible text authoritative until a rename renders.
      input.value = name;
      setNameError(null);
    } catch (failure) { const error = errorMessage(failure); setNameError(error); onError(error); input.value = name; }
  }
  return <section className="ex-schema-node" data-kind={kind} data-collapsed={collapsed} aria-label={`${label} ${name}`}>
    <div className="ex-schema-node-header">
      <span className="ex-schema-kind" title={label}><Icon size={18} aria-hidden="true" /><span>{label}</span></span>
      <label className="ex-field-name"><span>{label} name</span><input key={name} defaultValue={name} maxLength={64}
        aria-label={`Name of ${path}`} aria-invalid={!!nameError} onBlur={(event) => rename(event.currentTarget)}
        onKeyDown={(event) => { if (event.key === "Enter") { event.preventDefault(); event.currentTarget.blur(); } else if (event.key === "Escape") { event.currentTarget.value = name; event.currentTarget.blur(); } }} /></label>
      <label className="ex-field-type"><span>Type</span><select value={builderType(field)} aria-label={`Type of ${path}`} onChange={(event) => changeType(event.target.value as BuilderType)}>
        <option value="string">Text</option><option value="number">Number</option><option value="integer">Whole number</option><option value="boolean">Yes / no</option><option value="date">Date</option>
        <option value="object" disabled={depth + 2 > 5}>Section</option><option value="array" disabled={depth + 3 > 5}>Repeating section</option>
      </select></label>
      <div className="ex-schema-actions" aria-label={`Actions for ${path}`}>
        <button type="button" className="ex-icon" title="Move up" aria-label={`Move ${path} up`} disabled={index === 0} onClick={() => onChange(moveSchemaField(parent, name, -1))}><ArrowUp size={15} /></button>
        <button type="button" className="ex-icon" title="Move down" aria-label={`Move ${path} down`} disabled={index === count - 1} onClick={() => onChange(moveSchemaField(parent, name, 1))}><ArrowDown size={15} /></button>
        <button type="button" className="ex-icon" title="Duplicate" aria-label={`Duplicate ${path}`} disabled={remaining < 1 + schemaStats(field).fields} onClick={() => onChange(duplicateSchemaField(parent, name))}><Copy size={15} /></button>
        <button type="button" className="ex-icon ex-delete-field" title="Remove" aria-label={`Remove ${path}`} onClick={() => nestedTotal ? setConfirmation({ type: "remove" }) : onChange(removeSchemaField(parent, name))}><Trash2 size={15} /></button>
        {nested && <button type="button" className="ex-icon" title={collapsed ? "Expand section" : "Collapse section"} aria-label={`${collapsed ? "Expand" : "Collapse"} ${path}`} aria-expanded={!collapsed} aria-controls={bodyId} onClick={() => setCollapsed((value) => !value)}>{collapsed ? <ChevronRight size={17} /> : <ChevronDown size={17} />}</button>}
      </div>
    </div>
    {nameError && <p className="ex-schema-inline-error" role="alert">{nameError}</p>}
    {nested && <p className="ex-schema-group-summary">{children} {kind === "repeating" ? children === 1 ? "column" : "columns" : children === 1 ? "field" : "fields"}{kind === "repeating" ? ` per row · up to ${field.maxItems ?? 100} rows` : " · one group of values"}{parent.required?.includes(name) ? " · required" : ""}</p>}
    {confirmation && <div className="ex-schema-confirm" role="alertdialog" aria-label={confirmation.type === "remove" ? `Remove ${name}` : `Change ${name} type`}>
      <strong>{confirmation.type === "remove" ? `Remove this section and its ${nestedTotal} ${nestedTotal === 1 ? "field" : "fields"}?` : "Change this field type?"}</strong>
      <p>{confirmation.type === "remove" ? "This changes the current draft. Your saved versions remain unchanged." : typeChangeWarnings(field, confirmation.next).join(" ")}</p>
      <div><button type="button" className="ex-secondary" onClick={() => setConfirmation(null)}>Keep current</button><button type="button" className="ex-secondary ex-schema-confirm-action" onClick={() => {
        if (confirmation.type === "remove") onChange(removeSchemaField(parent, name));
        else { update(changeSchemaFieldType(field, confirmation.next)); setCollapsed(false); }
        setConfirmation(null);
      }}>{confirmation.type === "remove" ? "Remove section" : "Change type"}</button></div>
    </div>}
    <div id={bodyId} className="ex-schema-node-body" hidden={!!nested && collapsed}>
      <label className="ex-description"><span>{nested ? "Extraction instructions" : "What should we find?"} <small>optional</small></span><textarea value={field.description ?? ""} maxLength={1000} rows={2}
        placeholder={kind === "repeating" ? "Describe which rows to include and how to identify them." : kind === "section" ? "Describe this group of details and where to find it." : "Describe this value and where to find it."}
        aria-label={`Description of ${path}`} onChange={(event) => update({ ...field, description: event.target.value })} /></label>
      <div className="ex-field-options"><label className="ex-checkbox"><input type="checkbox" checked={parent.required?.includes(name) ?? false} onChange={(event) => onChange(setSchemaRequired(parent, name, event.target.checked))} />Required for review</label>
        {field.type === "array" && <label className="ex-row-limit">Maximum rows <input type="number" min={1} max={100} value={field.maxItems ?? 100} aria-label={`Maximum rows for ${path}`} onChange={(event) => {
          const next = Number(event.target.value); if (Number.isSafeInteger(next) && next >= 1 && next <= 100) update({ ...field, maxItems: next });
        }} /></label>}
        {field.type === "string" && field.maxLength !== undefined && <span className="ex-schema-help">Text limit: {field.maxLength.toLocaleString()} characters · editable in JSON</span>}
      </div>
      {nested && <div className="ex-schema-children"><div className="ex-schema-children-heading"><Icon size={14} aria-hidden="true" /><strong>{kind === "repeating" ? "Columns in each row" : "Fields in this section"}</strong></div>
        <SchemaFields value={nested} path={path} depth={depth + (field.type === "array" ? 2 : 1)} remaining={remaining} onError={onError}
          onChange={(next) => update(field.type === "array" ? { ...field, items: next } : next)} />
      </div>}
    </div>
  </section>;
}

export function SchemaBuilder({ value, onChange, onError }: { value: ExtractionSchema; onChange: (value: ExtractionSchema) => void; onError: (message: string) => void }) {
  const [undo, setUndo] = useState<{ before: ExtractionSchema; after: string } | null>(null);
  const [notice, setNotice] = useState("");
  const stats = schemaStats(value);
  const canUndo = undo !== null && undo.after === JSON.stringify(value);
  function commit(next: ExtractionSchema) {
    const issue = builderLimitIssue(next);
    if (issue) { onError(issue); return; }
    if (JSON.stringify(next) === JSON.stringify(value)) return;
    setUndo({ before: value, after: JSON.stringify(next) }); setNotice(""); onChange(next);
  }
  return <div className="ex-schema-builder">
    <div className="ex-builder-summary"><p><strong>{stats.fields}</strong> of 100 fields{stats.sections ? ` · ${stats.sections} ${stats.sections === 1 ? "section" : "sections"}` : ""}{stats.repeating ? ` · ${stats.repeating} repeating ${stats.repeating === 1 ? "section" : "sections"}` : ""}</p>
      <button type="button" className="ex-builder-undo ex-text" disabled={!canUndo} onClick={() => { if (canUndo && undo) { onChange(undo.before); setUndo(null); setNotice("Last builder change undone."); } }}><Undo2 size={14} />Undo last change</button></div>
    <SchemaFields value={value} onChange={commit} onError={onError} path="fields" depth={0} remaining={100 - stats.fields} />
    <span className="ex-sr-only" role="status">{notice}</span>
  </div>;
}
