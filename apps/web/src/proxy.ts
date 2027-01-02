import { NextResponse, type NextRequest } from "next/server";
import { assertDeploymentMode } from "./lib/deployment-mode";
import { checkRuntime } from "./lib/deployment-check";

export async function proxy(request: NextRequest): Promise<Response> {
  checkRuntime("proxy");
  const host = process.env.VERCEL_URL;
  if (host && /^[a-z0-9-]+\.vercel\.app$/.test(host) && request.nextUrl.origin === "https://" + host) {
    const response = await fetch("https://" + host + "/api/health", {
      method: "GET",
      headers: { cookie: request.headers.get("cookie") ?? "" },
      redirect: "manual",
      cache: "no-store",
      signal: AbortSignal.timeout(7000),
    }).catch(() => undefined);
    console.info("fel-ready-428", response?.status ?? 0, (await response?.text())?.includes("fel-web") === true);
  } else {
    console.info("fel-ready-428 no-deployment-host");
  }
  try {
    assertDeploymentMode();
    return NextResponse.next();
  } catch {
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
