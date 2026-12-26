import type { Metadata } from "next";
import Link from "next/link";

export const metadata: Metadata = { title: "Page not found" };

export default function NotFound() {
  return (
    <main id="main-content" tabIndex={-1} className="page-main" aria-labelledby="not-found-heading">
      <h2 id="not-found-heading">
        <span>404</span> Page not found
      </h2>
      <p>There is no page or filing at this address. The link may be mistyped or out of date.</p>
      <p>
        <Link href="/">Go to the filings list</Link>
      </p>
    </main>
  );
}
