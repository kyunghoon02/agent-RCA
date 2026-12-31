import { fireEvent, render, screen, within } from "@testing-library/react";

import { InvestigationPanel } from "@/components/incident-detail/investigation-panel";
import type { InvestigationAttribution, InvestigationObservation, InvestigationStopReason, MemoryGuidance } from "@/lib/investigation";

it("separates attribution candidates, affected services, and the investigated service", () => {
  const onFocusEvidence = vi.fn();
  render(<InvestigationPanel
    result={{
      findings: [],
      observations: [],
      attribution: {
        investigated_service: "checkout",
        affected_services: ["payments", "cart"],
        cause_candidates: [{
          resource: "deployment/db",
          family: "pool_saturation",
          level: "confirmed",
          support_ids: ["pool.queue", "unindexed"],
        }],
      },
    }}
    evidenceIds={["pool.queue"]}
    onFocusEvidence={onFocusEvidence}
    stale={false}
  />);

  expect(screen.getByText("Service investigated").nextElementSibling).toHaveTextContent("checkout");
  expect(screen.getByText("Affected services").nextElementSibling).toHaveTextContent("payments, cart");
  expect(screen.getByRole("heading", { name: "Cause resource candidates" })).toBeVisible();
  expect(screen.getByText(/Cause attribution remains provisional/)).toBeVisible();
  expect(screen.getByText("deployment/db")).toBeVisible();
  expect(screen.getByText("pool_saturation")).toBeVisible();
  expect(screen.getByText("Finding confidence: Confirmed")).toBeVisible();
  fireEvent.click(screen.getByText("Supporting evidence (2)"));
  fireEvent.click(screen.getByRole("button", { name: "pool.queue" }));
  expect(onFocusEvidence).toHaveBeenCalledWith("pool.queue");
  expect(screen.getByText("unindexed")).toBeVisible();
  expect(screen.queryByRole("button", { name: "unindexed" })).toBeNull();
});

it("keeps usable attribution fields when some optional data is malformed", () => {
  render(<InvestigationPanel
    result={{
      findings: [],
      observations: [],
      selection: { service: "checkout", entrypoint: "gateway", reason: "unique_leader" },
      attribution: {
        investigated_service: "checkout",
        affected_services: [null, "cart", "cart", {}],
        cause_candidates: [null, { resource: {} }, { resource: "db", level: "constructor", support_ids: {} }],
      } as unknown as InvestigationAttribution,
    }}
    evidenceIds={[]}
    onFocusEvidence={vi.fn()}
    stale={false}
  />);

  expect(screen.getByText("Service investigated").nextElementSibling).toHaveTextContent("checkout");
  expect(screen.getByText("Alert entry point").nextElementSibling).toHaveTextContent("gateway");
  expect(screen.getByText("Affected services").nextElementSibling?.textContent).toBe("cart");
  expect(screen.getByText("db")).toBeVisible();
  expect(screen.queryByText(/Finding confidence:|Supporting evidence/)).toBeNull();
});

it.each([undefined, null, [], { affected_services: "cart" }])(
  "preserves legacy selection when attribution has no usable fields (%j)",
  (attribution) => {
    render(<InvestigationPanel
      result={{
        findings: [],
        observations: [],
        selection: { service: "checkout", entrypoint: "gateway", reason: "unique_leader" },
        attribution: attribution as unknown as InvestigationAttribution,
      }}
      evidenceIds={[]}
      onFocusEvidence={vi.fn()}
      stale={false}
    />);

    expect(screen.getByText("Service investigated").nextElementSibling).toHaveTextContent("checkout");
    expect(screen.queryByText("Affected services")).toBeNull();
    expect(screen.queryByRole("heading", { name: "Cause resource candidates" })).toBeNull();
  },
);

const memoryGuidance: MemoryGuidance = {
  status: "matched",
  suggested_keys: ["pool.saturation"],
  used_keys: ["pool.queue"],
  countercheck_keys: ["db.latency"],
  missing_keys: ["pool.wait_time"],
};

