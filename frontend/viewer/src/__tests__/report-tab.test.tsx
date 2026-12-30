import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ReportTab } from "@/components/incident-detail/tabs/report-tab";
import { WorkQueueCards } from "@/components/incident-detail/work-queue-cards";
import { FixtureViewerAdapter } from "@/lib/adapter/fixture-adapter";
import { isWaitingForAgentRuntime } from "@/lib/work";

const adapter = new FixtureViewerAdapter();

async function load(incidentId: string) {
  const [detail, work] = await Promise.all([
    adapter.getIncidentDetail(incidentId),
    adapter.getIncidentWorkState(incidentId),
  ]);
  return { detail, work };
}

function renderReport(
  detail: Awaited<ReturnType<typeof adapter.getIncidentDetail>>,
  work: Awaited<ReturnType<typeof adapter.getIncidentWorkState>> | null,
) {
  return render(
    <ReportTab
      incident={detail.incident}
      reports={detail.reports}
      agentRuns={detail.agent_runs}
      work={work}
      onFocusEvidence={() => {}}
    />,
  );
}

it("shows stored SLI observations with their rank and Evidence outside the causal list", async () => {
  const { detail, work } = await load("inc-frontend-0003");
  const report = detail.reports[0].report;
  const assessment = report.sli_assessment!;
  const [cause, rejected] = report.hypotheses;
  const [hop] = assessment.hops;
  assessment.outcome = "ASSOCIATED_HOP";
  assessment.leading_services = [hop.service];
  assessment.hops = [{ ...hop, status: "ASSOCIATED" }];
  const observation = {
    ...cause,
    cause_id: null,
    confidence: 0,
    summary: "Cart latency tracked the entrypoint.",
    entity: {
      kind: "Service",
      api_version: "v1",
      cluster_id: assessment.cluster_id,
      namespace: assessment.namespace,
      name: hop.service,
      exists: true,
      uid: null,
    },
    supporting_evidence_ids: hop.evidence_ids,
    missing_evidence: assessment.missing_evidence,
  };
  report.hypotheses = [observation, rejected, { ...cause, rank: 3 }];

  renderReport(detail, work);
  const causal = within(screen.getByRole("heading", { name: "Ranked causal hypotheses (1)" }).parentElement!);
  expect(causal.getByText(cause.summary)).toBeVisible();
  expect(causal.getByText("#3")).toBeVisible();
  expect(causal.queryByText(observation.summary)).toBeNull();
  expect(screen.queryByText(rejected.summary)).toBeNull();
  const sli = within(screen.getByText(observation.summary).parentElement!);
  expect(sli.getByText("SLI observation")).toBeVisible();
  expect(sli.getByText("#1")).toBeVisible();
  expect(sli.getByRole("button", { name: hop.evidence_ids[0] })).toBeVisible();
  expect(sli.queryByText(/confidence/i)).toBeNull();
});

describe("Past Incidents", () => {
  const heading = "Similar past Incidents (reference only)";
  const past = {
    reference_document_id: "ref-past-case-0001",
    title: "Database pool was exhausted",
    is_evidence: false as const,
    incident_id: "inc-past-case-0001",
    cluster_id: "single-host",
    namespace: "app",
    service: "app-server",
    occurred_at: "2026-11-03T02:10:00Z",
    reviewed_at: "2026-11-04T01:00:00Z",
    outcome: "unresolved" as const,
  };

  it("lists a reviewed case as a reference without an Evidence or action control", async () => {
    const { detail, work } = await load("inc-frontend-0003");
    detail.reports[0].report.past_incidents = [past];
    renderReport(detail, work);

    const section = within(screen.getByRole("heading", { name: heading }).parentElement!);
    expect(section.getByText(past.title)).toBeVisible();
    expect(section.getByText(/Not Evidence for this Incident/)).toBeVisible();
    expect(section.getByText(/Past outcome: unresolved/)).toBeVisible();
    expect(section.queryByRole("button")).toBeNull();
    // The case changes nothing about the conclusion.
    expect(screen.getByText("No root cause was stated for this Incident.")).toBeVisible();
    expect(screen.getAllByText(past.title)).toHaveLength(1);
  });

  it.each([undefined, []])("shows no section when the Report carries %j", async (value) => {
    const { detail, work } = await load("inc-frontend-0003");
    detail.reports[0].report.past_incidents = value;
    renderReport(detail, work);
    expect(screen.queryByText(heading)).toBeNull();
  });
});

