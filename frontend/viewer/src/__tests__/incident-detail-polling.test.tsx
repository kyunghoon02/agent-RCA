import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { IncidentDetailView } from "@/components/incident-detail/incident-detail-view";
import { FixtureViewerAdapter, getViewerAdapter } from "@/lib/adapter";
import { deriveDiagnosis } from "@/lib/diagnosis";
import type { InvestigationFinding, InvestigationResponse } from "@/lib/investigation";
import type { AnalysisUpdate, IncidentDetail } from "@/lib/types";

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
  return { detail, fetchDetail, fetchWork, work };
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

  it("shows the initial diagnosis immediately and picks up a verdict through regular polling", async () => {
    const { detail, fetchDetail } = await renderDetail("inc-frontend-0003");
    expect(screen.getByRole("button", { name: "Open RCA Report" })).toBeVisible();
    expect(screen.queryByRole("heading", { name: "최신 진단" })).not.toBeInTheDocument();

    const update: AnalysisUpdate = {
      report_id: detail.reports[0].report.report_id,
      status: "suspected",
      cause_candidates: [{
        resource: "redis",
        family: "saturation",
        level: "likely",
        support_ids: [detail.evidence[0].evidence_id, "investigation-observation"],
      }],
      stop_reason: "time_budget",
    };
    fetchDetail.mockResolvedValue({ ...detail, analysis_update: update });
    await advance(baseline ? 2_000 : 15_000);

    const diagnosis = within(screen.getByRole("heading", { name: "최신 진단" }).closest("section")!);
    expect(diagnosis.getByText("최초 분석")).toBeVisible();
    expect(diagnosis.getByText("의심")).toBeVisible();
    expect(diagnosis.getByText("redis")).toBeVisible();
    expect(diagnosis.getByText("시간 한도 도달")).toBeVisible();
    expect(diagnosis.getByText("investigation-observation")).toBeVisible();
    expect(diagnosis.getByRole("button", { name: detail.evidence[0].evidence_id })).toBeVisible();
    expect(fetchDetail).toHaveBeenCalledTimes(2);

    fetchDetail.mockResolvedValue({
      ...detail,
      analysis_update: { ...update, status: "inconclusive", cause_candidates: [] },
    });
    await advance(baseline ? 2_000 : 15_000);
    expect(diagnosis.getByText("판정 보류")).toBeVisible();
    expect(diagnosis.queryByText("redis")).not.toBeInTheDocument();
    expect(fetchDetail).toHaveBeenCalledTimes(3);

    fetchDetail.mockResolvedValue({
      ...detail,
      analysis_update: {
        ...update,
        status: "confirmed",
        cause_candidates: [{ ...update.cause_candidates[0], level: "confirmed" }],
        stop_reason: "sufficient_evidence",
      },
    });
    await advance(baseline ? 2_000 : 15_000);
    expect(diagnosis.getByText("확정", { exact: true })).toBeVisible();
    expect(diagnosis.getByText("최초 분석")).toBeVisible();
    expect(diagnosis.getByText("충분한 근거 확보")).toBeVisible();
    expect(diagnosis.getByText(/직접 관측한 장애 기전/)).toHaveAttribute("lang", "ko");
    expect(diagnosis.queryByText("시간 한도 도달")).not.toBeInTheDocument();
    expect(fetchDetail).toHaveBeenCalledTimes(4);
  });

  it.each(["mismatched report", "malformed candidate", "existing root cause"])(
    "keeps the initial diagnosis for an inapplicable update (%s)",
    async (scenario) => {
      const { detail, fetchDetail } = await renderDetail(
        scenario === "existing root cause" ? completedId : "inc-frontend-0003",
      );
      const analysis_update = {
        report_id: scenario === "mismatched report" ? "older-report" : detail.reports[0].report.report_id,
        status: "confirmed",
        cause_candidates: [{
          resource: scenario === "malformed candidate" ? {} : "redis",
          family: "dependency",
          level: "confirmed",
          support_ids: ["investigation-observation"],
        }],
        stop_reason: null,
      };
      fetchDetail.mockResolvedValue({ ...detail, analysis_update } as IncidentDetail);
      await advance(baseline ? 2_000 : 15_000);
      expect(screen.queryByRole("heading", { name: "최신 진단" })).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Open RCA Report" })).toBeVisible();
    },
  );

  it.each([
    { status: "confirmed", levels: [], supportIds: [] },
    { status: "confirmed", levels: ["likely"], supportIds: ["observation"] },
    { status: "confirmed", levels: ["confirmed"], supportIds: [] },
    { status: "confirmed", levels: ["confirmed", "likely"], supportIds: ["observation"] },
    { status: "confirmed", levels: ["confirmed", "confirmed"], supportIds: ["observation"] },
    { status: "suspected", levels: ["confirmed"], supportIds: ["observation"] },
    { status: "inconclusive", levels: ["confirmed"], supportIds: ["observation"] },
  ] as const)("keeps the initial diagnosis for conflicting verdicts ($status, $levels, $supportIds)", async ({
    status, levels, supportIds,
  }) => {
    const { detail, fetchDetail } = await renderDetail("inc-frontend-0003");
    fetchDetail.mockResolvedValue({
      ...detail,
      analysis_update: {
        report_id: detail.reports[0].report.report_id,
        status,
        cause_candidates: levels.map((level, index) => ({
          resource: index === 0 ? "redis" : "database",
          family: "saturation",
          level,
          support_ids: [...supportIds],
        })),
        stop_reason: null,
      },
    });
    await advance(baseline ? 2_000 : 15_000);
    expect(screen.queryByRole("heading", { name: "최신 진단" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Open RCA Report" })).toBeVisible();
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
    expect(screen.getByText("All findings in this group are unknown or rejected.")).toBeVisible();
    expect(screen.getByText("Rejected")).not.toBeVisible();
    fireEvent.click(screen.getByText("Upstream hypotheses (1 more)"));
    expect(screen.getByText("Rejected")).toBeVisible();
    expect(screen.getByText(/connection count/)).toBeVisible();
    const counterevidence = screen.getByText("Counterevidence (1)");
    fireEvent.click(counterevidence);
    expect(within(counterevidence.closest("details")!).getByText("Baseline 0")).toBeVisible();
  });

  it("identifies the service, alert entry point, and unconfirmed upstream hypothesis", async () => {
    await renderDetail(activeId, {
      selection: { service: "cart", entrypoint: "checkout", reason: "unique_leader" },
      findings: [{
        family: "open",
        title: "Cache connection pressure",
        subject: "cache",
        role: "upstream",
        level: "likely",
        support_ids: ["ev-support"],
        counter_ids: ["ev-counter"],
        missing_signals: ["connection count"],
        explanation: "Timeouts rose during the incident.",
      }],
      observations: [],
    });

    const panel = within(screen.getByRole("region", { name: "Additional investigation" }));
    expect(panel.getByText("Service investigated").nextElementSibling).toHaveTextContent("cart");
    expect(panel.getByText("Alert entry point").nextElementSibling).toHaveTextContent("checkout");
    expect(panel.getByText("Selection reason").nextElementSibling)
      .toHaveTextContent("Only service ranked first during initial triage.");
    const upstream = within(panel.getByRole("heading", { name: "Upstream hypotheses" }).parentElement!);
    expect(upstream.getByText("Cache connection pressure")).toBeVisible();
    expect(upstream.getByText("Unconfirmed causal hypothesis")).toBeVisible();
    expect(upstream.getByText("Likely")).toBeVisible();
    expect(upstream.getByText("ev-support")).not.toBeVisible();
    fireEvent.click(upstream.getByText("Supporting evidence (1)"));
    expect(upstream.getByText("ev-support")).toBeVisible();
    expect(upstream.getByText("Counterevidence (1)")).toBeVisible();
    expect(upstream.getByText(/connection count/)).toBeVisible();
  });

  it("shows selection at the alert entry point even without observations or findings", async () => {
    await renderDetail(activeId, {
      selection: { service: "checkout", entrypoint: "checkout", reason: "entrypoint" },
      findings: [],
      observations: [],
    });
    expect(screen.getByText("Investigation used the alert entry point.")).toBeVisible();
  });

  it("prioritizes findings independently and collapses overflow at the engine limit", async () => {
    const subjects = ["checkout", "cart", "payment", "shipping", "redis", "catalog", "postgres", "gateway"];
    const families = ["latency", "errors", "availability", "capacity", "deployment", "network", "saturation", "dependency"];
    const priorities = ["suspected", "likely", "highly_likely", "confirmed"] as const;
    const inactiveLevels = ["unknown", "rejected"] as const;
    const findings = subjects.flatMap((subject, subjectIndex) =>
      families.map((family, familyIndex): InvestigationFinding => ({
        family,
        subject,
        role: subjectIndex < 4 ? "direct" : "upstream",
        level: familyIndex === 7 ? priorities[subjectIndex % 4] : inactiveLevels[familyIndex % 2],
        explanation: "",
        support_ids: [],
        counter_ids: [],
        missing_signals: [],
      })),
    );
    await renderDetail(activeId, { findings, observations: [] });

    for (const label of ["Direct findings", "Upstream hypotheses"]) {
      const group = screen.getByRole("heading", { name: label }).parentElement!;
      const summary = within(group).getByText(`${label} (29 more)`);
      const disclosure = summary.closest("details")!;
      const badges = ["Confirmed", "Highly likely", "Likely", "Suspected", "Unknown", "Rejected"];
      const items = Array.from(group.querySelectorAll("li"));
      const badgeFor = (item: HTMLElement) =>
        within(item).getByText((value) => badges.includes(value)).textContent;

      expect(items.filter((item) => !disclosure.contains(item)).map(badgeFor))
        .toEqual(["Confirmed", "Highly likely", "Likely"]);
      expect(disclosure).not.toHaveAttribute("open");
      expect(within(disclosure).getByText("Suspected")).not.toBeVisible();
      expect(within(disclosure).getAllByText("Unknown")[0]).not.toBeVisible();
      expect(within(disclosure).getAllByText("Rejected")[0]).not.toBeVisible();

      fireEvent.click(summary);
      expect(disclosure).toHaveAttribute("open");
      expect(items.filter((item) => disclosure.contains(item)).map(badgeFor))
        .toEqual(["Suspected", ...Array(16).fill("Unknown"), ...Array(12).fill("Rejected")]);
      expect(within(disclosure).getByText("Suspected")).toBeVisible();
      fireEvent.click(summary);
      expect(within(disclosure).getByText("Suspected")).not.toBeVisible();
    }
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
