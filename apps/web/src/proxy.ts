import { NextResponse, type NextRequest } from "next/server";
import { env } from "node:process";
import { assertProxyDeploymentMode } from "./lib/deployment-mode";

async function readerReady(request: NextRequest): Promise<boolean> {
  // Keep Vercel Authentication on the same origin. Build the destination only
  // from Vercel's own hosts, never from an incoming Host or forwarded header.
  const host = [env.VERCEL_URL, env.VERCEL_PROJECT_PRODUCTION_URL, env.VERCEL_BRANCH_URL].find(
    (value) =>
      value &&
      /^[a-z0-9-]+\.vercel\.app$/.test(value) &&
      request.nextUrl.origin === `https://${value}`,
  );
  if (!host) return false;
  const response = await fetch(`https://${host}/api/reader-ready`, {
    headers: { cookie: request.headers.get("cookie") ?? "" },
    redirect: "manual",
    cache: "no-store",
    signal: AbortSignal.timeout(7000),
  });
  return response.status === 204 && response.headers.get("x-fel-reader-ready") === "1";
}

export async function proxy(request: NextRequest): Promise<Response> {
  try {
    if (assertProxyDeploymentMode() === "ready" || (await readerReady(request))) {
      return NextResponse.next();
    }
  } catch {
    // Configuration and transport errors share a safe, uncached refusal.
  }
  const headers = { "cache-control": "no-store" };
  if (request.nextUrl.pathname.startsWith("/api/")) {
    return Response.json(
      {
        error: {
          code: "PUBLIC_AUTH_NOT_READY",
          message: "Service unavailable",
          request_id: "web-deployment",
        },
      },
      { status: 503, headers },
    );
  }
  return new Response("Service unavailable", { status: 503, headers });
}
export const config = {
  matcher: [
    "/",
    "/desk/:path*",
    "/reader/:path*",
    "/observatory/:path*",
    "/extractions/:path*",
    "/extraction-runs/:path*",
    "/approved-extractions/:path*",
    "/api/extraction/:path*",
  ],
};
