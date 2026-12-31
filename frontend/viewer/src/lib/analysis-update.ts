import type { AnalysisUpdate, ReportBundle } from "@/lib/types";

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.trim().length > 0;
}

function isCandidate(value: unknown): value is AnalysisUpdate["cause_candidates"][number] {
  return isRecord(value) &&
    isNonEmptyString(value.resource) &&
    isNonEmptyString(value.family) &&
    isNonEmptyString(value.level) &&
    Array.isArray(value.support_ids) &&
    value.support_ids.every(isNonEmptyString);
}

export function readAnalysisUpdate(
  value: unknown,
  reports: readonly ReportBundle[],
): AnalysisUpdate | undefined {
  const report = reports[0]?.report;
  if (!report || report.root_cause || !isRecord(value)) return;

  const { report_id, status, cause_candidates, stop_reason } = value;
  if (!isNonEmptyString(report_id) || report_id !== report.report_id) return;
  if (status !== "confirmed" && status !== "suspected" && status !== "inconclusive") return;
  if (!Array.isArray(cause_candidates) || !cause_candidates.every(isCandidate)) return;
  if (stop_reason !== null && !isNonEmptyString(stop_reason)) return;
  if (status === "confirmed") {
    const [candidate] = cause_candidates;
    if (cause_candidates.length !== 1 || candidate.level !== "confirmed" || candidate.support_ids.length === 0) return;
  } else {
    if (cause_candidates.some(({ level }) => level === "confirmed")) return;
    if (status === "suspected" && !cause_candidates.some(({ support_ids }) => support_ids.length > 0)) return;
  }

  return { report_id, status, cause_candidates, stop_reason };
}