describe("Agent-disabled empty state", () => {
  it("derives the waiting state from an unclaimed analysis work item", async () => {
    const { detail, work } = await load("inc-cartservice-0002");
    expect(detail.incident.status).toBe("ANALYZING");
    expect(work.analysis?.state).toBe("READY");
    expect(isWaitingForAgentRuntime(detail.incident, work)).toBe(true);
  });

  it("shows the Agent-runtime message instead of a Report", async () => {
    const { detail, work } = await load("inc-cartservice-0002");
    renderReport(detail, work);

    // Copy is now the shared diagnosis wording, which names the queue state
    // rather than asserting anything about a runtime being "disabled".
    expect(screen.getByText("Waiting for Agent runtime")).toBeInTheDocument();
    expect(
      screen.getByText(/no Agent runtime has claimed this analysis work/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/ctx-cart-0002/)).toBeInTheDocument();
    expect(screen.getByText(/This is a waiting state, not a failure/)).toBeInTheDocument();
  });

  it("presents the waiting work card without failure styling", async () => {
    const { detail, work } = await load("inc-cartservice-0002");
    const { container } = render(
      <WorkQueueCards incident={detail.incident} work={work} isLoading={false} />,
    );

    expect(screen.getByText("Waiting for Agent runtime")).toBeInTheDocument();
    // The waiting notice must not borrow the critical (error) surface.
    expect(container.querySelector(".bg-status-critical-surface")).toBeNull();
  });

  it("does not claim to be waiting once a worker has claimed the item", async () => {
    const { detail, work } = await load("inc-checkout-0001");
    expect(isWaitingForAgentRuntime(detail.incident, work)).toBe(false);
  });
});

describe("ABSTAIN report", () => {
  it("labels an inconclusive report with no root cause as ABSTAIN", async () => {
    const { detail, work } = await load("inc-frontend-0003");
    renderReport(detail, work);

    expect(screen.getAllByText("ABSTAIN").length).toBeGreaterThan(0);
    expect(screen.getByText("The Agent abstained")).toBeInTheDocument();
    expect(
      screen.getByText(/This is the intended outcome of the Evidence gate, not an error/),
    ).toBeInTheDocument();
  });

  it("states plainly that no root cause was given, and why", async () => {
    const { detail, work } = await load("inc-frontend-0003");
    renderReport(detail, work);

    expect(
      screen.getByText("No root cause was stated for this Incident."),
    ).toBeInTheDocument();
    expect(screen.getByText(/trace-summary for the 22:38Z window/)).toBeInTheDocument();
  });

  it("marks the Report read-only and offers no remediation control", async () => {
    const { detail, work } = await load("inc-frontend-0003");
    const { container } = renderReport(detail, work);

    expect(screen.getByText("read-only")).toBeInTheDocument();
    expect(
      screen.getByText("Suggestions only. This Viewer cannot apply any of them."),
    ).toBeInTheDocument();

    // No control anywhere in the Report may offer to act on the cluster.
    const actions = [...container.querySelectorAll("button")].map(
      (button) => button.textContent?.toLowerCase() ?? "",
    );
    for (const verb of ["restart", "rollback", "apply", "remediate", "execute", "delete"]) {
      expect(actions.some((label) => label.includes(verb))).toBe(false);
    }
  });
});

