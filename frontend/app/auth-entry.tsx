"use client";

import { useEffect, useState } from "react";
import { Loader2, LogIn, Mail, RefreshCw, UserPlus } from "lucide-react";
import { getAuthConfig } from "../lib/account-api";
import type { AuthConfig } from "../lib/account-api";
import { authActions, authUnavailableReason } from "../lib/public-auth";
import type { AuthIntent } from "../lib/public-auth";

export function AuthActionLinks({ config, intent = "all", presentation = "embedded" }: {
  config: AuthConfig; intent?: AuthIntent; presentation?: "embedded" | "page";
}) {
  const unavailable = authUnavailableReason(config, intent);
  if (unavailable) return <p className={presentation === "page" ? "tbp-auth-notice" : "account-note"} role="status">{unavailable}</p>;
  const actions = authActions(config, intent);
  return <div className={presentation === "page" ? "tbp-auth-actions" : "account-key-form"}>
    {actions.map((action) => <a key={action.kind} className={presentation === "page" ? `tbp-auth-method tbp-auth-method-${action.kind}` : `account-button${action.kind === "google" || action.kind === "generic" ? " primary" : ""}`} href={action.href}>
      {action.kind === "google" ? <span className="tbp-google-mark" aria-hidden="true">G</span> : action.kind === "email" ? <Mail size={17} /> : action.kind === "signup" ? <UserPlus size={17} /> : <LogIn size={17} />}{action.label}
    </a>)}
  </div>;
}

/** Public account entry; every destination is advertised and validated by the server. */
export function AuthEntry({ signedIn = false }: { signedIn?: boolean }) {
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (signedIn) return;
    const controller = new AbortController();
    void getAuthConfig(controller.signal).then((value) => {
      if (!controller.signal.aborted) { setConfig(value); setError(null); }
    }).catch((failure) => {
      if (!controller.signal.aborted) { setConfig(null); setError(failure instanceof Error ? failure.message : "Sign-in options could not be loaded."); }
    });
    return () => controller.abort();
  }, [attempt, signedIn]);

  if (signedIn) return null;
  return <section className="account-card" aria-labelledby="account-entry-heading">
    <div className="account-section-title"><div><h2 id="account-entry-heading">Your TaffyBop account</h2><p>Sign in to keep your documents, templates and usage together.</p></div></div>
    {error ? <div className="account-error" role="alert">{error}<button className="account-button" onClick={() => { setError(null); setAttempt((value) => value + 1); }}><RefreshCw size={15} /> Check sign-in options</button></div>
      : !config ? <p className="account-note" role="status"><Loader2 size={15} className="account-spinner" /> Checking sign-in options…</p>
      : config.mode !== "oidc" ? <p className="account-note">{config.disabled_reason ?? (config.mode === "local_development" ? "This is a local development workspace. Google and email sign-in are not enabled here." : "Account sign-in is not configured for this workspace.")}</p>
      : <>
        <AuthActionLinks config={config} />
        {config.email_verification_required && <p className="account-note">Email verification is required to access your workspace.</p>}
      </>}
  </section>;
}
