import type { Metadata } from "next";
import Link from "next/link";
import { SiteFooter, SiteHeader } from "./components/SiteChrome";

// The static export writes this route to 404.html, which Nginx serves for any
// address the site does not have. It is reached from arbitrary paths, so every
// link and asset on it must be root-relative. Next.js marks it noindex itself.
export const metadata: Metadata = {
  title: "Page not found",
  description: "This address does not match a page on the Veetbot website.",
};

export default function NotFound() {
  return (
    <main>
      <SiteHeader legal />
      <article className="legal shell">
        <header className="legal-hero">
          <p className="kicker">ERROR 404</p>
          <h1>Page not found</h1>
          <p className="legal-intro">
            This address doesn&apos;t match a page on the Veetbot website. The
            link may be out of date, or the address may have been mistyped.
          </p>
          <div className="hero-actions">
            <Link className="button button-primary" href="/">
              Back to the homepage
            </Link>
          </div>
        </header>
      </article>
      <SiteFooter />
    </main>
  );
}
