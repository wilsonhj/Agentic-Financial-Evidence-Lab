/** Temporary deployment probe for issue #428 binding verification. */
export function GET(): Response {
  const raw = process.env.FEL_API_SERVICE_URL;
  let protocol: string | null = null;
  let hostnameShape: string | null = null;
  if (raw) {
    try {
      const url = new URL(raw);
      protocol = url.protocol;
      hostnameShape = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname)
        ? "loopback"
        : url.hostname.includes(".")
          ? "dotted"
          : "single-label";
    } catch {
      protocol = "invalid";
    }
  }
  return Response.json({
    serviceUrlPresent: Boolean(raw),
    serviceUrlProtocol: protocol,
    serviceUrlHostnameShape: hostnameShape,
    vercel: process.env.VERCEL === "1",
    nodeEnv: process.env.NODE_ENV ?? null,
  });
}
