import { fireEvent, render, screen, within } from "@testing-library/react";

import { InvestigationPanel } from "@/components/incident-detail/investigation-panel";
import type { InvestigationObservation, MemoryGuidance } from "@/lib/investigation";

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