it("shows historical guidance on its own without exposing its keys as evidence links", () => {
  const onFocusEvidence = vi.fn();
  render(<InvestigationPanel
    result={{ findings: [], observations: [], memory_guidance: memoryGuidance }}
    evidenceIds={["pool.queue"]}
    onFocusEvidence={onFocusEvidence}
    stale={false}
  />);

  expect(screen.getByRole("heading", { name: "Investigation memory" })).toBeVisible();
  expect(screen.getByText(/Current findings rely on observations/)).toBeVisible();
  for (const [label, key] of [
    ["Suggested checks", "pool.saturation"],
    ["Hints used to guide checks", "pool.queue"],
    ["Counterchecks", "db.latency"],
    ["Missing data to collect for the incident window", "pool.wait_time"],
  ]) {
    expect(screen.getByText(label).nextElementSibling).toHaveTextContent(key);
  }
  expect(screen.queryByRole("button", { name: "pool.queue" })).toBeNull();
});

it("localizes why guidance stopped even when there are no keys", () => {
  render(<InvestigationPanel
    result={{
      findings: [], observations: [],
      memory_guidance: {
        status: "no_match", suggested_keys: [], used_keys: [], countercheck_keys: [], missing_keys: [],
      },
    }}
    evidenceIds={[]}
    onFocusEvidence={vi.fn()}
    stale={false}
    language="ko"
  />);

  expect(screen.getByRole("heading", { name: "조사 메모리" }).parentElement).toHaveAttribute("lang", "ko");
  expect(screen.getByText(/관련 과거 기록을 찾지 못했습니다/)).toBeVisible();
});

it("preserves investigation content when optional guidance is malformed", () => {
  render(<InvestigationPanel
    result={{
      findings: [], observations: [],
      selection: { service: "cart", entrypoint: "checkout", reason: "unique_leader" },
      memory_guidance: { ...memoryGuidance, missing_keys: [null] } as unknown as MemoryGuidance,
    }}
    evidenceIds={[]}
    onFocusEvidence={vi.fn()}
    stale={false}
  />);

  expect(screen.getByText("Service investigated")).toBeVisible();
  expect(screen.queryByRole("heading", { name: "Investigation memory" })).toBeNull();
});

it("shows a stop-only response with the next action in English", () => {
  render(<InvestigationPanel
    result={{ findings: [], observations: [], stop_reason: "probe_budget" }}
    evidenceIds={[]}
    onFocusEvidence={vi.fn()}
    stale={false}
  />);

  expect(screen.getByText("Probe limit reached")).toBeVisible();
  expect(screen.getByText(/Check the highest-priority remaining signals first/)).toHaveAttribute("lang", "en");
});

it("explains why sufficient evidence ended an investigation early", () => {
  render(<InvestigationPanel
    result={{ findings: [], observations: [], stop_reason: "sufficient_evidence" }}
    evidenceIds={[]}
    onFocusEvidence={vi.fn()}
    stale={false}
  />);

  expect(screen.getByText("Sufficient evidence collected")).toBeVisible();
  expect(screen.getByText(/verified a directly observed failure mechanism/)).toHaveAttribute("lang", "en");
});

