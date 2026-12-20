/**
 * Similar-incidents API function. Mirrors the item shape returned by
 * `GET /organizations/{org_id}/incidents/{incident_id}/similar` in
 * `backend/app/modules/similarity/`.
 *
 * Like `ai.ts`, this returns a bare `SimilarIncident[]`, not the `Page`
 * envelope. An empty array means no match cleared the threshold (or the
 * models failed to load; the backend degrades to `[]` rather than erroring).
 *
 * The endpoint can 429 (per-org similarity rate limit) or 503 (models are
 * still warming up after a restart). Both carry `Retry-After`; callers should
 * inspect the thrown `ApiError`'s `status` and `retryAfterSeconds`.
 */

import { apiRequest } from "./client";
import type { IncidentSeverity, IncidentStatus } from "./incidents";

export interface SimilarIncident {
  id: string;
  title: string;
  severity: IncidentSeverity;
  incident_status: IncidentStatus;
  created_at: string;
  resolved_at: string | null;
  score: number;
}

export async function listSimilarIncidents(
  orgId: string,
  incidentId: string,
): Promise<SimilarIncident[]> {
  return apiRequest<SimilarIncident[]>(
    `/organizations/${orgId}/incidents/${incidentId}/similar`,
  );
}
