import { apiRequest } from "./client";
import type { Incident } from "./incidents";

// GET /organizations/{org_id}/incidents/{incident_id}/similar.
// Can throw ApiError 429 (rate limit) or 503 (still indexing), both with Retry-After.
export type SimilarIncident = Pick<
  Incident,
  "id" | "title" | "severity" | "incident_status" | "created_at" | "resolved_at"
> & { score: number };

export async function listSimilarIncidents(
  orgId: string,
  incidentId: string,
): Promise<SimilarIncident[]> {
  return apiRequest<SimilarIncident[]>(
    `/organizations/${orgId}/incidents/${incidentId}/similar`,
  );
}
