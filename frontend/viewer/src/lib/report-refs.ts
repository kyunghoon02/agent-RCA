import { isGraphEntityRef, type EntityRef, type RcaHypothesis, type RcaReport } from "./types";

function sameItems(left: readonly string[], right: readonly string[]): boolean {
  return left.length === right.length && left.every((item, index) => item === right[index]);
}

/**
 * The stored contract has no observation discriminator. Match the block that
 * sli_hypotheses/apply_sli_assessment write by position, service identity,
 * status and exact evidence/requirement lists. Leave older untyped hypotheses
 * and model hypotheses outside this block eligible for causal display.
 */
export function reportHypothesisGroups(report: RcaReport) {
  const ranked = report.hypotheses
    .filter(({ status }) => status !== "rejected")
    .sort((left, right) => left.rank - right.rank);
  const assessment = report.sli_assessment;
  let observations: RcaHypothesis[] = [];
  if (assessment && !report.root_cause) {
    const hops = assessment.hops.filter(({ status }) =>
      status === "ASSOCIATED" || status === "PROPAGATING").slice(0, 5);
    const changes = new Set(assessment.changes?.map(({ evidence_id }) => evidence_id));
    const expected = hops.length > 0
      ? hops.map(({ service, status, evidence_ids }) => ({
        service,
        evidenceIds: evidence_ids,
        status: assessment.outcome === "TIED_HOPS" && status === "ASSOCIATED"
          && assessment.leading_services.includes(service) ? "competing" : "unresolved",
      }))
      : [{
        service: assessment.entrypoint.service,
        evidenceIds: assessment.evidence_ids.filter((id) => !changes.has(id)),
        status: "unresolved",
      }];
    // Fast-path AMBIGUOUS alone writes the typed competing causes first.
    const ambiguous = report.path === "fast" && ranked[0]?.cause_id && ranked[0].status === "competing";
    const block = ambiguous ? ranked.slice(-expected.length) : ranked.slice(0, expected.length);
    if (block.length === expected.length && block.every((item, index) => {
      const { service, evidenceIds, status } = expected[index];
      const { entity } = item;
      const scope = isGraphEntityRef(entity) ? entity.scope : entity;
      const isService = isGraphEntityRef(entity)
        ? entity.domain === "web-service" && entity.entity_type === "Service"
        : entity.api_version === "v1" && entity.kind === "Service";
      return item.cause_id === null && item.status === status && item.confidence === 0
        && isService && entity.name === service
        && scope?.namespace === assessment.namespace && scope?.cluster_id === assessment.cluster_id
        && sameItems(item.supporting_evidence_ids, evidenceIds)
        && sameItems(item.missing_evidence, assessment.missing_evidence)
        && item.contradicting_evidence_ids.length === 0 && item.reference_document_ids.length === 0;
    })) observations = block;
  }
  const hypotheses = ranked.filter((item) => !observations.includes(item));
  // The deterministic writer's null-cause row records the absence of a
  // matching signature. Older reports without cause_id remain displayable.
  const notes = report.path === "fast" && !report.root_cause
    ? hypotheses.filter((item) => item.cause_id === null && item.status === "unresolved"
      && item.confidence === 0
      && item.supporting_evidence_ids.length === 0 && item.contradicting_evidence_ids.length === 0
      && item.reference_document_ids.length === 0)
    : [];
  return { hypotheses: hypotheses.filter((item) => !notes.includes(item)), observations, notes };
}

/**
 * Evidence IDs a Report actually references.
 *
 * Mirrors `report_evidence_ids` in src/incident_platform/repository.py so the
 * Viewer's idea of "cited" matches the backend's.
 */
export function reportEvidenceIds(report: RcaReport): string[] {
  const ids = new Set<string>();
  for (const id of report.root_cause?.supporting_evidence_ids ?? []) ids.add(id);
  for (const hypothesis of report.hypotheses) {
    for (const id of hypothesis.supporting_evidence_ids) ids.add(id);
    for (const id of hypothesis.contradicting_evidence_ids) ids.add(id);
  }
  for (const candidate of report.fault_localization?.candidates ?? []) {
    for (const id of candidate.evidence_ids) ids.add(id);
  }
  for (const id of report.sli_assessment?.evidence_ids ?? []) ids.add(id);
  for (const hop of report.sli_assessment?.hops ?? []) {
    for (const id of hop.evidence_ids) ids.add(id);
  }
  return [...ids].sort();
}

/** Missing-Evidence descriptions the Report recorded, deduplicated. */
export function reportMissingEvidence(report: RcaReport): string[] {
  return missingRequirements(report.hypotheses);
}

function missingRequirements(hypotheses: readonly RcaHypothesis[]): string[] {
  const missing = new Set<string>();
  for (const hypothesis of hypotheses) {
    for (const entry of hypothesis.missing_evidence) missing.add(entry);
  }
  return [...missing];
}

/** Compare stored references within one Report, never infer identity from rank/name alone. */
function sameReportEntity(left: EntityRef, right: EntityRef): boolean {
  if (isGraphEntityRef(left) || isGraphEntityRef(right)) {
    return isGraphEntityRef(left) && isGraphEntityRef(right)
      && left.entity_id === right.entity_id
      && left.entity_type === right.entity_type
      && left.domain === right.domain;
  }
  return left.cluster_id === right.cluster_id
    && left.api_version === right.api_version
    && left.kind === right.kind
    && left.namespace === right.namespace
    && left.name === right.name
    && left.uid === right.uid;
}

/**
 * These are missing proof requirements, not absent Evidence objects or failed
 * collectors. null means no exact selected-cause match (including legacy
 * Reports without cause_id), not zero requirements. Other hypotheses cannot
 * invalidate or promote the stored Report outcome.
 */
export function reportRequirementGaps(report: RcaReport): {
  selected: string[] | null;
  other: string[];
} {
  const root = report.root_cause;
  const { hypotheses } = reportHypothesisGroups(report);
  const selected = root?.cause_id
    ? hypotheses.filter((hypothesis) =>
      hypothesis.cause_id === root.cause_id
      && sameReportEntity(hypothesis.entity, root.entity))
    : [];
  return {
    selected: selected.length > 0 ? missingRequirements(selected) : null,
    other: missingRequirements(hypotheses.filter((item) => !selected.includes(item))),
  };
}
