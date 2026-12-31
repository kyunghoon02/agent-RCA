import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { IncidentDetailView } from "@/components/incident-detail/incident-detail-view";
import { FixtureViewerAdapter, getViewerAdapter } from "@/lib/adapter";
import { deriveDiagnosis } from "@/lib/diagnosis";
import type { InvestigationResponse } from "@/lib/investigation";

vi.mock("@/lib/adapter", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/adapter")>();
  return { ...actual, getViewerAdapter: vi.fn() };
});
vi.mock("@/lib/diagnosis", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/diagnosis")>();
  return { ...actual, deriveDiagnosis: vi.fn(actual.deriveDiagnosis) };
});

const activeId = "inc-cartservice-0002";
const completedId = "inc-checkout-0001";
const baseline = process.env.VIEWER_POLLING_BASELINE === "1";
let hidden: boolean;

async function advance(ms = 0) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

async function renderDetail(id: string, investigation?: InvestigationResponse["investigation"]) {
  const fixture = new FixtureViewerAdapter();
  const detail = await fixture.getIncidentDetail(id);
  const work = await fixture.getIncidentWorkState(id);
  const fetchDetail = vi.fn(async () => structuredClone(detail));
  const fetchWork = vi.fn(async () => structuredClone(work));
  vi.mocked(getViewerAdapter).mockReturnValue({
    mode: "live",
    listIncidents: vi.fn(),
    getIncidentDetail: fetchDetail,
    getIncidentWorkState: fetchWork,
    getIncidentInvestigation: investigation === undefined ? undefined : vi.fn(async () => ({
      incident_id: id,
      investigation,
    })),
  });
  render(<IncidentDetailView incidentId={id} />);
  await advance();
  expect(screen.getByRole("heading", { name: detail.incident.alert.name })).toBeVisible();
  return { fetchDetail, fetchWork, work };
}

function setHidden(value: boolean) {
  act(() => {
    hidden = value;
    document.dispatchEvent(new Event("visibilitychange"));
  });
}

describe("incident detail request counts", () => {
  beforeEach(() => {
    hidden = false;
    vi.mocked(deriveDiagnosis).mockClear();
    vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
    vi.useFakeTimers();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("keeps the existing detail layout when there is no investigation", async () => {
    await renderDetail(activeId, null);
    expect(screen.queryByRole("heading", { name: "Additional investigation" })).not.toBeInTheDocument();
  });

  it("shows separate findings and lets readers inspect counterevidence", async () => {
    const finding = {
      family: "dependency",
      subject: "cart",
      level: "confirmed",
      role: "direct",
      support_ids: ["ev-support"],
      counter_ids: [],
      missing_signals: [],
      explanation: "Cart returned errors.",
    } as const;
    await renderDetail(activeId, {
      findings: [
        { ...finding, support_ids: [...finding.support_ids], counter_ids: [], missing_signals: [] },
        {
          ...finding,
          subject: "cache",
          role: "upstream",
          level: "rejected",
          support_ids: [],
          counter_ids: ["ev-counter"],
          missing_signals: ["connection count"],
          explanation: "Cache error rate stayed at baseline.",
        },
      ],
      observations: [{
        evidence_id: "ev-counter", service: "cache", subject: "cache",
        signal: "error rate", source: "metrics", at: null, value: 0, baseline: 0,
      }],
    });

    expect(screen.getByRole("heading", { name: "Direct findings" })).toBeVisible();
    expect(screen.getByRole("heading", { name: "Upstream hypotheses" })).toBeVisible();
    expect(screen.getByText("Rejected")).toBeVisible();
    expect(screen.getByText(/connection count/)).toBeVisible();
    fireEvent.click(screen.getByText("Counterevidence (1)"));
    expect(screen.getAllByText("Baseline 0").some((item) => item.closest("details")?.open)).toBe(true);
  });

  it.each([
    { scenario: "active", id: activeId, count: 30 },
    { scenario: "completed", id: completedId, count: 4 },
  ])("queries both endpoints in the first 60s ($scenario)", async ({ id, count }) => {
    const { fetchDetail, fetchWork } = await renderDetail(id);

    await advance(59_999);

    expect(fetchDetail).toHaveBeenCalledTimes(baseline ? 30 : count);
    expect(fetchWork).toHaveBeenCalledTimes(baseline ? 30 : count);
  });

  it("pauses while hidden and refreshes both endpoints immediately on return", async () => {
    const { fetchDetail, fetchWork } = await renderDetail(activeId);
    fetchDetail.mockClear();
    fetchWork.mockClear();

    setHidden(true);
    await advance(60_000);
    expect(fetchDetail).toHaveBeenCalledTimes(baseline ? 30 : 0);
    expect(fetchWork).toHaveBeenCalledTimes(baseline ? 30 : 0);

    fetchDetail.mockClear();
    fetchWork.mockClear();
    setHidden(false);
    expect(fetchDetail).toHaveBeenCalledTimes(baseline ? 0 : 1);
    expect(fetchWork).toHaveBeenCalledTimes(baseline ? 0 : 1);
    await advance(59_999);
    expect(fetchDetail).toHaveBeenCalledTimes(baseline ? 29 : 30);
    expect(fetchWork).toHaveBeenCalledTimes(baseline ? 29 : 30);
  });

  it("reuses derived diagnosis for equal payloads and reacts to work-only changes", async () => {
    const { fetchWork, work } = await renderDetail(activeId);
    vi.mocked(deriveDiagnosis).mockClear();
    await advance(2_000);
    if (baseline) {
      expect(deriveDiagnosis).toHaveBeenCalled();
    } else {
      expect(deriveDiagnosis).not.toHaveBeenCalled();
    }

    fetchWork.mockResolvedValueOnce({
      ...work,
      analysis: work.analysis && { ...work.analysis, attempt_count: work.analysis.attempt_count + 1 },
    });
    vi.mocked(deriveDiagnosis).mockClear();
    await advance(2_000);
    expect(deriveDiagnosis).toHaveBeenCalled();
  });

  it.skipIf(baseline)("preserves pause and manual refresh across visibility changes", async () => {
    const { fetchDetail, fetchWork } = await renderDetail(completedId);
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    setHidden(true);
    setHidden(false);
    await advance(60_000);
    expect(fetchDetail).toHaveBeenCalledTimes(1);
    expect(fetchWork).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Refresh now" }));
    await advance();
    expect(fetchDetail).toHaveBeenCalledTimes(2);
    expect(fetchWork).toHaveBeenCalledTimes(2);
  });

  it.skipIf(baseline)("retries a failed completed detail on the fast interval with stale data visible", async () => {
    const { fetchDetail } = await renderDetail(completedId);
    fetchDetail.mockRejectedValueOnce(new Error("temporary failure"));
    await advance(15_000);
    expect(screen.getByText(/temporary failure/)).toBeVisible();
    expect(screen.getByRole("tabpanel")).toBeVisible();

    await advance(2_000);
    expect(fetchDetail).toHaveBeenCalledTimes(3);
    expect(screen.queryByText(/temporary failure/)).not.toBeInTheDocument();
    expect(screen.getByText("Auto (every 15s)")).toBeVisible();
  });
});
