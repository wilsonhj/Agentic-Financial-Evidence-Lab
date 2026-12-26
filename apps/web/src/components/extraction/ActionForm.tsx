"use client";
import Link from "next/link";
import { useRef, useState } from "react";
import { guards, type Run, type Approved } from "../../lib/extraction/contracts";
import {
  prepareRequest,
  sendPrepared,
  statusMessage,
  type PendingRequest,
} from "../../lib/extraction/review-state";
import { PayloadFields } from "./display";
import { StatusBadge, blockedReason } from "./labels";

export function ActionForm({
  action,
  path,
  permitted,
  readOnly = false,
  initialEtag = null,
}: {
  action: "create" | "cancel" | "rerun" | "correct";
  path: string;
  permitted: boolean;
  readOnly?: boolean;
  initialEtag?: string | null;
}) {
  const [draft, setDraft] = useState("");
  const [tag, setTag] = useState(initialEtag);
  const [message, setMessage] = useState("");
  const [stale, setStale] = useState(false);
  const [busy, setBusy] = useState(false);
  const [comparison, setComparison] = useState<Run | Approved | null>(null);
  const [refreshedTag, setRefreshedTag] = useState<string | null>(null);
  const [result, setResult] = useState<Run | Approved | null>(null);
  const pending = useRef<PendingRequest | undefined>(undefined);
  const method = action === "cancel" ? "DELETE" : "POST";
  async function submit() {
    setBusy(true);
    setMessage("");
    try {
      let body = draft;
      if (action === "cancel") body = "";
      else if (action === "rerun") body = JSON.stringify({ reason: draft });
      else {
        const value: unknown = JSON.parse(draft);
        if (!(action === "create" ? guards.create(value) : guards.correction(value)))
          throw new Error("Supply the complete valid replacement and evidence");
      }
      pending.current = prepareRequest(path, method, body, tag, pending.current);
      const response = await sendPrepared(pending.current);
      if (!response.ok) {
        setMessage(statusMessage(response.status));
        // A create has no current version to compare against, so it must not
        // enter the stale state its refresh control cannot clear.
        if (response.status === 412 && action !== "create") setStale(true);
        return;
      }
      const value: unknown = await response.json();
      if (!guards.run(value) && !guards.approved(value)) throw new Error("Invalid action receipt");
      setResult(value);
      setTag(response.headers.get("etag"));
      pending.current = undefined;
      setMessage(
        action === "cancel"
          ? "Cancellation requested. Running work stops cooperatively; inspect its terminal event."
          : "Action committed. Open the immutable result below.",
      );
    } catch (e) {
      setMessage(
        e instanceof Error ? e.message : "Network interrupted. Retry preserves the exact request.",
      );
    } finally {
      setBusy(false);
    }
  }
  async function refresh() {
    setBusy(true);
    try {
      // Both mutation suffixes must come off: `runs/<id>/rerun` has no GET route.
      const resource = path.replace(/\/(corrections|rerun)$/, "");
      const response = await fetch(`/api/extraction/${resource}`, { cache: "no-store" });
      const value: unknown = await response.json();
      if (!response.ok || (!guards.run(value) && !guards.approved(value)))
        throw new Error("Unable to refresh current version");
      setComparison(value);
      setRefreshedTag(response.headers.get("etag"));
      pending.current = undefined;
    } catch (e) {
      setMessage(e instanceof Error ? e.message : "Comparison unavailable");
    } finally {
      setBusy(false);
    }
  }
  const label =
    action === "correct"
      ? "Full correction JSON (reason, strict payload and evidence)"
      : action === "create"
        ? "Run request JSON (entity_id, as_of, modes, source_span_ids; optional corpus_version_id)"
        : "Rerun reason";
  return (
    <section aria-label={`${action} extraction`} className="extraction-card extraction-action">
      <h2>
        {action === "correct"
          ? "Append correction"
          : `${action[0]!.toUpperCase()}${action.slice(1)} run`}
      </h2>
      {action === "correct" && (
        <p>Creates a new immutable version. Prior approved values and evidence remain unchanged.</p>
      )}
      <form
        className="extraction-form"
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        {action !== "cancel" && (
          <>
            <label htmlFor={`${action}-draft`}>{label}</label>
            <textarea
              id={`${action}-draft`}
              className={
                action === "rerun" ? "extraction-control" : "extraction-control extraction-code"
              }
              rows={action === "rerun" ? 2 : 12}
              value={draft}
              required
              disabled={busy || !permitted}
              onChange={(e) => {
                setDraft(e.target.value);
                pending.current = undefined;
                setResult(null);
              }}
            />
          </>
        )}
        <button
          type="submit"
          className={
            action === "cancel"
              ? "extraction-button extraction-button-danger"
              : "extraction-button extraction-button-primary"
          }
          disabled={!permitted || busy || stale || (action !== "cancel" && !draft.trim())}
        >
          {action === "correct"
            ? "Submit full correction"
            : action === "cancel"
              ? "Request cancellation"
              : action === "create"
                ? "Create bounded run"
                : "Create unchanged child run"}
        </button>
      </form>
      {!permitted && <p className="extraction-hint">{blockedReason(readOnly)}</p>}
      {stale && (
        <button
          type="button"
          className="extraction-button"
          disabled={busy}
          onClick={() => void refresh()}
        >
          Refresh current version for comparison
        </button>
      )}
      {comparison && (
        <section className="extraction-compare">
          <h3>Current version {comparison.version}</h3>
          {"payload" in comparison ? (
            <>
              <PayloadFields payload={comparison.payload} />
              <section aria-label="Current evidence">
                <h4>Evidence</h4>
                <ul>
                  {comparison.evidence.map((edge, index) => (
                    <li key={index}>
                      Span {edge.source_span_id} · Parsed version {edge.document_version_id} ·{" "}
                      {edge.role} · {edge.citation_status}
                    </li>
                  ))}
                </ul>
                <p>Evidence manifest {comparison.evidence_manifest_hash}</p>
              </section>
            </>
          ) : (
            <p>
              <StatusBadge status={comparison.status} />
            </p>
          )}
          <button
            type="button"
            className="extraction-button extraction-button-primary"
            onClick={() => {
              setStale(false);
              setComparison(null);
              if (refreshedTag) setTag(refreshedTag);
              setRefreshedTag(null);
              setMessage("Draft preserved. Submit intentionally using the refreshed version.");
            }}
          >
            Use refreshed version
          </button>
        </section>
      )}
      <p role="status" aria-live="polite" className="extraction-status">
        {message}
      </p>
      {result &&
        ("record_id" in result ? (
          <Link href={`/approved-extractions/${result.record_id}/versions/${result.version_id}`}>
            Open approved version {result.version}
          </Link>
        ) : (
          <Link href={`/extraction-runs/${result.id}`}>Open run {result.id}</Link>
        ))}
    </section>
  );
}
