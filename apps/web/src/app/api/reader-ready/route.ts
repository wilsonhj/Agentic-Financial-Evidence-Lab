import { assertDeploymentMode } from "../../../lib/deployment-mode";

export const dynamic = "force-dynamic";

/** Check the service binding where Vercel injects it. This endpoint must stay
 * outside the Proxy matcher. It returns no data and makes no API request. */
export function GET(): Response {
  const headers = { "cache-control": "no-store" };
  try {
    if (assertDeploymentMode() === "reader-smoke") {
      return new Response(null, {
        status: 204,
        headers: { ...headers, "x-fel-reader-ready": "1" },
      });
    }
  } catch {
    // Never return credentials, URLs or the underlying configuration error.
  }
  return new Response(null, { status: 503, headers });
}
