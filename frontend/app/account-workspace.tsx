"use client";

import { ArrowLeft, Check, Copy, KeyRound, Loader2, LogOut, Plus, RefreshCw, ShieldCheck, Trash2 } from "lucide-react";
import Link from "next/link";
import { useEffect, useState } from "react";
import { AccountError, createApiKey, getAccount, getCustomerUsage, listApiKeys, revokeApiKey, signOut } from "../lib/account-api";
import type { Account, ApiKey, CustomerUsage, NewKey } from "../lib/account-api";
import { AuthEntry } from "./auth-entry";
import "./account-workspace.css";

const message = (failure: unknown) => failure instanceof Error ? failure.message : "The request could not be completed.";
const number = (value: string) => Number(value).toLocaleString(undefined, { maximumFractionDigits: 6 });
const date = (value: string) => new Date(value).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });

export function AccountWorkspace() {
  const [account, setAccount] = useState<Account | null>(null);
  const [usage, setUsage] = useState<CustomerUsage | null>(null);
  const [keys, setKeys] = useState<ApiKey[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [needsSignIn, setNeedsSignIn] = useState(false);
  const [busy, setBusy] = useState(true);
  const [action, setAction] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const [name, setName] = useState("");
  const [write, setWrite] = useState(false);
  const [days, setDays] = useState(30);
  const [newKey, setNewKey] = useState<NewKey | null>(null);
  const [copied, setCopied] = useState(false);
  const [observedAt] = useState(() => Date.now());

  useEffect(() => {
    const controller = new AbortController();
    void Promise.all([getAccount(controller.signal), getCustomerUsage(controller.signal)])
      .then(async ([identity, balance]) => {
        const listing = identity.identity_mode === "oidc" ? await listApiKeys(controller.signal) : [];
        if (!controller.signal.aborted) { setAccount(identity); setUsage(balance); setKeys(listing); setError(null); setNeedsSignIn(false); }
      }).catch((failure) => { if (!controller.signal.aborted) {
        const unauthenticated = failure instanceof AccountError && failure.status === 401;
        setError(message(failure)); setNeedsSignIn(unauthenticated);
        if (unauthenticated) { setAccount(null); setUsage(null); setKeys([]); setNewKey(null); }
      } })
      .finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [reload]);

  async function create() {
    if (!name.trim() || action) return;
    setAction("create"); setError(null); setNewKey(null); setCopied(false);
    try { setNewKey(await createApiKey(name.trim(), write ? ["read", "write"] : ["read"], days)); setName(""); setReload((v) => v + 1); }
    catch (failure) { setError(message(failure)); } finally { setAction(null); }
  }
  async function revoke(key: ApiKey) {
    if (action) return; setAction(key.id); setError(null);
    try { await revokeApiKey(key.id); if (newKey?.id === key.id) setNewKey(null); setReload((v) => v + 1); }
    catch (failure) { setError(message(failure)); } finally { setAction(null); }
  }
  async function logout() {
    setAction("logout"); setError(null);
    try { await signOut(); setNewKey(null); window.location.assign("/documents"); }
    catch (failure) { setError(message(failure)); setAction(null); }
  }
  async function copy() {
    if (!newKey) return;
    try { await navigator.clipboard.writeText(newKey.token); setCopied(true); }
    catch { setError("Copy the displayed key manually; clipboard access is unavailable."); }
  }
  const consumed = usage ? Number(usage.charged) + Number(usage.reserved) : 0;
  const percent = usage && Number(usage.granted) > 0 ? Math.min(100, consumed / Number(usage.granted) * 100) : 0;
  const connectedProviders = usage?.access_mode === "connected_providers";

  return <main className="account-shell">
    <header className="account-nav"><Link href="/documents" className="account-brand">taffybop<span>workspace</span></Link>
      <nav aria-label="Workspace"><Link href="/documents">Documents</Link><Link href="/extract">Extract</Link><Link href="/templates">Templates</Link><Link href="/account" aria-current="page">Account</Link></nav></header>
    <div className="account-content"><Link className="account-back" href="/documents"><ArrowLeft size={15} /> Back to documents</Link>
      <div className="account-heading"><div><span className="account-eyebrow">YOUR WORKSPACE</span><h1>Usage & account</h1><p>Keep track of your processing and manage access to your documents.</p></div>
        <button className="account-button" disabled={busy || Boolean(action)} onClick={() => { setBusy(true); setReload((v) => v + 1); }}><RefreshCw size={16} /> Refresh</button></div>
      {error && <div className="account-error" role="alert">{error}{needsSignIn && <a href="/auth/login">Sign in to your workspace</a>}</div>}
      <AuthEntry signedIn={account?.identity_mode === "oidc"} />
      {busy && !account ? <div className="account-loading"><Loader2 size={23} className="account-spinner" /> Loading your account…</div> : account ? <>
        <section className="account-card" aria-labelledby="usage-heading"><div className="account-section-title"><div><h2 id="usage-heading">{connectedProviders ? "Processing activity" : "Customer credits"}</h2><p>{connectedProviders ? "Processing uses the available balance with your connected providers." : "Your TaffyBop allowance, shared by workspace and API requests."}</p></div>{!connectedProviders && usage?.plan && <span className="account-badge">{usage.plan.plan_id} · v{usage.plan.version}</span>}</div>
          {connectedProviders && usage ? <div className="account-stats"><div><span>Processing units used</span><strong>{number(usage.charged)}</strong></div><div><span>Pending jobs</span><strong>{usage.pending_jobs}</strong></div></div> : usage?.configured ? <><div className="account-balance"><strong>{number(usage.available)}</strong><span>of {number(usage.granted)} credits available</span></div>
            <div className="account-meter" role="meter" aria-label="Allowance used or reserved" aria-valuenow={percent} aria-valuemin={0} aria-valuemax={100}><span style={{ width: `${percent}%` }} /></div>
            <div className="account-stats"><div><span>Used</span><strong>{number(usage.charged)}</strong></div><div><span>Reserved this period</span><strong>{number(usage.reserved)}</strong></div><div><span>Pending jobs</span><strong>{usage.pending_jobs}</strong></div><div><span>Resets</span><strong>{usage.period_end ? date(usage.period_end) : "Does not renew"}</strong></div></div>
            {Number(usage.outstanding_reserved) > Number(usage.reserved) && <p className="account-note">{number(usage.outstanding_reserved)} credits remain reserved across all periods while outstanding jobs are resolved.</p>}
          </> : <div className="account-empty"><ShieldCheck size={25} /><h3>No allowance assigned yet</h3><p>Your documents and templates remain available. An allowance must be assigned before processing can start.</p></div>}
        </section>
        {usage?.resources && <section className="account-card" aria-labelledby="storage-heading"><div className="account-section-title"><div><h2 id="storage-heading">Storage & retention</h2><p>Original files and saved results count toward your storage allowance.</p></div></div><div className="account-stats"><div><span>Storage used</span><strong>{(usage.resources.storage_bytes / 1024 / 1024).toLocaleString(undefined, { maximumFractionDigits: 2 })} MiB</strong></div><div><span>Storage allowance</span><strong>{usage.resources.policy ? `${(usage.resources.policy.max_storage_bytes / 1024 / 1024).toLocaleString()} MiB` : "Not assigned"}</strong></div><div><span>Saved templates</span><strong>{usage.resources.templates}{usage.resources.policy ? ` / ${usage.resources.policy.max_templates}` : ""}</strong></div><div><span>Document retention</span><strong>{usage.resources.policy ? `${usage.resources.policy.retention_days} days` : "Not assigned"}</strong></div></div><p className="account-note">Deleted and expired files become unavailable immediately. Storage is released after cleanup completes.</p></section>}
        <section className="account-card" aria-labelledby="keys-heading"><div className="account-section-title"><div><h2 id="keys-heading"><KeyRound size={19} /> API keys</h2><p>Connect your own applications with scoped, revocable access.</p></div></div>
          {account?.identity_mode !== "oidc" ? <div className="account-empty"><p>API key management becomes available after account sign-in is configured.</p></div> : <>
            <form className="account-key-form" onSubmit={(event) => { event.preventDefault(); void create(); }}><label>Key name<input value={name} onChange={(event) => setName(event.target.value)} maxLength={80} placeholder="My integration" required /></label>
              <label>Expires in<select value={days} onChange={(event) => setDays(Number(event.target.value))}><option value={7}>7 days</option><option value={30}>30 days</option><option value={90}>90 days</option><option value={365}>1 year</option></select></label>
              <label className="account-checkbox"><input type="checkbox" checked={write} onChange={(event) => setWrite(event.target.checked)} /> Allow uploads and changes</label><button className="account-button primary" type="submit" disabled={Boolean(action) || !name.trim()}><Plus size={16} /> Create key</button></form>
            {newKey && <div className="account-new-key"><strong>Save your key now</strong><p>This is the only time its full value is shown.</p><div><code>{newKey.token}</code><button className="account-button" onClick={() => void copy()}>{copied ? <Check size={16} /> : <Copy size={16} />}{copied ? "Copied" : "Copy"}</button></div><button className="account-dismiss" onClick={() => setNewKey(null)}>I saved it — hide key</button></div>}
            {keys.length ? <div className="account-key-list">{keys.map((key) => { const inactive = Boolean(key.revoked_at) || Date.parse(key.expires_at) <= observedAt; return <article key={key.id}><div><strong>{key.name}</strong><p><code>{key.prefix}…</code><span>{key.scopes.join(" + ")}</span></p></div><div className="account-key-end"><span>{key.revoked_at ? "Revoked" : inactive ? "Expired" : `Expires ${date(key.expires_at)}`}</span>{!inactive && <button className="account-button danger" disabled={Boolean(action)} onClick={() => void revoke(key)} aria-label={`Revoke ${key.name}`}><Trash2 size={15} /> Revoke</button>}</div></article>; })}</div> : <p className="account-note">No API keys yet. Create one when you are ready to connect an application.</p>}
          </>}
        </section>
        {account && <section className="account-card account-identity"><div><h2>Workspace identity</h2><p>{account.identity_mode === "oidc" ? "Signed in securely through your identity provider." : "Local development workspace"}</p>{account.profile && <>{account.profile.display_name && <p>{account.profile.display_name}</p>}<p>{account.profile.email} · Verified email</p></>}<code>{account.owner_id}</code></div>{account.identity_mode === "oidc" && <button className="account-button" disabled={Boolean(action)} onClick={() => void logout()}><LogOut size={16} /> Sign out</button>}</section>}
      </> : null}
      <footer className="account-footer">Your original documents and saved revisions stay under your account.</footer>
    </div>
  </main>;
}
