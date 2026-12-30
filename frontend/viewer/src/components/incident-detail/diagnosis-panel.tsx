"use client";

import { EntityRefLabel } from "@/components/entity-ref";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { AgentRuntimeBadge, RcaOutcomeBadge } from "@/components/status";
import type { Diagnosis } from "@/lib/diagnosis";
import { formatTimestamp } from "@/lib/format";
import { proseItems, proseText, type ProseLanguage } from "@/lib/report-language";
import { reportEvidenceIds, reportHypothesisGroups, reportRequirementGaps } from "@/lib/report-refs";
import type { Incident, IncidentWorkState, ReportBundle, SliComparison } from "@/lib/types";

const IMPACT_STATUS: Record<SliComparison["status"], string> = {
  DEGRADED: "Regression measured",
  NOT_DEGRADED: "No sustained regression detected",
  INSUFFICIENT_DATA: "Insufficient telemetry to compare",
};

function sliValue(value: number | null, unit: SliComparison["unit"]): string {
  if (value === null) return "Unavailable";
  return unit === "ratio" ? `${(value * 100).toFixed(2)}%` : `${value.toFixed(1)} ms`;
}

export function DiagnosisPanel({
  incident,
  work,
  reports,
  diagnosis,
  language = "en",
  onOpenReport,
  onFocusEvidence,
}: {
  incident: Incident;
  work: IncidentWorkState | null;
  reports: readonly ReportBundle[];
  diagnosis: Diagnosis;
  language?: ProseLanguage;
  onOpenReport?: () => void;
  onFocusEvidence: (evidenceId: string) => void;
}) {
  const report = reports.at(0)?.report;
  const assessment = report?.sli_assessment;
  const impact = assessment?.impact;
  const entrypoint = assessment?.entrypoint ?? report?.fault_localization?.alerting_api;
  const root = report?.root_cause;
  const confirmed = diagnosis.outcome === "PROVEN" && Boolean(root);
  const hypothesis = report ? reportHypothesisGroups(report).hypotheses.at(0) : undefined;
  const candidates = report?.fault_localization?.candidates ?? [];
  const firstRank = Math.min(...candidates.map(({ rank }) => rank));
  const leadingServices = candidates.length
    ? candidates.filter(({ rank }) => rank === firstRank).map(({ api }) => api.service)
    : assessment?.leading_services ?? [];
  const missingServices = [...new Set([
    ...(assessment?.hops ?? []).filter(({ status }) => status === "INSUFFICIENT_DATA").map(({ service }) => service),
    ...(impact?.status === "INSUFFICIENT_DATA" && entrypoint ? [entrypoint.service] : []),
  ])];
  const nextChecks = [...new Set([
    ...(!confirmed && hypothesis
      ? proseItems(hypothesis.missing_evidence, hypothesis.missing_evidence_ko, language)
      : []),
    ...(!confirmed ? assessment?.missing_evidence ?? [] : []),
    ...(report ? proseItems(report.remediation.verification_conditions, report.remediation.verification_conditions_ko, language) : []),
  ])];
  const firstCheck = nextChecks.at(0) ?? (missingServices.length
    ? `Collect usable SLI samples for ${missingServices.join(", ")}.`
    : report ? "No verification condition recorded." : "Review Evidence as collection progresses.");
  const citedIds = report ? reportEvidenceIds(report) : [];
  const gaps = report ? reportRequirementGaps(report) : null;

  return (
    <Card className="overflow-hidden text-sm">
      <div className="grid lg:grid-cols-[1fr_1.2fr_1fr] lg:divide-x lg:divide-border">
        <section className="min-w-0 px-4 py-3">
          <h2 className="font-semibold">User impact</h2>
          {entrypoint && <p className="mt-1 break-words text-xs text-muted-foreground">{entrypoint.service} · {entrypoint.operation}</p>}
          {impact ? (
            <>
              <p className="mt-1 tabular">
                {impact.kind === "failure_rate" ? "Error rate" : "Latency"}{" "}
                {impact.status !== "INSUFFICIENT_DATA" && (
                  <strong>
                    {sliValue(impact.baseline_value, impact.unit)} → {sliValue(impact.incident_value, impact.unit)}
                  </strong>
                )}
              </p>
              <p className="text-xs text-muted-foreground">
                {impact.status !== "INSUFFICIENT_DATA" && "Baseline → incident · "}
                {IMPACT_STATUS[impact.status]}
              </p>
              <p className="mt-1 tabular text-xs">SLI onset {impact.onset_at ? formatTimestamp(impact.onset_at) : "not established"}</p>
            </>
          ) : (
            <p className="mt-1 text-muted-foreground">No entry API SLI comparison recorded.</p>
          )}
        </section>

        <section className="min-w-0 border-t border-border px-4 py-3 lg:border-t-0">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <h2 className="font-semibold">{confirmed ? "Root cause identified" : diagnosis.title}</h2>
            <RcaOutcomeBadge outcome={diagnosis.outcome} />
            <AgentRuntimeBadge awaiting={diagnosis.awaitingAgentRuntime} />
          </div>
          {root && confirmed ? (
            <>
              <p className="mt-1 break-words">{proseText(root.summary, root.summary_ko, language)}</p>
              <EntityRefLabel entity={root.entity} />
            </>
          ) : report ? (
            <>
              <p className="mt-1 text-xs text-muted-foreground">
                {root ? "The report records a possible cause." : "No root cause was recorded for this Incident."}
              </p>
              {hypothesis ? (
                <div className="mt-1 break-words">
                  <p><strong>Leading hypothesis</strong>{" "}
                    {proseText(hypothesis.summary, hypothesis.summary_ko, language)}
                  </p>
                  <EntityRefLabel entity={hypothesis.entity} />
                </div>
              ) : !root && (
                <p className="mt-1 text-xs text-muted-foreground">No causal hypothesis recorded.</p>
              )}
              {leadingServices.length > 0 && (
                <p className="mt-1 break-words">
                  <strong>Top investigation {leadingServices.length > 1 ? "locations (tied)" : "location"}</strong>{" "}
                  {leadingServices.join(", ")}
                </p>
              )}
            </>
          ) : (
            <p className="mt-1 text-muted-foreground">
              {diagnosis.state === "AGENT_ANALYZING" ? "Analysis is running." : diagnosis.description}
            </p>
          )}
        </section>

        <section className="min-w-0 border-t border-border px-4 py-3 lg:border-t-0">
          <h2 className="font-semibold">Next check</h2>
          {missingServices.length > 0 && (
            <p className="mt-1 break-words"><strong>Insufficient telemetry</strong> {missingServices.join(", ")}</p>
          )}
          <p className="mt-1 break-words">{firstCheck}</p>
          {report && onOpenReport && (
            <Button className="mt-2" variant="outline" size="sm" onClick={onOpenReport}>
              Open RCA Report
            </Button>
          )}
        </section>
      </div>
      <details className="border-t border-border px-4 py-2 text-xs">
        <summary className="cursor-pointer font-medium">Diagnosis details</summary>
        <div className="mt-2 flex flex-wrap gap-x-4 gap-y-2 text-muted-foreground">
          <span>Pipeline <strong>{incident.status}</strong></span>
          <span>Analysis work <strong>{work?.analysis?.state ?? "not enqueued"}</strong></span>
          <span>Frozen Context <strong>{work?.analysis?.context_id ?? report?.context_id ?? "Not recorded"}</strong></span>
          <span>RCA Report <strong>{report?.report_id ?? "Not available"}</strong></span>
          <span>Last update <strong>{formatTimestamp(incident.updated_at)}</strong></span>
        </div>
        {nextChecks.length > 1 && (
          <ul className="mt-2 list-disc space-y-1 pl-4 text-sm">
            {nextChecks.slice(1).map((check) => <li key={check}>{check}</li>)}
          </ul>
        )}
        {report && gaps && (
          <>
            <p className="mt-2">{citedIds.length} Evidence cited</p>
            {(gaps.selected?.length ?? 0) > 0 && (
              <p className="mt-1 text-muted-foreground">The report also lists {gaps.selected?.length} open checks for the recorded cause.</p>
            )}
            {gaps.other.length > 0 && (
              <p className="mt-1 text-muted-foreground">
                {gaps.other.length} open {gaps.other.length === 1 ? "check" : "checks"} for {root ? "alternative hypotheses" : "hypotheses"}.
              </p>
            )}
            <div className="mt-2 flex flex-wrap gap-1.5">
              {citedIds.map((id) => (
                <button key={id} type="button" onClick={() => onFocusEvidence(id)}
                  className="max-w-full break-all rounded border border-border px-1.5 py-1 font-mono hover:bg-accent">
                  {id}
                </button>
              ))}
            </div>
          </>
        )}
      </details>
    </Card>
  );
}