it("scopes guidance and stop reasons to the selected service and suppresses original duplicates", () => {
  const service = {
    original_rank: null, rank: null, onset: null, role: "",
    findings: [], observations: [], code_correlations: [],
  };
  render(<InvestigationPanel
    result={{
      findings: [], observations: [],
      selection: { service: "checkout", entrypoint: "checkout", reason: "entrypoint" },
      memory_guidance: memoryGuidance,
      stop_reason: "time_budget",
      cross_service: {
        services: [
          { ...service, service: "checkout", memory_guidance: { ...memoryGuidance }, stop_reason: "time_budget" },
          {
            ...service, service: "cart", stop_reason: "cost_budget",
            memory_guidance: { ...memoryGuidance, suggested_keys: ["cart.errors"] },
          },
          {
            ...service, service: "billing",
            stop_reason: "constructor" as InvestigationStopReason,
            memory_guidance: { ...memoryGuidance, missing_keys: [123] } as unknown as MemoryGuidance,
          },
        ],
        relations: [],
      },
    }}
    evidenceIds={[]}
    onFocusEvidence={vi.fn()}
    stale={false}
    language="ko"
  />);

  const picker = screen.getByRole("combobox", { name: "조사 세부 정보를 볼 서비스" });
  expect(picker).toHaveValue("checkout");
  expect(screen.getAllByRole("heading", { name: "조사 메모리" })).toHaveLength(1);
  expect(screen.getAllByText("시간 한도 도달")).toHaveLength(1);
  expect(screen.queryByText("cart.errors")).toBeNull();

  fireEvent.change(picker, { target: { value: "cart" } });
  const cart = screen.getByText("cart", { selector: "span" }).closest("li")!;
  expect(within(cart).getByText("cart.errors")).toBeVisible();
  expect(within(cart).getByText("비용 한도 도달")).toBeVisible();

  fireEvent.change(picker, { target: { value: "billing" } });
  expect(screen.queryByText("cart.errors")).toBeNull();
  expect(screen.queryByText("비용 한도 도달")).toBeNull();
  expect(screen.getAllByRole("heading", { name: "조사 메모리" })).toHaveLength(1);
});

it("shows tied and independent candidates, with evidence scoped to each service", () => {
  const observation: InvestigationObservation = {
    evidence_id: "same-id", service: "cart", subject: "Cart.get", signal: "error_rate",
    source: "metrics", at: null, value: 2, baseline: 0,
  };
  const onFocusEvidence = vi.fn();
  render(<InvestigationPanel
    result={{
      findings: [], observations: [observation],
      cross_service: {
        services: [
          {
            service: "cart", original_rank: 2, rank: 1, role: "upstream", onset: null,
            findings: [], observations: [observation],
            code_correlations: [{
              file: "cart/service.py", function: "Cart.get",
              before_sha: "a".repeat(40), after_sha: "b".repeat(40),
              changed_lines: [{ old: [3, 4], new: [3, 5] }], evidence_ids: ["same-id"],
            }],
          },
          {
            service: "checkout", original_rank: 1, rank: 1, role: "downstream", onset: null,
            findings: [], observations: [], code_correlations: [],
          },
          {
            service: "billing", original_rank: 3, rank: 3, role: "independent", onset: null,
            findings: [], observations: [{ ...observation, service: "billing", subject: "Charge.run" }],
            code_correlations: [],
          },
        ],
        relations: [{ source: "cart", target: "checkout", reason: "Cart errors started earlier." }],
      },
    }}
    evidenceIds={["same-id"]}
    onFocusEvidence={onFocusEvidence}
    stale={false}
  />);

  expect(screen.getAllByText("Tied rank 1")).toHaveLength(2);
  expect(screen.getByText("independent")).toBeVisible();
  expect(screen.getByText(/Cart errors started earlier/)).toBeVisible();
  expect(screen.getByText("Original investigation evidence").closest("details")).not.toHaveAttribute("open");

  const billing = screen.getByText("Evidence for billing").closest("details")!;
  fireEvent.click(within(billing).getByText("Evidence for billing"));
  fireEvent.click(within(billing).getByText("Observations (1)"));
  expect(within(billing).getByText(/Charge.run/)).toBeVisible();
  expect(within(billing).queryByText(/Cart.get/)).toBeNull();
  expect(within(billing).queryByRole("button", { name: "same-id" })).toBeNull();

  const overlap = screen.getByText("Code and observation overlaps (1)").closest("details")!;
  fireEvent.click(within(overlap).getByText("Code and observation overlaps (1)"));
  expect(within(overlap).getByText("These overlaps indicate correlation only.")).toBeVisible();
  expect(within(overlap).getByText(/cart\/service.py/)).toBeVisible();
  expect(onFocusEvidence).not.toHaveBeenCalled();
});
