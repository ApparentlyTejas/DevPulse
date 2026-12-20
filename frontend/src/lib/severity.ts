import type { IncidentSeverity } from "./api/incidents";

// Exact severity-to-color mapping per the design spec: sev1 is critical
// red, sev2 orange, sev3 blue, sev4 gets no color (ink at reduced
// opacity). Color is signal here (the row's severity), not decoration:
// this dot is the only saturated color used on the page.
export const SEVERITY_DOT_CLASS: Record<IncidentSeverity, string> = {
  sev1: "bg-critical",
  sev2: "bg-accent-orange",
  sev3: "bg-accent-blue",
  sev4: "bg-ink/40",
};
