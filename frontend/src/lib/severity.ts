import type { IncidentSeverity } from "./api/incidents";

// sev4 is deliberately uncolored. Color here signals severity only.
export const SEVERITY_DOT_CLASS: Record<IncidentSeverity, string> = {
  sev1: "bg-critical",
  sev2: "bg-accent-orange",
  sev3: "bg-accent-blue",
  sev4: "bg-ink/40",
};
