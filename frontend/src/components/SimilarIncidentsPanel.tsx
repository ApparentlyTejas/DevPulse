import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router-dom";
import { ApiError, defaultRetry } from "../lib/api/client";
import { retryAfterHint } from "../lib/api/errors";
import { listSimilarIncidents } from "../lib/api/similarity";
import { SEVERITY_DOT_CLASS } from "../lib/severity";

export interface SimilarIncidentsPanelProps {
  orgId: string;
  incidentId: string;
}

// 503 means not indexed yet: poll at Retry-After and give up after MAX_WAIT_SECONDS.
// 429 and 503 get their own copy; only the generic error offers Retry.
const DEFAULT_POLL_SECONDS = 5;
const MAX_WAIT_SECONDS = 120;

function isIndexing(err: unknown): err is ApiError {
  return err instanceof ApiError && err.status === 503;
}

// Clamped so a strange header can neither hammer the API nor stall the panel.
function pollSeconds(err: ApiError): number {
  const s = err.retryAfterSeconds;
  if (s == null || !Number.isFinite(s) || s <= 0) return DEFAULT_POLL_SECONDS;
  return Math.min(Math.max(s, 1), 60);
}

// 503 is answered by polling, not retrying.
function shouldRetry(failureCount: number, err: unknown): boolean {
  return !isIndexing(err) && defaultRetry(failureCount, err);
}

function describeSimilarError(
  err: unknown,
  gaveUpWaiting: boolean,
): { message: string; retryable: boolean } {
  if (isIndexing(err)) {
    return {
      message: gaveUpWaiting
        ? "This incident is taking a while to index. Try again later."
        : "This incident is still being indexed. Matches will appear here shortly.",
      retryable: gaveUpWaiting,
    };
  }
  if (err instanceof ApiError && err.status === 429) {
    return {
      message: `Similar incidents are rate-limited for this organization. ${retryAfterHint(err)}`,
      retryable: false,
    };
  }
  return { message: "Couldn't load similar incidents.", retryable: true };
}

export function SimilarIncidentsPanel({ orgId, incidentId }: SimilarIncidentsPanelProps) {
  const queryClient = useQueryClient();
  const queryKey = ["similar", orgId, incidentId];
  // The query's errorUpdateCount never resets, even after a success, and the
  // cache outlives this component. So the wait is measured from a baseline
  // taken when the panel mounts and again whenever the user presses Retry.
  // Callers key the panel by incident so each incident gets its own baseline.
  const [baseCount, setBaseCount] = useState(
    () => queryClient.getQueryState(queryKey)?.errorUpdateCount ?? 0,
  );
  const waitedTooLong = (errorCount: number, err: ApiError) =>
    (errorCount - baseCount) * pollSeconds(err) >= MAX_WAIT_SECONDS;

  const {
    data: similar,
    isLoading,
    isError,
    error,
    errorUpdateCount,
    refetch,
  } = useQuery({
    queryKey,
    queryFn: () => listSimilarIncidents(orgId, incidentId),
    retry: shouldRetry,
    refetchInterval: (query) => {
      const err = query.state.error;
      if (!isIndexing(err)) return false;
      return waitedTooLong(query.state.errorUpdateCount, err) ? false : pollSeconds(err) * 1000;
    },
  });

  const gaveUpWaiting = isError && isIndexing(error) && waitedTooLong(errorUpdateCount, error);

  const retry = () => {
    setBaseCount(errorUpdateCount);
    void refetch();
  };

  let body;
  if (isLoading) {
    body = <p className="text-sm text-ink">Loading similar incidents...</p>;
  } else if (isError) {
    const { message, retryable } = describeSimilarError(error, gaveUpWaiting);
    body = (
      <div className="space-y-2">
        <p className={retryable ? "text-sm text-critical" : "text-sm text-ink"}>{message}</p>
        {retryable && (
          <button
            type="button"
            onClick={retry}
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
            <span className="font-mono text-xs">{incident.severity}</span>
            <Link to={`/incidents/${incident.id}`} className="min-w-0 flex-1 truncate underline">
              {incident.title}
            </Link>
            <span className="font-mono text-xs text-ink/60">{incident.incident_status}</span>
            <span className="font-mono text-xs text-ink/60">{incident.created_at.slice(0, 10)}</span>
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
