import { beforeEach, describe, expect, it } from "vitest";
import { FixtureViewerAdapter } from "@/lib/adapter/fixture-adapter";
import { reportEvidenceIds, reportHypothesisGroups, reportRequirementGaps } from "@/lib/report-refs";
import type { EntityRef, RcaHypothesis, RcaReport } from "@/lib/types";

let report: RcaReport;

beforeEach(async () => {
  const detail = await new FixtureViewerAdapter().getIncidentDetail("inc-checkout-0001");
  report = structuredClone(detail.reports[0].report);
  report.root_cause!.cause_id = "kubernetes.missing-configmap";
  report.hypotheses[0].cause_id = "kubernetes.missing-configmap";
  report.hypotheses[1].status = "unresolved";
  report.hypotheses[2].status = "unresolved";
  report.hypotheses[1].missing_evidence = ["alternative proof", "alternative proof"];
  report.hypotheses[2].missing_evidence = ["alternative proof", "another requirement"];
});

describe("Report Evidence references", () => {
  it("includes Evidence cited only by the SLI assessment", async () => {
    const before = reportEvidenceIds(report);
    const detail = await new FixtureViewerAdapter().getIncidentDetail("inc-frontend-0003");
    const assessment = detail.reports[0].report.sli_assessment!;
    report.sli_assessment = {
      ...assessment,
      evidence_ids: ["ev-sli-entrypoint"],
      hops: [{ ...assessment.hops[0], evidence_ids: ["ev-sli-hop"] }],
    };
    expect(reportEvidenceIds(report)).toEqual(
      [...before, "ev-sli-entrypoint", "ev-sli-hop"].sort(),
    );
  });
});

describe("Report requirement gaps", () => {
  it("deduplicates within each group without changing stored conclusions", () => {
    report.hypotheses[0].missing_evidence = ["selected proof", "selected proof"];
    const before = structuredClone(report);
    expect(reportRequirementGaps(report)).toEqual({
      selected: ["selected proof"], other: ["alternative proof", "another requirement"],
    });
    expect(report).toEqual(before);
  });

  it("matches cause and entity, not rank or array position", () => {
    report.hypotheses[0].rank = 3;
    report.hypotheses.reverse();
    expect(reportRequirementGaps(report).selected).toEqual([]);
    report.hypotheses[2].cause_id = "kubernetes.image-pull-failure";
    expect(reportRequirementGaps(report).selected).toBeNull();
  });

  it.each([
    { cluster_id: "other-cluster" }, { uid: "replacement-uid" },
    { namespace: "other-namespace" }, { kind: "Pod" }, { name: "other-name" },
    { api_version: "other/v1" },
  ])("does not match a different Kubernetes reference: %j", (difference) => {
    report.hypotheses[0].entity = { ...report.hypotheses[0].entity, ...difference } as EntityRef;
    expect(reportRequirementGaps(report).selected).toBeNull();
  });

  it("matches graph identity but never falls back to a shared display name", () => {
    const entity: EntityRef = {
      entity_id: "entity-fixture", entity_type: "k8s.pod", domain: "kubernetes",
      name: "same-name", scope: { cluster_id: "fixture-cluster" },
      external_ref: "fixture-uid", exists: true,
    };
    report.root_cause!.entity = entity;
    report.hypotheses[0].entity = { ...entity };
    expect(reportRequirementGaps(report).selected).toEqual([]);
    report.hypotheses[0].entity = { ...entity, entity_id: "other-entity" };
    expect(reportRequirementGaps(report).selected).toBeNull();
  });

  it("leaves selected requirements unknown for legacy or unmatched Reports", () => {
    delete report.root_cause!.cause_id;
    expect(reportRequirementGaps(report).selected).toBeNull();
  });

  it("keeps ABSTAIN requirements unselected, even with a ranked hypothesis", () => {
    report.root_cause = null;
    report.status = "inconclusive";
    report.hypotheses[0].missing_evidence = ["selected proof"];
    expect(reportRequirementGaps(report)).toEqual({
      selected: null, other: ["selected proof", "alternative proof", "another requirement"],
    });
    expect(report.status).toBe("inconclusive");
    expect(report.root_cause).toBeNull();
  });
});

describe("Stored hypothesis provenance", () => {
  it("keeps fast-path competing causes ahead of tied SLI observations", async () => {
    const detail = await new FixtureViewerAdapter().getIncidentDetail("inc-frontend-0003");
    const assessment = detail.reports[0].report.sli_assessment!;
    const hop = { ...assessment.hops[0], status: "ASSOCIATED" as const };
    report.root_cause = null;
    report.path = "fast";
    report.sli_assessment = { ...assessment, outcome: "TIED_HOPS", leading_services: [hop.service], hops: [hop] };
    const cause: RcaHypothesis = { ...report.hypotheses[0], confidence: 1, status: "competing" };
    const otherCause: RcaHypothesis = { ...cause, rank: 2, cause_id: "kubernetes.image-pull-failure" };
    const observation: RcaHypothesis = {
      ...cause,
      rank: 3,
      cause_id: null,
      confidence: 0,
      entity: {
        domain: "web-service",
        entity_type: "Service",
        entity_id: "ent-hop",
        external_ref: null,
        name: hop.service,
        exists: true,
        scope: { cluster_id: assessment.cluster_id, namespace: assessment.namespace },
      },
      supporting_evidence_ids: hop.evidence_ids,
      contradicting_evidence_ids: [],
      reference_document_ids: [],
      missing_evidence: assessment.missing_evidence,
    };
    report.hypotheses = [observation, otherCause, cause];
    expect(reportHypothesisGroups(report)).toEqual({ hypotheses: [cause, otherCause], observations: [observation], notes: [] });
    expect(reportRequirementGaps(report).other).not.toContain(assessment.missing_evidence[0]);
  });

  it("keeps old untyped hypotheses eligible even at zero confidence", () => {
    const original = report.hypotheses[0];
    report.root_cause = null;
    report.path = "fast";
    report.hypotheses = [original];
    delete original.cause_id;
    original.confidence = 0;
    original.status = "unresolved";
    expect(reportHypothesisGroups(report).hypotheses).toEqual([original]);
  });
});
