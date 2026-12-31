import { render, screen, within } from "@testing-library/react";

import { InvestigationPanel } from "@/components/incident-detail/investigation-panel";
import type { InvestigationStatus } from "@/lib/investigation";

const failure: InvestigationStatus = {
  execution: "failed", assessment: "insufficient_evidence",
  queries: null,
  reasons: ["investigation_error", "insufficient_evidence"],
};

it("shows a missing result with an actionable investigation status", () => {
  const missing: InvestigationStatus = {
    execution: "unknown", assessment: "insufficient_evidence", queries: null,
    reasons: ["result_missing", "insufficient_evidence"],
  };
  render(<InvestigationPanel result={null} status={missing} evidenceIds={[]}
    onFocusEvidence={vi.fn()} stale={false} />);

  expect(screen.getByText("조사 결과 없음")).toBeVisible();
  expect(screen.getByText(/결과 저장 상태를 확인하세요/)).toBeVisible();
  expect(screen.getByText("조회 건수 기록 없음")).toBeVisible();
  expect(screen.queryByText("조사 실패")).toBeNull();
});

it("shows an explicit execution error separately from a missing result", () => {
  render(<InvestigationPanel result={null} status={failure} evidenceIds={[]}
    onFocusEvidence={vi.fn()} stale={false} />);

  expect(screen.getByText("조사 실패")).toBeVisible();
  expect(screen.getByText("조사 실행 오류")).toBeVisible();
  expect(screen.queryByText("조사 결과 없음")).toBeNull();
});

it("shows coexisting limits and normal evidence in the corresponding service rows", () => {
  render(<InvestigationPanel evidenceIds={[]} onFocusEvidence={vi.fn()} stale={false}
    result={{ findings: [], observations: [], cross_service: {
      relations: [],
      services: [
        {
          service: "api", rank: 1, original_rank: 1, onset: null, role: "",
          findings: [], observations: [], code_correlations: [],
          status: {
            execution: "partial", assessment: "anomaly_observed",
            queries: { success: 1, failure: 1, missing: 1 },
            reasons: ["query_failure", "telemetry_missing", "time_budget"],
          },
        },
        {
          service: "cache", rank: 2, original_rank: 2, onset: null, role: "",
          findings: [], observations: [], code_correlations: [],
          status: { execution: "completed", assessment: "normal_observed", queries: null, reasons: [] },
        },
      ],
    } }} />);
  const api = within(screen.getByText("api").closest("li")!);
  expect(api.getByText("일부 조회 성공")).toBeVisible();
  expect(api.getByText("이상 관측")).toBeVisible();
  expect(api.getByText("계측 누락")).toBeVisible();
  expect(api.getByText("시간 한도 소진")).toBeVisible();
  expect(api.getByText("조회 성공 1건 · 실패 1건 · 누락 1건")).toBeVisible();
  expect(within(screen.getByText("cache").closest("li")!).getByText("관측 지표 정상 확인")).toBeVisible();
});
