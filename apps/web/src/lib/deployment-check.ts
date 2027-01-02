import { env } from "node:process";
import { assertDeploymentMode } from "./deployment-mode";

// Temporary operator diagnostics for #428. Only emit a fixed set of categories
// to server logs. Never log env values, addresses, claims, or exception objects.
export function checkRuntime(site: "proxy" | "server") {
  const configured = env.FEL_API_BASE_URL?.trim();
  const bound = env.FEL_API_SERVICE_URL?.trim();
  const raw = configured || bound;
  let urlState = "absent";
  if (raw) {
    try {
      const u = new URL(raw);
      urlState = [
        u.protocol === "https:" ? "https" : "other",
        u.username || u.password ? "userinfo" : "clean",
        u.search ? "query" : "noquery",
        u.hash ? "fragment" : "nofragment",
      ].join("-");
    } catch {
      urlState = "malformed";
    }
  }
  function accepted(useTestOrigin: boolean) {
    try {
      // Offline validation only. No request uses this configuration.
      const config = useTestOrigin ? { ...env, FEL_API_BASE_URL: "https://example.invalid" } : env;
      return assertDeploymentMode(config) === "reader-smoke";
    } catch {
      return false;
    }
  }
  const flags = {
    mode: env.FEL_DEPLOYMENT_MODE === "reader-smoke",
    source: env.FEL_EVIDENCE_SOURCE === "http",
    auth: env.FEL_AUTH_MODE === "mock",
    target: /^[a-zA-Z0-9][a-zA-Z0-9_-]{2,79}$/.test(env.FEL_READER_SMOKE_TARGET ?? ""),
    tokenSet: !!env.FEL_API_BEARER_TOKEN,
    explicit: !!configured,
    bound: !!bound,
    urlState,
    accepted: accepted(false),
    otherChecksPass: accepted(true),
  };
  console.info("fel-check-428", site, JSON.stringify(flags));
}
