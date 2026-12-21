import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, test, vi } from "vitest";
import { ApiError } from "../lib/api/client";
import type { SimilarIncident } from "../lib/api/similarity";
import { SimilarIncidentsPanel } from "./SimilarIncidentsPanel";

vi.mock("../lib/api/similarity", () => ({
  listSimilarIncidents: vi.fn(),
}));

import { listSimilarIncidents } from "../lib/api/similarity";

function makeSimilar(overrides: Partial<SimilarIncident> = {}): SimilarIncident {
  return {
    id: "inc-2",
    title: "Checkout 502 errors",
    severity: "sev2",
    incident_status: "resolved",
    created_at: "2026-01-01T00:00:00Z",
    resolved_at: "2026-01-01T02:00:00Z",
    score: 0.9,
    ...overrides,
  };
}

function renderPanel() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <SimilarIncidentsPanel orgId="org-1" incidentId="inc-1" />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("SimilarIncidentsPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  test("renders one row per similar incident with a link to it", async () => {
    vi.mocked(listSimilarIncidents).mockResolvedValue([
      makeSimilar({ id: "inc-2", title: "Checkout 502 errors" }),
      makeSimilar({ id: "inc-3", title: "Cart timeouts" }),
    ]);

    renderPanel();

    const link = await screen.findByRole("link", { name: "Checkout 502 errors" });
    expect(link.getAttribute("href")).toBe("/incidents/inc-2");
    expect(screen.getByRole("link", { name: "Cart timeouts" }).getAttribute("href")).toBe(
      "/incidents/inc-3",
    );
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
    expect(screen.getByRole("heading", { name: "Similar incidents" })).toBeTruthy();
  });

  test("shows matches in the order returned, with no relevance label or raw score", async () => {
    vi.mocked(listSimilarIncidents).mockResolvedValue([
      makeSimilar({ id: "inc-2", title: "Checkout 502 errors", score: 0.9 }),
      makeSimilar({ id: "inc-3", title: "Cart timeouts", score: 0.6 }),
    ]);

    renderPanel();

    const links = await screen.findAllByRole("link");
    expect(links.map((l) => l.textContent)).toEqual(["Checkout 502 errors", "Cart timeouts"]);
    expect(screen.queryByText(/match/i)).toBeNull();
    expect(screen.queryByText(/0\.9|0\.6|90%|60%/)).toBeNull();
  });

  test("shows the empty message when there are no matches", async () => {
    vi.mocked(listSimilarIncidents).mockResolvedValue([]);

    renderPanel();

    expect(await screen.findByText("No similar incidents found.")).toBeTruthy();
  });

  test("shows the warming-up message on a 503", async () => {
    vi.mocked(listSimilarIncidents).mockRejectedValue(new ApiError(503, "warming", 30));

    renderPanel();

    expect(
      await screen.findByText("Similar incidents are still warming up. Check back in a minute."),
    ).toBeTruthy();
  });

  test("shows the Retry-After-aware message on a 429", async () => {
    vi.mocked(listSimilarIncidents).mockRejectedValue(new ApiError(429, "Rate limit", 42));

    renderPanel();

    expect(
      await screen.findByText(
        "Similar incidents are rate-limited for this organization. Try again in 42 seconds.",
      ),
    ).toBeTruthy();
  });

  test("falls back to a generic 429 message without Retry-After", async () => {
    vi.mocked(listSimilarIncidents).mockRejectedValue(new ApiError(429, "Rate limit"));

    renderPanel();

    expect(
      await screen.findByText(
        "Similar incidents are rate-limited for this organization. Try again shortly.",
      ),
    ).toBeTruthy();
  });

  test("shows an error with a retry button on other failures, and retry refetches", async () => {
    vi.mocked(listSimilarIncidents).mockRejectedValueOnce(new ApiError(500, "boom"));
    vi.mocked(listSimilarIncidents).mockResolvedValue([makeSimilar()]);

    renderPanel();

    expect(await screen.findByText("Couldn't load similar incidents.")).toBeTruthy();

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(screen.getByRole("link", { name: "Checkout 502 errors" })).toBeTruthy());
    expect(listSimilarIncidents).toHaveBeenCalledTimes(2);
  });
});
