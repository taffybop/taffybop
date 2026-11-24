import Link from "next/link";

export function PublicBrand() {
  return <Link href="/" className="tbp-brand" aria-label="TaffyBop home">
    <span className="tbp-brand-mark" aria-hidden="true"><svg width="27" height="27" viewBox="0 0 27 27" fill="none"><path d="M7 3.5h9.5a4 4 0 0 1 4 4V17a4 4 0 0 1-4 4H7a4 4 0 0 1-4-4V7.5a4 4 0 0 1 4-4Z" fill="currentColor" opacity=".3"/><path d="M11 7h9a4 4 0 0 1 4 4v9a4 4 0 0 1-4 4h-9a4 4 0 0 1-4-4v-9a4 4 0 0 1 4-4Z" fill="currentColor"/><path d="M12 12h7m-7 4h5" stroke="white" strokeWidth="1.7" strokeLinecap="round"/></svg></span>
    <span>taffybop</span>
  </Link>;
}
