"use client";

import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import Link from "next/link";
import { Loader2, RefreshCw } from "lucide-react";
import { getWorkspaceAccess } from "../lib/workspace-access";
import type { WorkspaceAccess } from "../lib/workspace-access";
import { AuthScreen } from "./auth-screen";
import "./workspace-gate.css";

export function WorkspaceGate({ children }: { children: ReactNode }) {
  const [access, setAccess] = useState<WorkspaceAccess | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    void getWorkspaceAccess(controller.signal).then((value) => {
      if (!controller.signal.aborted) setAccess(value);
    }).catch((failure) => {
      if (!controller.signal.aborted) setError(failure instanceof Error ? failure.message : "Your workspace could not be opened.");
    });
    return () => controller.abort();
  }, [attempt]);
  if (access?.status === "ready") return children;
  if (access?.status === "signed-out") return <AuthScreen mode="sign-in" embedded />;
  return <main className="tbp-workspace-gate"><div>
    <Link href="/" className="tbp-gate-brand">TaffyBop</Link>
    {error ? <><h1>Let’s reconnect your workspace</h1><p role="alert">{error}</p><button onClick={() => { setError(null); setAttempt((value) => value + 1); }}><RefreshCw size={17} />Try again</button><Link href="/sign-in">Go to sign in</Link></>
      : <p role="status"><Loader2 size={20} className="tbp-gate-spinner" />Opening your workspace…</p>}
  </div></main>;
}
