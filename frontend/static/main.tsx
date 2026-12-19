import { lazy, Suspense, useSyncExternalStore } from "react";
import { createRoot } from "react-dom/client";
import Home from "../app/page";
import { AuthScreen } from "../app/auth-screen";
import { WorkspaceGate } from "../app/workspace-gate";
import { DocumentsWorkspace } from "../app/documents-workspace";
import PrivacyPage from "../app/privacy/page";
import Link from "./link";
import "../app/globals.css";

const ExtractionWorkspace = lazy(() => import("../app/extraction-workspace").then((module) => ({ default: module.ExtractionWorkspace })));
const AccountWorkspace = lazy(() => import("../app/account-workspace").then((module) => ({ default: module.AccountWorkspace })));
const KnowledgeStudio = lazy(() => import("../app/knowledge-studio").then((module) => ({ default: module.KnowledgeStudio })));
const LlamaParseWorkspace = lazy(() => import("../app/llamaparse-workspace").then((module) => ({ default: module.LlamaParseWorkspace })));

function subscribe(callback: () => void) {
  window.addEventListener("popstate", callback);
  return () => window.removeEventListener("popstate", callback);
}

function App() {
  const path = useSyncExternalStore(subscribe, () => window.location.pathname.replace(/\/+$/, "") || "/", () => "/");
  if (path === "/") return <Home />;
  if (path === "/sign-in" || path === "/sign-up") return <AuthScreen key={path} mode={path === "/sign-up" ? "sign-up" : "sign-in"} />;
  if (["/studio", "/documents", "/parse"].includes(path)) return <WorkspaceGate key={path}><DocumentsWorkspace /></WorkspaceGate>;
  if (["/extract", "/templates"].includes(path)) return <WorkspaceGate key={path}><Suspense fallback={<main role="status" style={{ padding: "70px 30px", color: "#365735", background: "#f5f6f1", minHeight: "100vh" }}>Opening your workspace…</main>}><ExtractionWorkspace view={path === "/templates" ? "templates" : "extract"} /></Suspense></WorkspaceGate>;
  if (["/account", "/usage"].includes(path)) return <WorkspaceGate key={path}><Suspense fallback={<main role="status" style={{ padding: "70px 30px" }}>Opening your account…</main>}><AccountWorkspace /></Suspense></WorkspaceGate>;
  if (path === "/legacy") return <WorkspaceGate key={path}><Suspense fallback={<main role="status" style={{ padding: "70px 30px" }}>Opening the parsing workspace…</main>}><LlamaParseWorkspace /></Suspense></WorkspaceGate>;
  if (path === "/knowledge") return <WorkspaceGate key={path}><Suspense fallback={<main role="status" style={{ padding: "70px 30px" }}>Opening the knowledge workspace…</main>}><KnowledgeStudio /></Suspense></WorkspaceGate>;
  if (path === "/privacy") return <PrivacyPage />;
  return <main className="kb-marketing" style={{ padding: "90px 24px", textAlign: "center", minHeight: "100vh" }}><h1>That page is not here.</h1><p>Head back to TaffyBop to prepare your documents.</p><Link href="/">Back to TaffyBop</Link></main>;
}

const root = document.getElementById("root");
if (!root) throw new Error("The application root is missing.");
createRoot(root).render(<App />);
