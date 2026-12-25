import { createHash } from "node:crypto";
import { validateTelemetryBatch } from "../../../lib/telemetry-validation";

/**
 * Dedicated web-layer client telemetry ingest (issue #138). POST only.
 * Gated by `FEL_WEB_TELEMETRY=1`: the feature does not exist at all (404)
 * unless explicitly enabled, mirroring the fail-closed posture of the rest
 * of the app's runtime configuration. The raw request body is never echoed
 * back, on either the success or the failure path.
 */

export const MAX_TELEMETRY_BODY_BYTES = 64 * 1024;
const RATE_WINDOW_MS = 60_000;
const PER_CLIENT_LIMIT = 60;
const GLOBAL_LIMIT = 600;
const MAX_TRACKED_CLIENTS = 4096;

const clientHits = new Map<string, number[]>();
const globalHits: number[] = [];

class TelemetryBodyTooLarge extends Error {}

function enabled(): boolean {
  return process.env.FEL_WEB_TELEMETRY === "1";
}

function expectedOrigin(request: Request): string {
  const url = new URL(request.url);
  const forwarded = request.headers.get("x-forwarded-proto")?.split(",")[0]?.trim();
  const scheme = forwarded === "https" || forwarded === "http" ? `${forwarded}:` : url.protocol;
  return `${scheme}//${request.headers.get("host") ?? url.host}`;
}

function sameOriginAllowed(request: Request): boolean {
  const secFetchSite = request.headers.get("sec-fetch-site");
  if (secFetchSite !== null && secFetchSite !== "same-origin") {
    return false;
  }
  const origin = request.headers.get("origin");
  if (origin !== null && origin !== expectedOrigin(request)) {
    return false;
  }
  if (process.env.NODE_ENV === "production" && origin === null && secFetchSite !== "same-origin") {
    return false;
  }
  return true;
}

function clientKey(request: Request): string {
  const raw =
    request.headers.get("cf-connecting-ip")?.trim() ||
    request.headers.get("x-forwarded-for")?.split(",")[0]?.trim() ||
    request.headers.get("x-real-ip")?.trim() ||
    "local";
  return raw.length <= 64 ? raw.toLowerCase() : createHash("sha256").update(raw).digest("hex");
}

function prune(timestamps: number[], cutoff: number): void {
  while (timestamps.length > 0 && timestamps[0]! <= cutoff) {
    timestamps.shift();
  }
}

function checkRateLimit(key: string, now = Date.now()): number | null {
  const cutoff = now - RATE_WINDOW_MS;
  prune(globalHits, cutoff);
  if (globalHits.length >= GLOBAL_LIMIT) {
    return Math.max(1, Math.ceil((globalHits[0]! + RATE_WINDOW_MS - now) / 1000));
  }
  const existing = clientHits.get(key);
  if (existing) {
    prune(existing, cutoff);
    if (existing.length >= PER_CLIENT_LIMIT) {
      return Math.max(1, Math.ceil((existing[0]! + RATE_WINDOW_MS - now) / 1000));
    }
    clientHits.delete(key);
    existing.push(now);
    clientHits.set(key, existing);
    globalHits.push(now);
    return null;
  }
  if (clientHits.size >= MAX_TRACKED_CLIENTS) {
    for (const [k, list] of clientHits) {
      prune(list, cutoff);
      if (list.length === 0) clientHits.delete(k);
    }
    while (clientHits.size >= MAX_TRACKED_CLIENTS) {
      const oldest = clientHits.keys().next().value;
      if (oldest === undefined) break;
      clientHits.delete(oldest);
    }
  }
  clientHits.set(key, [now]);
  globalHits.push(now);
  return null;
}

export function _resetTelemetryRateLimitForTests(): void {
  clientHits.clear();
  globalHits.length = 0;
}

async function readBoundedText(
  stream: ReadableStream<Uint8Array> | null,
  maxBytes: number,
): Promise<string> {
  if (!stream) return "";
  const reader = stream.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let size = 0;
  let text = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return text + decoder.decode();
      size += value.byteLength;
      if (size > maxBytes) {
        throw new TelemetryBodyTooLarge();
      }
      text += decoder.decode(value, { stream: true });
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export async function POST(request: Request): Promise<Response> {
  if (!enabled()) {
    return new Response(null, { status: 404 });
  }

  if (!sameOriginAllowed(request)) {
    return new Response(null, { status: 403 });
  }

  const contentType = request.headers.get("content-type")?.split(";")[0]?.trim().toLowerCase();
  if (contentType !== "application/json") {
    return new Response(null, { status: 415 });
  }

  const contentLength = request.headers.get("content-length");
  if (contentLength !== null) {
    const declared = Number(contentLength);
    if (!Number.isFinite(declared) || declared < 0) {
      return new Response(null, { status: 400 });
    }
    if (declared > MAX_TELEMETRY_BODY_BYTES) {
      return new Response(null, { status: 413 });
    }
  }

  const retryAfter = checkRateLimit(clientKey(request));
  if (retryAfter !== null) {
    return new Response(null, {
      status: 429,
      headers: { "Retry-After": String(retryAfter), "Cache-Control": "no-store" },
    });
  }

  let body: unknown;
  try {
    const raw = await readBoundedText(request.body, MAX_TELEMETRY_BODY_BYTES);
    body = JSON.parse(raw);
  } catch (error) {
    if (error instanceof TelemetryBodyTooLarge) {
      return new Response(null, { status: 413 });
    }
    return new Response(null, { status: 400 });
  }

  const events = validateTelemetryBatch(body);
  if (events === null) {
    return new Response(null, { status: 400 });
  }

  for (const event of events) {
    console.log(
      JSON.stringify({
        level: "info",
        event: "web.telemetry",
        name: event.name,
        ms: event.ms ?? null,
        attrs: event.attrs ?? null,
      }),
    );
  }

  return new Response(null, { status: 204 });
}
