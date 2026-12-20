import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { ApiError } from "../lib/api/client";
import { listSimilarIncidents } from "../lib/api/similarity";
import { SEVERITY_DOT_CLASS } from "../lib/severity";

export interface SimilarIncidentsPanelProps {
  orgId: string;
  incidentId: string;
}

// Scores at or above this read as a close match; anything else the backend
// returned is still worth a look but gets the softer label.
export const CLOSE_MATCH_SCORE = 0.75;

// The endpoint 503s while the models warm up and 429s on the per-org rate
// limit. Both are expected, so they get their own copy rather than the
// generic failure message (which is the only one with a Retry button).
function describeSimilarError(err: unknown): { message: string; retryable: boolean } {
  if (err instanceof ApiError) {
    if (err.status === 503) {
      return {
        message: "Similar incidents are still warming up. Check back in a minute.",
        retryable: false,
      };
    }
    if (err.status === 429) {
      return {
        message:
          err.retryAfterSeconds != null
            ? `Similar incidents are rate-limited for this organization. Try again in ${err.retryAfterSeconds} seconds.`
            : "Similar incidents are rate-limited for this organization. Try again shortly.",
        retryable: false,
      };
    }
  }
  return { message: "Couldn't load similar incidents.", retryable: true };
}

export function SimilarIncidentsPanel({ orgId, incidentId }: SimilarIncidentsPanelProps) {
  const {
    data: similar,
    isLoading,
    isError,
    error,
    refetch,
  } = useQuery({
    queryKey: ["similar", orgId, incidentId],
    queryFn: () => listSimilarIncidents(orgId, incidentId),
  });

  let body;
  if (isLoading) {
    body = <p className="text-sm text-ink">Loading similar incidents...</p>;
  } else if (isError) {
    const { message, retryable } = describeSimilarError(error);
    body = (
      <div className="space-y-2">
        <p className={retryable ? "text-sm text-critical" : "text-sm text-ink"}>{message}</p>
        {retryable && (
          <button
            type="button"
            onClick={() => void refetch()}
            className="rounded border border-hairline px-3 py-2 text-sm text-ink"
          >
            Retry
          </button>
        )}
      </div>
    );
  } else if (!similar || similar.length === 0) {
    body = <p className="text-sm text-ink">No similar incidents found.</p>;
  } else {
    body = (
      <ul className="divide-y divide-hairline">
        {similar.map((incident) => (
          <li key={incident.id} className="flex items-center gap-3 py-2 text-sm text-ink">
            <span
              aria-hidden="true"
              className={`inline-block h-2.5 w-2.5 shrink-0 rounded-full ${SEVERITY_DOT_CLASS[incident.severity]}`}
            />
            <Link to={`/incidents/${incident.id}`} className="min-w-0 flex-1 truncate underline">
              {incident.title}
            </Link>
            <span className="font-mono text-xs text-ink/60">{incident.incident_status}</span>
            <span className="font-mono text-xs text-ink/60">{incident.created_at.slice(0, 10)}</span>
            <span className="text-xs text-ink/60">
              {incident.score >= CLOSE_MATCH_SCORE ? "Close match" : "Possible match"}
            </span>
          </li>
        ))}
      </ul>
    );
  }

  return (
    <div className="space-y-3">
      <h3 className="text-sm font-medium text-ink">Similar incidents</h3>
      {body}
    </div>
  );
}

export default SimilarIncidentsPanel;