describe("Symptom and fault localization", () => {
  async function loadLocalized(
    localization: NonNullable<
      Awaited<ReturnType<typeof load>>["detail"]["reports"][number]["report"]["fault_localization"]
    > | null,
  ) {
    const { detail, work } = await load("inc-frontend-0003");
    const [bundle] = detail.reports;
    return {
      work,
      detail: {
        ...detail,
        reports: [
          {
            ...bundle,
            report: {
              ...bundle.report,
              schema_version: "1.3.0" as const,
              symptom: { sli: "latency" as const },
              fault_localization: localization,
            },
          },
        ],
      },
    };
  }

  const ranked = {
    method: "krca-api-propagation" as const,
    alerting_api: { service: "frontend", operation: "POST /cart/checkout" },
    status: "TOP_N_READY" as const,
    candidates: [
      {
        rank: 1,
        entity: null,
        api: { service: "checkoutservice", operation: "PlaceOrder" },
        score: 0.93,
        failure_rate_score: 0,
        latency_score: 0.93,
        path: ["frontend::POST /cart/checkout", "checkoutservice::PlaceOrder"],
        evidence_ids: ["ev-frontend-5xx-01"],
      },
    ],
  };

  it("shows the ranked service next to an abstention without calling it a cause", async () => {
    const { detail, work } = await loadLocalized(ranked);
    renderReport(detail, work);

    expect(screen.getByText("The Agent abstained")).toBeInTheDocument();
    expect(
      screen.getByText("No root cause was stated for this Incident."),
    ).toBeInTheDocument();
    expect(screen.getByText("Latency")).toBeInTheDocument();
    expect(screen.getByText("checkoutservice")).toBeInTheDocument();
    expect(screen.getByText(/Score 0\.93 · error rate 0\.00 · latency 0\.93/)).toBeInTheDocument();
    expect(
      screen.getByText("frontend::POST /cart/checkout → checkoutservice::PlaceOrder"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/The rankings guide investigation/),
    ).toBeInTheDocument();
    expect(
      screen.getByText("No Entity for this service in the Frozen Context."),
    ).toBeInTheDocument();
  });

  it("opens the Evidence a candidate was ranked from", async () => {
    const { detail, work } = await loadLocalized(ranked);
    const focused: string[] = [];
    render(
      <ReportTab
        incident={detail.incident}
        reports={detail.reports}
        agentRuns={detail.agent_runs}
        work={work}
        onFocusEvidence={(id) => focused.push(id)}
      />,
    );

    const section = screen.getByText("Investigation locations").closest("section");
    section?.querySelector("button")?.click();

    expect(focused).toEqual(["ev-frontend-5xx-01"]);
  });

  it("lists what changed around the regression and opens its Evidence", async () => {
    const { detail, work } = await loadLocalized(ranked);
    const change = {
      service: "frontend",
      source: "prometheus" as const,
      change_id: "resident_memory",
      unit: "bytes",
      baseline_value: 4e8,
      incident_value: 9e8,
      onset_at: "2026-01-01T00:00:00Z",
      onset_offset_seconds: -75,
      reason_codes: [] as string[],
      evidence_id: "ev-frontend-memory-01",
    };
    detail.reports[0].report.sli_assessment = {
      ...detail.reports[0].report.sli_assessment!,
      evidence_ids: [change.evidence_id],
      hops: [],
      changes: [
        change,
        {
          ...change,
          source: "logs" as const,
          change_id: "connection-refused",
          unit: "per_minute",
          baseline_value: 0,
          incident_value: 60.04,
          onset_offset_seconds: 0,
          reason_codes: ["NO_BASELINE_LOG_LINES"],
        },
      ],
    };
    const focused: string[] = [];
    render(
      <ReportTab
        incident={detail.incident}
        reports={detail.reports}
        agentRuns={detail.agent_runs}
        work={work}
        onFocusEvidence={(id) => focused.push(id)}
      />,
    );

    const section = screen.getByText("Changes around the regression").closest("section");
    expect(section).toHaveTextContent("resident_memory381.5 MiB → 858.3 MiB75s before SLI onset");
    expect(section).toHaveTextContent("connection-refused0/min → 60.04/minAt SLI onset");
    expect(screen.getAllByText("No logs in baseline window")).toHaveLength(1);
    expect(section).toHaveTextContent("Causal confirmation requires direct Evidence");
    section?.querySelector("button")?.click();
    expect(focused).toEqual([change.evidence_id]);
  });

  it("shows comparisons that could not be made beside a proven root cause", async () => {
    const { detail, work } = await loadLocalized(ranked);
    const missing = "Usable data for frontend resident_memory: QUERY_FAILED";
    const report = detail.reports[0].report;
    report.root_cause = {
      summary: "Proven elsewhere.",
      entity: report.hypotheses[0].entity,
      supporting_evidence_ids: [],
      reference_document_ids: [],
    };
    report.sli_assessment = {
      ...report.sli_assessment!,
      evidence_ids: [],
      hops: [],
      changes: [],
      incomplete_changes: [missing],
    };
    renderReport(detail, work);
    const section = screen.getByText("Changes around the regression").closest("section");
    expect(section).toHaveTextContent("No change was detected in the comparisons completed.");
    expect(section).toHaveTextContent(`Incomplete comparisons${missing}`);
  });

  it("omits the section for Reports without changes", async () => {
    const { detail, work } = await loadLocalized(ranked);
    renderReport(detail, work);
    expect(screen.queryByText("Changes around the regression")).not.toBeInTheDocument();
  });

  it("says so when no downstream service stood out or no ranking exists", async () => {
    const calm = await loadLocalized({
      ...ranked,
      status: "NO_SUSPICIOUS_DOWNSTREAM",
      candidates: [],
    });
    const { unmount } = renderReport(calm.detail, calm.work);
    expect(
      screen.getByText(/No instrumented downstream call was ranked/),
    ).toBeInTheDocument();
    unmount();

    const none = await loadLocalized(null);
    renderReport(none.detail, none.work);
    expect(screen.getByText(/No ranking is available/)).toBeInTheDocument();
  });

  describe("for a service-adapter Incident", () => {
    const associated = (rank: number, service: string, score: number) => ({
      rank,
      entity: null,
      api: { service, operation: "POST /charges" },
      score,
      path: ["storefront::POST /orders", `${service}::POST /charges`],
      evidence_ids: ["ev-frontend-5xx-01"],
    });
    const association = {
      method: "sli-association" as const,
      alerting_api: { service: "storefront", operation: "POST /orders" },
      status: "TOP_N_READY" as const,
      candidates: [associated(1, "payments", 0.99), associated(2, "orders", 0.97)],
    };

    it("explains the comparison and shows one correlation per service", async () => {
      const { detail, work } = await loadLocalized(association);
      renderReport(detail, work);

      expect(
        screen.getByText(/Ranked by how closely the service regression tracked the alerting API/),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/The rankings guide investigation/),
      ).toBeInTheDocument();
      expect(screen.getByText("Correlation 0.99")).toBeInTheDocument();
      expect(screen.queryByText(/Score /)).toBeNull();
      expect(screen.queryByText(/tied/)).toBeNull();
    });

    it("marks services that share a rank instead of implying an order", async () => {
      const { detail, work } = await loadLocalized({
        ...association,
        candidates: [
          associated(1, "inventory", 0.99),
          associated(1, "payments", 0.99),
          associated(3, "orders", 0.97),
        ],
      });
      renderReport(detail, work);

      const locations = within(screen.getByRole("heading", { name: "Investigation locations" }).parentElement!);
      expect(locations.getAllByText(/^#1 \(tied\)$/)).toHaveLength(2);
      expect(locations.getByText("#3")).toBeInTheDocument();
    });

    it.each([
      ["NO_SLI_REGRESSION" as const, /did not show a sustained regression/],
      ["INSUFFICIENT_TELEMETRY" as const, /had insufficient telemetry for a baseline comparison/],
    ])("says why nothing was ranked for %s", async (status, message) => {
      const { detail, work } = await loadLocalized({
        ...association,
        status,
        candidates: [],
      });
      renderReport(detail, work);

      expect(screen.getByText(message)).toBeInTheDocument();
    });
  });

  it("adds nothing to a Report written before the localized contract", async () => {
    const { detail, work } = await load("inc-frontend-0003");
    delete detail.reports[0].report.symptom;
    delete detail.reports[0].report.fault_localization;
    delete detail.reports[0].report.sli_assessment;
    renderReport(detail, work);
    expect(screen.queryByText("Investigation locations")).toBeNull();
  });
});

describe("Language of the analysis sentences", () => {
  async function loadBilingual() {
    const { detail, work } = await load("inc-frontend-0003");
    const [bundle] = detail.reports;
    const [first, ...rest] = bundle.report.hypotheses;
    return {
      work,
      original: first.summary,
      detail: {
        ...detail,
        reports: [
          {
            ...bundle,
            report: {
              ...bundle.report,
              schema_version: "1.3.0" as const,
              symptom: { sli: "unspecified" as const },
              fault_localization: null,
              hypotheses: [{ ...first, summary_ko: "첫 번째 가설의 한글 문장입니다." }, ...rest],
              limitations: ["Only the frozen Context was used."],
              limitations_ko: ["고정된 Context만 사용했습니다."],
            },
          },
        ],
      },
    };
  }

  it("shows Korean sentences first and the original for fields without one", async () => {
    const { detail, work } = await loadBilingual();
    renderReport(detail, work);

    expect(screen.getByRole("button", { name: "한국어" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByText("첫 번째 가설의 한글 문장입니다.")).toBeInTheDocument();
    expect(screen.getByText("고정된 Context만 사용했습니다.")).toBeInTheDocument();
    // Verification conditions carry no Korean rendering in this Report.
    for (const condition of detail.reports[0].report.remediation.verification_conditions) {
      expect(screen.getByText(condition)).toBeInTheDocument();
    }
  });

  it("switches every sentence back to the original", async () => {
    const { detail, work, original } = await loadBilingual();
    renderReport(detail, work);

    fireEvent.click(screen.getByRole("button", { name: "English" }));

    expect(screen.getByRole("button", { name: "English" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByText(original)).toBeInTheDocument();
    expect(screen.getByText("Only the frozen Context was used.")).toBeInTheDocument();
    expect(screen.queryByText("첫 번째 가설의 한글 문장입니다.")).toBeNull();
  });

  it("offers no language choice when the Report has only the original", async () => {
    const { detail, work } = await load("inc-frontend-0003");
    renderReport(detail, work);

    expect(screen.queryByRole("button", { name: "한국어" })).toBeNull();
    expect(
      screen.getByText(detail.reports[0].report.hypotheses[0].summary),
    ).toBeInTheDocument();
  });
});

describe("Report unavailable states", () => {
  it("explains a FAILED Incident that never reached analysis", async () => {
    const { detail, work } = await load("inc-payment-0005");
    renderReport(detail, work);
    expect(
      screen.getByText("No Report — the Incident failed before analysis"),
    ).toBeInTheDocument();
  });

  it("explains a PARTIAL Incident whose Context was never analysed", async () => {
    const { detail, work } = await load("inc-rediscart-0004");
    renderReport(detail, work);
    expect(
      screen.getByText("No Report — the Incident ended as PARTIAL"),
    ).toBeInTheDocument();
  });

  it.each([
    "agent-rca-draft.schema.json",
    "agent-rca-draft-v1.2.schema.json",
    "agent-rca-draft-v1.3.schema.json",
  ] as const)("shows privacy-safe draft contract coordinates of %s", async (schemaName) => {
    const { detail, work } = await load("inc-frontend-0003");
    const failedRun = {
      ...detail.agent_runs[0],
      status: "GATE_REJECTED" as const,
      reason_code: "GATE_DRAFT_CONTRACT_INVALID" as const,
      contract_failure: {
        schema_name: schemaName,
        instance_pointer: "/hypotheses/0/confidence",
        schema_pointer: "/properties/hypotheses/items/properties/confidence/maximum",
        keyword: "maximum",
        error_count: 1,
      },
    };

    render(
      <ReportTab
        incident={{ ...detail.incident, status: "FAILED" }}
        reports={[]}
        agentRuns={[failedRun]}
        work={work}
        onFocusEvidence={() => {}}
      />,
    );

    expect(screen.getByText(/GATE_DRAFT_CONTRACT_INVALID/)).toBeInTheDocument();
    expect(screen.getByText(new RegExp(schemaName))).toBeInTheDocument();
    expect(screen.getByText(/instance \/hypotheses\/0\/confidence/)).toBeInTheDocument();
    expect(screen.getByText(/keyword maximum/)).toBeInTheDocument();
    expect(
      screen.getByText(/raw model draft, invalid value, and validation message were not stored/i),
    ).toBeInTheDocument();
  });
});

describe("Conclusive report", () => {
  it("shows the root cause, budget and Agent run accounting", async () => {
    const { detail, work } = await load("inc-checkout-0001");
    renderReport(detail, work);

    // Rendered twice by design: the outcome badge and the pipeline-vs-outcome line.
    expect(screen.getAllByText("PROVEN").length).toBeGreaterThan(0);
    expect(screen.getByText(/Deployment revision 8 added an envFrom reference/)).toBeInTheDocument();
    expect(screen.getByText("gpt-4.1-mini")).toBeInTheDocument();
    expect(screen.getByText("arun-checkout-0001")).toBeInTheDocument();
  });
});
