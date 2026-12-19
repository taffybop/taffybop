"use client";

import Link from "next/link";
import { ArrowDown, ArrowRight, Braces, Check, ChevronRight, FileText, Layers3, ListChecks, PanelLeft, Table2 } from "lucide-react";
import { useEffect, useState } from "react";
import { getPublicAuthState } from "../lib/public-auth";
import { PublicBrand } from "./public-brand";
import "./public-pages.css";

function DocumentPreview() {
  return <figure className="tbp-product-preview" aria-labelledby="tbp-preview-caption">
    <div className="tbp-preview-top"><div className="tbp-window-dots" aria-hidden="true"><i /><i /><i /></div><span>Document workspace</span><PanelLeft size={14} aria-hidden="true" /></div>
    <div className="tbp-preview-body">
      <div className="tbp-preview-file"><span className="tbp-file-icon"><FileText size={17} /></span><div><strong>sample-invoice.pdf</strong><span>Example document · 1 page</span></div><span className="tbp-mini-tag">PDF</span></div>
      <div className="tbp-preview-columns">
        <div className="tbp-paper"><div className="tbp-paper-brand"><span aria-hidden="true">N</span>NORTHLINE STUDIO</div><h3>Invoice</h3><div className="tbp-paper-meta"><span>INVOICE NO.</span><strong>INV–014</strong></div><div className="tbp-paper-lines" aria-hidden="true"><i /><i /><i /></div><div className="tbp-paper-row"><span>Description</span><span>Amount</span></div><div className="tbp-paper-row"><span>Design services</span><span>208.00</span></div><div className="tbp-paper-highlight"><span>Total</span><strong>208.00</strong></div><div className="tbp-paper-foot" aria-hidden="true"><i /><i /></div><span className="tbp-paper-page">1 / 1</span></div>
        <div className="tbp-preview-fields"><div className="tbp-preview-tabs"><strong>Fields</strong><span>JSON</span></div><div className="tbp-example-field"><span className="tbp-example-field-label">invoice_number <span>Text</span></span><div>INV–014</div></div><div className="tbp-example-field"><span className="tbp-example-field-label">vendor_name <span>Text</span></span><div>Northline Studio</div></div><div className="tbp-example-field tbp-example-field-active"><span className="tbp-example-field-label">total_amount <span>Number</span></span><div>208.00</div><span className="tbp-source-link"><FileText size={11} /> Source · page 1</span></div><div className="tbp-preview-export"><Table2 size={13} /> JSON & CSV exports<ArrowRight size={13} /></div></div>
      </div>
    </div>
    <figcaption id="tbp-preview-caption">Illustrative preview · example data</figcaption>
  </figure>;
}

export default function Home() {
  const [signedIn, setSignedIn] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    void getPublicAuthState(controller.signal).then((state) => {
      if (!controller.signal.aborted) setSignedIn(state.session === "signed-in");
    }).catch(() => { /* Public navigation stays available when account checks fail. */ });
    return () => controller.abort();
  }, []);
  const entry = signedIn ? "/documents" : "/sign-up";
  return <div className="tbp-public">
    <a href="#main-content" className="tbp-skip">Skip to content</a>
    <header className="tbp-site-header"><div className="tbp-header-inner"><PublicBrand /><nav aria-label="Main navigation"><a className="tbp-nav-guide" href="#workflow">How it works</a>{signedIn ? <Link className="tbp-button tbp-button-small" href="/documents">Open workspace<ArrowRight size={15} /></Link> : <><Link className="tbp-sign-in-link" href="/sign-in">Sign in</Link><Link className="tbp-button tbp-button-small" href="/sign-up">Create account<ArrowRight size={15} /></Link></>}</nav></div></header>
    <main id="main-content">
      <section className="tbp-hero">
        <div className="tbp-hero-copy"><span className="tbp-eyebrow"><span aria-hidden="true" />A clearer way to work with documents</span><h1>Less searching.<br /><span>More understanding.</span></h1><p>Turn the information in your documents into structured data. Choose your fields, review them beside the source, and take the results with you.</p><div className="tbp-hero-actions"><Link className="tbp-button" href={entry}>{signedIn ? "Open your workspace" : "Get started"}<ArrowRight size={17} /></Link><a className="tbp-text-link" href="#workflow">See how it works<ArrowDown size={15} /></a></div><div className="tbp-hero-notes"><span><FileText size={14} />Keep the original</span><span><ListChecks size={14} />Review the details</span><span><Braces size={14} />Export your data</span></div></div>
        <div className="tbp-hero-visual"><div className="tbp-visual-backdrop" aria-hidden="true" /><DocumentPreview /><div className="tbp-visual-note"><span><Check size={15} /></span>Your source stays in view.</div></div>
      </section>
      <section className="tbp-workflow" id="workflow" aria-labelledby="tbp-workflow-title"><div className="tbp-section-heading"><span className="tbp-eyebrow">From file to useful information</span><h2 id="tbp-workflow-title">A simple flow. Room for the details.</h2><p>Keep your documents, extraction templates, and reviewed results together.</p></div><div className="tbp-workflow-grid">
        <article><div className="tbp-step-heading"><span className="tbp-step-icon"><FileText size={23} strokeWidth={1.5} /></span><span className="tbp-step-number">01</span></div><h3>Bring your document</h3><p>Upload a file and inspect its saved pages. Keep the original close as you work.</p></article>
        <article><div className="tbp-step-heading"><span className="tbp-step-icon"><Layers3 size={23} strokeWidth={1.5} /></span><span className="tbp-step-number">02</span></div><h3>Choose what matters</h3><p>Define the fields you need with a reusable template, then choose an available extraction model.</p></article>
        <article><div className="tbp-step-heading"><span className="tbp-step-icon"><ListChecks size={23} strokeWidth={1.5} /></span><span className="tbp-step-number">03</span></div><h3>Review, then take it further</h3><p>Compare values with their source, save a review, and download the original or reviewed data.</p></article>
      </div></section>
      <section className="tbp-bottom-cta"><div><span className="tbp-eyebrow">Your next document starts here</span><h2>Make the important details easier to find.</h2></div><Link className="tbp-button" href={entry}>{signedIn ? "Back to your workspace" : "Create your account"}<ChevronRight size={17} /></Link></section>
    </main>
    <footer className="tbp-site-footer"><PublicBrand /><p>Documents, made useful.</p><div><Link href="/privacy">Privacy</Link><Link href={signedIn ? "/documents" : "/sign-in"}>{signedIn ? "Workspace" : "Sign in"}</Link></div></footer>
  </div>;
}
