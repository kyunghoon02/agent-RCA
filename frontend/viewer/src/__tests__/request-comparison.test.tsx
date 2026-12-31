import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { InvestigationPanel } from "@/components/incident-detail/investigation-panel";

it("shows cohort values and sample limitations inside the service ranking disclosure", async () => {
  render(<InvestigationPanel evidenceIds={[]} onFocusEvidence={vi.fn()} stale={false}
    result={{ findings: [], observations: [], cross_service: {
      relations: [],
      services: [
        {
          service: "api", rank: 1, original_rank: 2, onset: null, role: "",
          findings: [], observations: [], code_correlations: [],
          ranking: {
            score: 3, status: "supported",
            adjustments: [{ reason: "error_request_difference", points: 3 }],
          },
          differential: {
            error: {
              status: "positive", eligible_routes: 1, route_count: 1,
              routes: [{
                control_requests: 10, affected_requests: 5, control_present: 10, affected_present: 5,
                error_rate: {
                  control_samples: 10, affected_samples: 5,
                  control_value: 0, affected_value: 1, eligible: true,
                },
              }],
            },
            latency: {
              status: "insufficient", eligible_routes: 0, route_count: 1,
              routes: [{
                control_requests: 10, affected_requests: 1, control_present: 10, affected_present: 1,
                self_ms: {
                  control_samples: 10, affected_samples: 1,
                  control_value: 5, affected_value: 25, eligible: false,
                },
              }],
            },
          },
        },
      ],
    } }} />);

  const user = userEvent.setup();
  const summary = screen.getByText("순위 근거와 요청 비교");
  expect(summary.closest("details")).not.toHaveAttribute("open");
  await user.click(summary);
  expect(screen.getByText("오류군에서 서비스 오류율 증가 (+3점)")).toBeVisible();
  const [error, latency] = screen.getAllByRole("table");
  expect(within(error).getByRole("columnheader", { name: "정상군" })).toBeVisible();
  expect(within(error).getByRole("columnheader", { name: "오류군" })).toBeVisible();
  expect(within(error).getByText("0% (10건)")).toBeVisible();
  expect(within(error).getByText("100% (5건)")).toBeVisible();
  expect(within(latency).getByRole("columnheader", { name: "지연군" })).toBeVisible();
  expect(within(latency).getByText("25 ms (1건)")).toBeVisible();
  expect(within(latency).getByText("표본 부족")).toBeVisible();
});
