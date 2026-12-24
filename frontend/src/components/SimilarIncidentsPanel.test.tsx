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

// By default the client does not retry, so tests see each failure at once. Pass
// `retry: true` to give the client a retry default, which is what the panel's own
// retry policy has to override for 503.
function renderPanel({ retry = false }: { retry?: boolean } = {}) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: retry ? { retry: 2, retryDelay: 0 } : { retry: false },
      mutations: { retry: false },
    },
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

  test("says the incident is still being indexed on a 503", async () => {
    vi.mocked(listSimilarIncidents).mockRejectedValue(new ApiError(503, "indexing", 60));

    renderPanel();

    expect(
      await screen.findByText(
        "This incident is still being indexed. Matches will appear here shortly.",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/warming up/i)).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  test("does not retry a 503 through the query client's retry policy", async () => {
    // Retry-After of 60 s keeps the poll out of the way, so only retries could add calls.
    vi.mocked(listSimilarIncidents).mockRejectedValue(new ApiError(503, "indexing", 60));

    renderPanel({ retry: true });

    await screen.findByText(/still being indexed/);
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(listSimilarIncidents).toHaveBeenCalledTimes(1);
  });

  test("does not retry a 429 either", async () => {
    vi.mocked(listSimilarIncidents).mockRejectedValue(new ApiError(429, "Rate limit", 42));

    renderPanel({ retry: true });

    await screen.findByText(/rate-limited/);
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(listSimilarIncidents).toHaveBeenCalledTimes(1);
  });

  test("polls after the Retry-After interval and shows results once indexed", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.mocked(listSimilarIncidents).mockRejectedValueOnce(new ApiError(503, "indexing", 5));
      vi.mocked(listSimilarIncidents).mockResolvedValue([makeSimilar()]);

      renderPanel({ retry: true });
      expect(await screen.findByText(/still being indexed/)).toBeTruthy();

      await vi.advanceTimersByTimeAsync(5_500);
      expect(await screen.findByRole("link", { name: "Checkout 502 errors" })).toBeTruthy();
      expect(screen.queryByText(/still being indexed/)).toBeNull();
      expect(listSimilarIncidents).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  test("polls every 5 seconds when the 503 carries no Retry-After", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.mocked(listSimilarIncidents).mockRejectedValue(new ApiError(503, "indexing"));

      renderPanel();
      await screen.findByText(/still being indexed/);
      expect(listSimilarIncidents).toHaveBeenCalledTimes(1);

      await vi.advanceTimersByTimeAsync(4_000);
      expect(listSimilarIncidents).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(1_500);
      expect(listSimilarIncidents).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  test("stops polling after about two minutes and says to try again later", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.mocked(listSimilarIncidents).mockRejectedValue(new ApiError(503, "indexing", 60));

      renderPanel();
      await screen.findByText(/still being indexed/);

      await vi.advanceTimersByTimeAsync(60_500);
      expect(listSimilarIncidents).toHaveBeenCalledTimes(2);

      expect(
        await screen.findByText("This incident is taking a while to index. Try again later."),
      ).toBeTruthy();
      await vi.advanceTimersByTimeAsync(300_000);
      expect(listSimilarIncidents).toHaveBeenCalledTimes(2);
      expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  test("Retry after giving up starts a fresh two-minute wait", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.mocked(listSimilarIncidents).mockRejectedValue(new ApiError(503, "indexing", 60));

      renderPanel();
      await screen.findByText(/still being indexed/);
      await vi.advanceTimersByTimeAsync(60_500);
      const retryButton = await screen.findByRole("button", { name: "Retry" });

      retryButton.click();
      expect(await screen.findByText(/still being indexed/)).toBeTruthy();
      expect(listSimilarIncidents).toHaveBeenCalledTimes(3);

      await vi.advanceTimersByTimeAsync(60_500);
      expect(listSimilarIncidents).toHaveBeenCalledTimes(4);
    } finally {
      vi.useRealTimers();
    }
  });

  test("coming back to an incident starts a fresh wait", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.mocked(listSimilarIncidents).mockRejectedValue(new ApiError(503, "indexing", 60));
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const tree = (incidentId: string) => (
        <QueryClientProvider client={queryClient}>
          <MemoryRouter>
            <SimilarIncidentsPanel key={incidentId} orgId="org-1" incidentId={incidentId} />
          </MemoryRouter>
        </QueryClientProvider>
      );

      const { rerender } = render(tree("inc-1"));
      await screen.findByText(/still being indexed/);
      await vi.advanceTimersByTimeAsync(60_500);
      expect(
        await screen.findByText("This incident is taking a while to index. Try again later."),
      ).toBeTruthy();

      // Away and back: inc-1's cached error count is past the cap, so without a
      // remount the panel would carry the old baseline and give up at once.
      rerender(tree("inc-2"));
      await screen.findByText(/still being indexed/);
      rerender(tree("inc-1"));
      expect(await screen.findByText(/still being indexed/)).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  test("never polls faster than once a second, whatever Retry-After says", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.mocked(listSimilarIncidents).mockRejectedValue(new ApiError(503, "indexing", 0.001));

      renderPanel();
      await screen.findByText(/still being indexed/);
      await vi.advanceTimersByTimeAsync(900);
      expect(listSimilarIncidents).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(200);
      expect(listSimilarIncidents).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  test("shows severity as text next to the hidden dot", async () => {
    vi.mocked(listSimilarIncidents).mockResolvedValue([makeSimilar({ severity: "sev1" })]);

    renderPanel();

    const label = await screen.findByText("sev1");
    expect(label.className).toContain("font-mono");
    const dot = label.parentElement?.querySelector('[aria-hidden="true"]');
    expect(dot).not.toBeNull();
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
    // The panel retries a 5xx twice before surfacing it, so fail all three attempts.
    for (let i = 0; i < 3; i++) {
      vi.mocked(listSimilarIncidents).mockRejectedValueOnce(new ApiError(500, "boom"));
    }
    vi.mocked(listSimilarIncidents).mockResolvedValue([makeSimilar()]);

    renderPanel({ retry: true });

    expect(await screen.findByText("Couldn't load similar incidents.")).toBeTruthy();

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(screen.getByRole("link", { name: "Checkout 502 errors" })).toBeTruthy());
    expect(listSimilarIncidents).toHaveBeenCalledTimes(4);
  });
});
