"use client";

import Link from "next/link";
import { ArrowLeft, ArrowRight, FileText, Layers3, Loader2, RefreshCw, ScanText } from "lucide-react";
import { useEffect, useState, useSyncExternalStore } from "react";
import { authActions, consumeSignInIssue, getPublicAuthState, signInIssueFromSearch } from "../lib/public-auth";
import type { PublicAuthState, SignInIssue } from "../lib/public-auth";
import { AuthActionLinks } from "./auth-entry";
import { PublicBrand } from "./public-brand";
import "./public-pages.css";

const subscribeClientReady = () => () => {};
const clientSnapshot = () => true;
const serverSnapshot = () => false;

export function AuthScreen({ mode = "sign-in", embedded = false }: { mode?: "sign-in" | "sign-up"; embedded?: boolean }) {
  const [state, setState] = useState<PublicAuthState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  // Capture only fixed display text before clearing the URL; hydration starts with no notice.
  const [callbackIssue, setSignInIssue] = useState<SignInIssue | null>(() =>
    mode === "sign-in" && !embedded && typeof window !== "undefined" && /^\/sign-in\/?$/.test(window.location.pathname)
      ? signInIssueFromSearch(window.location.search) : null);
  const clientReady = useSyncExternalStore(subscribeClientReady, clientSnapshot, serverSnapshot);
  const signInIssue = clientReady && mode === "sign-in" && !embedded ? callbackIssue : null;
  useEffect(() => {
    if (mode !== "sign-in" || embedded) return;
    consumeSignInIssue(window.location, window.history);
  }, [mode, embedded]);
  useEffect(() => {
    const controller = new AbortController();
    void getPublicAuthState(controller.signal).then((value) => {
      if (!controller.signal.aborted) { setState(value); setError(null); }
    }).catch((failure) => {
      if (!controller.signal.aborted) { setState(null); setError(failure instanceof Error ? failure.message : "Sign-in options could not be loaded."); }
    });
    return () => controller.abort();
  }, [attempt]);
  const signup = mode === "sign-up";
  return <main className={`tbp-public tbp-auth-screen${embedded ? " tbp-auth-embedded" : ""}`}>
    <header className="tbp-auth-header"><PublicBrand /><Link href="/" className="tbp-text-link"><ArrowLeft size={15} />Back to home</Link></header>
    <div className="tbp-auth-layout"><aside className="tbp-auth-story" aria-labelledby="tbp-auth-story-title"><span className="tbp-eyebrow">A little structure goes a long way</span><h2 id="tbp-auth-story-title">Your documents.<br />A clearer picture.</h2><p>One place to shape, review, and return to the information that matters.</p><div className="tbp-auth-illustration" aria-hidden="true"><div className="tbp-auth-sheet"><FileText size={27} strokeWidth={1.4} /><i /><i /><i /><span /></div><div className="tbp-auth-data"><span><ScanText size={15} />Your fields</span><div><i />Invoice number</div><div><i />Date</div><div><i />Total amount</div></div></div><div className="tbp-auth-story-note"><Layers3 size={17} /><span>Original documents. Reusable templates.<br />Results you can come back to.</span></div></aside>
      <section className="tbp-auth-card" aria-labelledby="tbp-auth-heading"><span className="tbp-eyebrow">{signup ? "Start your workspace" : "Welcome back"}</span><h1 id="tbp-auth-heading">{signup ? "Create your account" : "Sign in to TaffyBop"}</h1><p className="tbp-auth-intro">{signup ? "Keep your documents, templates, and saved results together." : "Pick up where you left off in your document workspace."}</p>
        {signInIssue && <div className="tbp-auth-notice tbp-auth-issue" role="alert" aria-labelledby="tbp-auth-issue-title"><h2 id="tbp-auth-issue-title">{signInIssue.title}</h2><p>{signInIssue.message}</p><button className="tbp-text-link" type="button" onClick={() => setSignInIssue(null)}>Dismiss message</button></div>}
        {error ? <div className="tbp-auth-notice" role="alert"><p>{error}</p><button className="tbp-text-link" onClick={() => { setError(null); setAttempt((value) => value + 1); }}><RefreshCw size={15} />Try again</button></div>
          : !state ? <div className="tbp-auth-loading" role="status"><Loader2 size={18} className="tbp-spinner" />Checking your sign-in options…</div>
          : state.session === "signed-in" && !signInIssue ? <div className="tbp-auth-ready"><p>You’re already signed in.</p><Link href="/documents" className="tbp-button">Continue to your workspace<ArrowRight size={17} /></Link></div>
          : <>{state.session === "signed-in" && <div className="tbp-auth-notice" role="status"><p>Your previous workspace session is still active.</p><Link href="/documents" className="tbp-text-link">Continue with your previous session<ArrowRight size={15} /></Link></div>}{state.sessionError && <p className="tbp-auth-notice" role="status">{state.sessionError}</p>}<AuthActionLinks config={state.config} intent={mode} presentation="page" />
            {state.config.email_verification_required && signup && !state.config.signup_disabled_reason && <p className="tbp-auth-footnote">Verify your email before opening your workspace.</p>}</>}
        <div className="tbp-auth-switch">{signup ? "Already have an account?" : "New to TaffyBop?"}<Link href={signup ? "/sign-in" : "/sign-up"}>{signup ? "Sign in" : "Create an account"}<ArrowRight size={13} /></Link></div>
        <p className="tbp-auth-privacy">{state && state.session !== "signed-in" && authActions(state.config, mode).length > 0 && "Your sign-in details are entered on the next screen. "}<Link href="/privacy">Privacy</Link></p>
      </section></div>
    <footer className="tbp-auth-footer">TaffyBop · Documents, made useful.</footer>
  </main>;
}
