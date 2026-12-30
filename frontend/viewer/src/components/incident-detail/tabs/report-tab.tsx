"use client";

import {
  Archive,
  Ban,
  CheckCircle2,
  CircleSlash,
  FileText,
  History,
  Info,
  Lightbulb,
  Lock,
  MapPin,
  PauseCircle,
  ShieldQuestion,
  XCircle,
} from "lucide-react";
import { useState } from "react";
import dynamic from "next/dynamic";
import { EmptyState } from "@/components/empty-state";
import { EntityRefLabel } from "@/components/entity-ref";
import { Notice } from "@/components/notices";
import { AgentRunStatusBadge, RcaOutcomeBadge } from "@/components/status";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
  formatChangeValue,
  formatMillis,
  formatRatio,
  formatTimestamp,
} from "@/lib/format";
import type {
  AgentRunAudit,
  FaultLocalization,
  FaultLocalizationCandidate,
  Incident,
  IncidentWorkState,
  PastIncidentReference,
  RcaHypothesis,
  ReportBundle,
  ServiceChange,
} from "@/lib/types";
import { deriveDiagnosis, outcomeFromReport } from "@/lib/diagnosis";
import { reportHypothesisGroups } from "@/lib/report-refs";
import {
  hasKoreanProse,
  proseItems,
  proseText,
  type ProseLanguage,
} from "@/lib/report-language";
import { isWaitingForAgentRuntime } from "@/lib/work";
import { cn } from "@/lib/utils";

const HypothesisChart = dynamic(
  () => import("./hypothesis-chart").then((mod) => mod.HypothesisChart),
  { loading: () => <Skeleton className="h-48 w-full" role="status" aria-label="Loading hypothesis chart" /> },
);

const SLI_LABEL: Record<NonNullable<ReportBundle["report"]["symptom"]>["sli"], string> = {
  latency: "Latency",
  "error-rate": "Error rate",
  unspecified: "Unspecified",
};

const LOCALIZATION_EMPTY: Record<FaultLocalization["status"], string> = {
  TOP_N_READY: "No additional locations were ranked.",
  NO_SUSPICIOUS_DOWNSTREAM: "No instrumented downstream call was ranked.",
  DRILLDOWN_BUDGET_EXHAUSTED: "The drilldown reached its limit before ranking a location.",
  NO_SLI_REGRESSION: "The collected samples did not show a sustained regression in the alerted indicator.",
  INSUFFICIENT_TELEMETRY: "The alerting API had insufficient telemetry for a baseline comparison.",
};

const LOCALIZATION_METHOD: Record<FaultLocalization["method"], string> = {
  "krca-api-propagation": "Ranked by propagation of errors and latency from the alerting API.",
  "sli-association": "Ranked by how closely the service regression tracked the alerting API.",
};

const HYPOTHESIS_TONE: Record<
  RcaHypothesis["status"],
  "success" | "warning" | "info" | "neutral"
> = {
  supported: "success",
  competing: "warning",
  unresolved: "info",
  rejected: "neutral",
};

export function ReportTab({
  incident,
  reports,
  agentRuns,
  work,
  languagePreference,
  onLanguageChange,
  onFocusEvidence,
}: {
  incident: Incident;
  reports: ReportBundle[];
  agentRuns: AgentRunAudit[];
  work: IncidentWorkState | null;
  languagePreference?: ProseLanguage;
  onLanguageChange?: (language: ProseLanguage) => void;
  onFocusEvidence: (evidenceId: string) => void;
}) {
  const bundle = reports.at(0);
  const [chosenLanguage, setChosenLanguage] = useState<ProseLanguage>("ko");

  if (!bundle) {
    return (
      <ReportUnavailable incident={incident} work={work} agentRuns={agentRuns} />
    );
  }

  const report = bundle.report;
  const { hypotheses, observations, notes } = reportHypothesisGroups(report);
  // Korean is the default reading language, but only where the Report has it.
  const bilingual = hasKoreanProse(report);
  const language: ProseLanguage = bilingual ? languagePreference ?? chosenLanguage : "en";
  const run = agentRuns.find((item) => item.context_id === report.context_id) ?? agentRuns.at(0);
  const outcome = outcomeFromReport(bundle);
  const isAbstain = outcome === "ABSTAIN";

  return (
    <div className="flex flex-col gap-3">
      <Card>
        <CardHeader className="gap-1.5 pb-2">
          <div className="flex flex-wrap items-center gap-2">
            <CardTitle>RCA Report</CardTitle>
            <RcaOutcomeBadge outcome={outcome} />
            <Badge tone="neutral" title="This Viewer and this Report take no action.">
              <Lock aria-hidden="true" />
              read-only
            </Badge>
            {bilingual && (
              <div
                role="group"
                aria-label="Language of the analysis sentences"
                className="flex items-center gap-1"
              >
                {(["ko", "en"] as const).map((option) => (
                  <button
                    key={option}
                    type="button"
                    aria-pressed={language === option}
                    onClick={() => (onLanguageChange ?? setChosenLanguage)(option)}
                    className={cn(
                      "rounded border px-1.5 py-0.5 text-xs",
                      language === option
                        ? "border-foreground/40 bg-accent text-foreground"
                        : "border-border text-muted-foreground hover:bg-accent",
                    )}
                  >
                    {option === "ko" ? "한국어" : "English"}
                  </button>
                ))}
              </div>
            )}
          </div>
        </CardHeader>

        <CardContent className="flex flex-col gap-3 pt-0">
          {isAbstain && (
            // An abstention is the designed safe outcome of the Evidence gate,
            // so it is presented as information, never as a failed run.
            <Notice tone="info" icon={ShieldQuestion} title="The Agent abstained">
              No root cause is stated because the Evidence did not support one. This is the
              intended outcome of the Evidence gate, not an error. The missing Evidence
              listed below is what would be needed to conclude.
            </Notice>
          )}

          {report.root_cause ? (
            <section className="rounded border border-border px-3 py-2.5">
              <h3 className="flex items-center gap-1.5 text-xs font-semibold tracking-wide">
                {outcome === "PROVEN" && <CheckCircle2 className="size-3 text-status-success" aria-hidden="true" />}
                {outcome === "PROVEN" ? "Root cause" : "Recorded cause candidate"}
              </h3>
              <p className="mt-1 text-sm leading-relaxed">
                {proseText(report.root_cause.summary, report.root_cause.summary_ko, language)}
              </p>
              {report.root_cause.cause_id && (
                <p className="mt-1 font-mono text-xs text-status-success">
                  {report.root_cause.cause_id}
                </p>
              )}
              <div className="mt-1.5">
                <EntityRefLabel entity={report.root_cause.entity} />
              </div>
              <EvidenceIdList
                label="Supporting Evidence"
                ids={report.root_cause.supporting_evidence_ids}
                onFocus={onFocusEvidence}
                tone={outcome === "PROVEN" ? "support" : "neutral"}
              />
            </section>
          ) : (
            <section className="rounded border border-border bg-surface-sunken px-3 py-2.5">
              <h3 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                <CircleSlash className="size-3" aria-hidden="true" />
                Root cause
              </h3>
              <p className="mt-1 text-sm text-muted-foreground">
                No root cause was stated for this Incident.
              </p>
            </section>
          )}

          <section>
            <h3 className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
              Ranked causal hypotheses ({hypotheses.length})
            </h3>
            {hypotheses.length > 1 && (
              <div className="mb-2 rounded border border-border p-2">
                <HypothesisChart hypotheses={hypotheses} />
              </div>
            )}
            {hypotheses.length > 0 ? (
              <ol className="flex flex-col gap-2">
                {hypotheses.map((hypothesis) => (
                  <li key={hypothesis.rank} value={hypothesis.rank}>
                    <HypothesisCard
                      hypothesis={hypothesis}
                      language={language}
                      onFocusEvidence={onFocusEvidence}
                    />
                  </li>
                ))}
              </ol>
            ) : (
              <p className="text-sm text-muted-foreground">No causal hypothesis recorded.</p>
            )}
            {notes.map((note) => (
              <div key={note.rank} className="mt-2">
                <HypothesisCard hypothesis={note} language={language} onFocusEvidence={onFocusEvidence} kind="Analysis note" />
              </div>
            ))}
          </section>

          {report.symptom && (
            <SymptomSection
              symptom={report.symptom}
              localization={report.fault_localization ?? null}
              onFocusEvidence={onFocusEvidence}
            />
          )}

          {report.sli_assessment && (
            <section className="rounded border border-border px-3 py-2.5">
              <h3 className="text-sm font-semibold">SLI evidence and coverage</h3>
              {observations.length > 0 && (
                <ul className="mt-2 flex flex-col gap-2">
                  {observations.map((observation) => (
                    <li key={observation.rank}>
                      <HypothesisCard hypothesis={observation} language={language} onFocusEvidence={onFocusEvidence} kind="SLI observation" />
                    </li>
                  ))}
                </ul>
              )}
              <EvidenceIdList
                label="Assessment Evidence"
                ids={report.sli_assessment.evidence_ids}
                onFocus={onFocusEvidence}
                tone="neutral"
              />
              {report.sli_assessment.hops.filter((hop) => hop.status === "INSUFFICIENT_DATA").map((hop) => (
                <div key={`${hop.service}:${hop.operation}`} className="mt-2 break-words">
                  <p className="text-sm">{hop.service} · {hop.operation}</p>
                  <p className="text-xs text-muted-foreground">
                    {hop.signal.reason_codes.map((code) => code.replaceAll("_", " ").toLowerCase()).join(", ") || "Insufficient telemetry"}
                  </p>
                  <EvidenceIdList label="Evidence" ids={hop.evidence_ids} onFocus={onFocusEvidence} tone="neutral" />
                </div>
              ))}
              {outcome !== "PROVEN" && report.sli_assessment.missing_evidence.length > 0 && (
                <ul className="mt-2 list-disc space-y-1 pl-4 text-sm">
                  {report.sli_assessment.missing_evidence.map((item) => <li key={item}>{item}</li>)}
                </ul>
              )}
            </section>
          )}

          <ChangesSection
            changes={report.sli_assessment?.changes ?? []}
            incomplete={report.sli_assessment?.incomplete_changes ?? []}
            onFocusEvidence={onFocusEvidence}
          />

          <div className="grid gap-2 md:grid-cols-2">
            <section className="rounded border border-border px-3 py-2.5">
              <h3 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                <Lightbulb className="size-3" aria-hidden="true" />
                Remediation suggestions
              </h3>
              <p className="mt-1 text-xs text-muted-foreground">
                Suggestions only. This Viewer cannot apply any of them.
              </p>
              {report.remediation.suggestions.length === 0 ? (
                <p className="mt-1.5 text-xs text-muted-foreground">None proposed.</p>
              ) : (
                <ul className="mt-1.5 flex list-disc flex-col gap-1 pl-4 text-sm">
                  {proseItems(
                    report.remediation.suggestions,
                    report.remediation.suggestions_ko,
                    language,
                  ).map((suggestion, index) => (
                    <li key={`${index}:${suggestion}`}>{suggestion}</li>
                  ))}
                </ul>
              )}
            </section>

            <section className="rounded border border-border px-3 py-2.5">
              <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                Verification conditions
              </h3>
              <ul className="mt-1.5 flex list-disc flex-col gap-1 pl-4 text-sm">
                {proseItems(
                  report.remediation.verification_conditions,
                  report.remediation.verification_conditions_ko,
                  language,
                ).map((condition, index) => (
                  <li key={`${index}:${condition}`}>{condition}</li>
                ))}
              </ul>
            </section>
          </div>

          <PastIncidentsSection incidents={report.past_incidents ?? []} />

          {report.limitations.length > 0 && (
            <section className="rounded border border-border bg-surface-sunken px-3 py-2.5">
              <h3 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                <Info className="size-3" aria-hidden="true" />
                Limitations
              </h3>
              <ul className="mt-1.5 flex list-disc flex-col gap-1 pl-4 text-sm">
                {proseItems(report.limitations, report.limitations_ko, language).map((limitation, index) => (
                  <li key={`${index}:${limitation}`}>{limitation}</li>
                ))}
              </ul>
            </section>
          )}
        </CardContent>
      </Card>

      <details className="rounded-lg border border-border p-3">
        <summary className="cursor-pointer text-sm font-semibold">Report execution details</summary>
        <p className="my-2 break-words text-xs text-muted-foreground">
          {report.report_id} · {report.path} path · {report.status} · Pipeline {incident.status} ·
          Generated {formatTimestamp(report.generated_at)}
        </p>
        <BudgetCard report={report} run={run} />
      </details>
    </div>
  );
}

/**
 * What was breached and where it most likely starts. The ranking narrows the
 * search; it is kept visually apart from the root cause because it proves none.
 */
function SymptomSection({
  symptom,
  localization,
  onFocusEvidence,
}: {
  symptom: NonNullable<ReportBundle["report"]["symptom"]>;
  localization: FaultLocalization | null;
  onFocusEvidence: (evidenceId: string) => void;
}) {
  return (
    <section className="rounded border border-border px-3 py-2.5">
      <h3 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        <MapPin className="size-3" aria-hidden="true" />
        Investigation locations
      </h3>
      <dl className="mt-1.5 flex flex-wrap gap-x-6 gap-y-1 text-xs">
        <div>
          <dt className="text-xs text-muted-foreground">Alerted indicator</dt>
          <dd>{SLI_LABEL[symptom.sli]}</dd>
        </div>
        {localization && (
          <div>
            <dt className="text-xs text-muted-foreground">Alerting API</dt>
            <dd className="font-mono">
              {localization.alerting_api.service} · {localization.alerting_api.operation}
            </dd>
          </div>
        )}
      </dl>

      {localization === null ? (
        <p className="mt-1.5 text-xs text-muted-foreground">
          No ranking is available. The Frozen Context has no call-path metrics for this alert.
        </p>
      ) : (
        <>
          <p className="mt-1.5 text-xs text-muted-foreground">
            {LOCALIZATION_METHOD[localization.method]} The rankings guide investigation. Causal confirmation requires direct Evidence.
          </p>
          {localization.status === "DRILLDOWN_BUDGET_EXHAUSTED" &&
            localization.candidates.length > 0 && (
              <p className="mt-1 text-xs text-status-warning">
                The drilldown limit left deeper services unevaluated.
              </p>
            )}
          {localization.candidates.length === 0 ? (
            <p className="mt-1.5 text-xs">{LOCALIZATION_EMPTY[localization.status]}</p>
          ) : (
            <ol className="mt-1.5 flex flex-col gap-1.5">
              {localization.candidates.map((candidate) => (
                <li
                  key={candidate.api.service}
                  className="rounded border border-border bg-surface-sunken px-2.5 py-2"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="tabular text-xs font-semibold">
                      #{candidate.rank}
                      {isTied(candidate, localization.candidates) && " (tied)"}
                    </span>
                    <span className="font-mono text-xs">{candidate.api.service}</span>
                    <span className="tabular text-xs text-muted-foreground">
                      {localizationScore(candidate)}
                    </span>
                  </div>
                  <p className="mt-1 break-words font-mono text-xs text-muted-foreground">
                    {candidate.path.join(" → ")}
                  </p>
                  <div className="mt-1">
                    {candidate.entity ? (
                      <EntityRefLabel entity={candidate.entity} />
                    ) : (
                      <span className="text-xs text-muted-foreground">
                        No Entity for this service in the Frozen Context.
                      </span>
                    )}
                  </div>
                  <EvidenceIdList
                    label="Ranking Evidence"
                    ids={candidate.evidence_ids}
                    onFocus={onFocusEvidence}
                    tone="neutral"
                  />
                </li>
              ))}
            </ol>
          )}
        </>
      )}
    </section>
  );
}

/**
 * Reviewed past cases, kept after the analysis and without an Evidence link:
 * they are context for a reader, not a cause or an action for this Incident.
 */
function PastIncidentsSection({ incidents }: { incidents: PastIncidentReference[] }) {
  if (incidents.length === 0) return null;
  return (
    <section className="rounded border border-border px-3 py-2.5">
      <h3 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        <Archive className="size-3" aria-hidden="true" />
        Similar past Incidents (reference only)
      </h3>
      <p className="mt-1 text-xs text-muted-foreground">
        Not Evidence for this Incident. The cause may differ, and what was done then is not a
        recommendation now.
      </p>
      <ul className="mt-1.5 flex flex-col gap-1.5">
        {incidents.map((incident) => (
          <li
            key={incident.reference_document_id}
            className="rounded border border-border bg-surface-sunken px-2.5 py-2"
          >
            <p className="break-words text-sm">{incident.title}</p>
            <p className="mt-1 break-words text-xs text-muted-foreground">
              <span className="font-mono">{incident.incident_id}</span> · {incident.service} ·
              Occurred {formatTimestamp(incident.occurred_at)} · Past outcome: {incident.outcome}
            </p>
          </li>
        ))}
      </ul>
    </section>
  );
}

/** Runtime metrics and log counts that moved with the regression, in Report order. */
function ChangesSection({
  changes,
  incomplete,
  onFocusEvidence,
}: {
  changes: ServiceChange[];
  incomplete: string[];
  onFocusEvidence: (evidenceId: string) => void;
}) {
  if (changes.length === 0 && incomplete.length === 0) return null;
  return (
    <section className="rounded border border-border px-3 py-2.5">
      <h3 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        <History className="size-3" aria-hidden="true" />
        Changes around the regression
      </h3>
      <p className="mt-1.5 text-xs text-muted-foreground">
        {changes.length > 0
          ? "Ordered by change timing. Causal confirmation requires direct Evidence."
          : "No change was detected in the comparisons completed."}
      </p>
      <ul className="mt-1.5 flex flex-col gap-1.5">
        {changes.map((change) => (
          <li
            key={`${change.service}:${change.source}:${change.change_id}`}
            className="rounded border border-border bg-surface-sunken px-2.5 py-2"
          >
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="break-all font-mono text-xs">
                {change.service} · {change.change_id}
              </span>
              <span className="tabular text-xs">
                {formatChangeValue(change.baseline_value, change.unit)} →{" "}
                {formatChangeValue(change.incident_value, change.unit)}
              </span>
              <span
                className="tabular text-xs text-muted-foreground"
                title={formatTimestamp(change.onset_at)}
              >
                {changeTiming(change)}
              </span>
              {change.reason_codes.includes("NO_BASELINE_LOG_LINES") && (
                <span className="text-xs text-status-warning">
                  No logs in baseline window
                </span>
              )}
            </div>
            <EvidenceIdList
              label="Evidence"
              ids={[change.evidence_id]}
              onFocus={onFocusEvidence}
              tone="neutral"
            />
          </li>
        ))}
      </ul>
      {incomplete.length > 0 && (
        <div className="mt-2">
          <h4 className="text-xs text-status-warning">
            Incomplete comparisons
          </h4>
          <ul lang="en" className="mt-1 flex list-disc flex-col gap-1 pl-4 text-sm">
            {incomplete.map((item) => (
              <li key={item} className="break-words">
                {item}
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}

function changeTiming({ onset_offset_seconds: offset, onset_at: onset }: ServiceChange): string {
  if (offset === null) return `From ${formatTimestamp(onset)}`;
  if (offset === 0) return "At SLI onset";
  return `${Math.abs(offset)}s ${offset < 0 ? "before" : "after"} SLI onset`;
}

function isTied(
  candidate: FaultLocalizationCandidate,
  candidates: FaultLocalizationCandidate[],
): boolean {
  return candidates.some((other) => other !== candidate && other.rank === candidate.rank);
}

function localizationScore({
  score,
  failure_rate_score: failureRate,
  latency_score: latency,
}: FaultLocalizationCandidate): string {
  // Only the propagation method splits its score by indicator.
  return failureRate === undefined || latency === undefined
    ? `Correlation ${score.toFixed(2)}`
    : `Score ${score.toFixed(2)} · error rate ${failureRate.toFixed(2)} · latency ${latency.toFixed(2)}`;
}

function HypothesisCard({
  hypothesis,
  language,
  onFocusEvidence,
  kind,
}: {
  hypothesis: RcaHypothesis;
  language: ProseLanguage;
  onFocusEvidence: (evidenceId: string) => void;
  kind?: "SLI observation" | "Analysis note";
}) {
  return (
    <div className="rounded border border-border px-3 py-2.5">
      <div className="flex flex-wrap items-center gap-2">
        <span className="tabular text-xs font-semibold">#{hypothesis.rank}</span>
        <Badge tone={kind ? "neutral" : HYPOTHESIS_TONE[hypothesis.status]}>{kind ?? hypothesis.status}</Badge>
        {hypothesis.cause_id && (
          <span className="font-mono text-xs text-muted-foreground">
            {hypothesis.cause_id}
          </span>
        )}
        {!kind && (
          <>
            <span className="tabular text-xs text-muted-foreground">
              confidence {formatRatio(hypothesis.confidence)}
            </span>
            <div
              className="ml-auto h-1.5 w-24 overflow-hidden rounded-full bg-muted"
              role="img"
              aria-label={`Confidence ${formatRatio(hypothesis.confidence)}`}
            >
              <div
                className={cn(
                  "h-full rounded-full",
                  hypothesis.status === "supported" && "bg-status-success",
                  hypothesis.status === "competing" && "bg-status-warning",
                  hypothesis.status === "unresolved" && "bg-status-info",
                )}
                style={{ width: `${Math.round(hypothesis.confidence * 100)}%` }}
              />
            </div>
          </>
        )}
      </div>

      <p className="mt-1.5 text-sm leading-relaxed">
        {proseText(hypothesis.summary, hypothesis.summary_ko, language)}
      </p>
      <div className="mt-1">
        <EntityRefLabel entity={hypothesis.entity} />
      </div>

      <EvidenceIdList
        label={kind === "SLI observation" ? "Evidence" : "Supporting"}
        ids={hypothesis.supporting_evidence_ids}
        onFocus={onFocusEvidence}
        tone={kind === "SLI observation" ? "neutral" : "support"}
      />
      <EvidenceIdList
        label="Contradicting"
        ids={hypothesis.contradicting_evidence_ids}
        onFocus={onFocusEvidence}
        tone="contradict"
      />

      {kind !== "SLI observation" && hypothesis.missing_evidence.length > 0 && (
        <div className="mt-1.5">
          <p className="text-xs font-medium text-muted-foreground">Missing Evidence</p>
          <ul className="mt-0.5 flex list-disc flex-col gap-0.5 pl-4 text-sm text-muted-foreground">
            {proseItems(
              hypothesis.missing_evidence,
              hypothesis.missing_evidence_ko,
              language,
            ).map((entry, index) => (
              <li key={`${index}:${entry}`}>{entry}</li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

function EvidenceIdList({
  label,
  ids,
  onFocus,
  tone,
}: {
  label: string;
  ids: string[];
  onFocus: (evidenceId: string) => void;
  tone: "support" | "contradict" | "neutral";
}) {
  if (ids.length === 0) return null;
  return (
    <div className="mt-1.5 flex flex-wrap items-center gap-1">
      <span className="text-xs text-muted-foreground">{label}:</span>
      {ids.map((id) => (
        <button
          key={id}
          type="button"
          onClick={() => onFocus(id)}
          title="Open this Evidence item"
          className={cn(
            "rounded border px-1.5 py-0.5 font-mono text-xs hover:bg-accent",
            tone === "support" && "border-status-success/40 text-status-success",
            tone === "contradict" && "border-status-critical/40 text-status-critical",
            tone === "neutral" && "border-border text-muted-foreground",
          )}
        >
          {id}
        </button>
      ))}
    </div>
  );
}

function BudgetCard({
  report,
  run,
}: {
  report: ReportBundle["report"];
  run: AgentRunAudit | undefined;
}) {
  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle>Analysis budget</CardTitle>
        <p className="text-xs text-muted-foreground">
          Run accounting only. Prompts and reasoning traces are never stored or exposed.
        </p>
      </CardHeader>
      <CardContent className="pt-0">
        {!report.budget.applicable ? (
          <p className="text-xs text-muted-foreground">
            No budget applied to this Report — it was produced by the deterministic path.
          </p>
        ) : (
          <>
            <dl className="grid grid-cols-2 gap-x-6 gap-y-1.5 text-xs sm:grid-cols-3 lg:grid-cols-6">
              <Metric term="Model" value={run?.model ?? "not recorded"} />
              <Metric term="LLM calls" value={String(report.budget.llm_calls)} />
              <Metric term="Tool calls" value={String(report.budget.tool_calls)} />
              <Metric term="Tree depth" value={String(report.budget.tree_depth)} />
              <Metric term="Wall time" value={formatMillis(report.budget.wall_time_ms)} />
              <Metric
                term="Budget"
                value={report.budget.exhausted ? "exhausted" : "within limits"}
                tone={report.budget.exhausted ? "warning" : "normal"}
              />
            </dl>

            {run && (
              <div className="mt-2 flex flex-wrap items-center gap-2 border-t border-border pt-2">
                <span className="font-mono text-xs text-muted-foreground">
                  {run.agent_run_id}
                </span>
                <AgentRunStatusBadge status={run.status} />
                <Badge tone="outline">{run.reason_code}</Badge>
                <Badge tone="outline">knowledge {run.knowledge_status}</Badge>
                <span className="tabular text-xs text-muted-foreground">
                  {run.usage.total_tokens.toLocaleString("en-US")} tokens ·{" "}
                  {run.usage.tool_calls}/{run.budget.max_tool_calls} tool calls ·{" "}
                  {formatMillis(run.usage.wall_time_ms)} of{" "}
                  {formatMillis(run.budget.max_wall_time_ms)}
                </span>
              </div>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}

function Metric({
  term,
  value,
  tone = "normal",
}: {
  term: string;
  value: string;
  tone?: "normal" | "warning";
}) {
  return (
    <div>
      <dt className="text-xs uppercase tracking-wide text-muted-foreground">{term}</dt>
      <dd
        className={cn(
          "tabular font-mono text-xs",
          tone === "warning" && "text-status-warning",
        )}
      >
        {value}
      </dd>
    </div>
  );
}

/** Report absent: the message states the reason for *this* Incident's state. */
function ReportUnavailable({
  incident,
  work,
  agentRuns,
}: {
  incident: Incident;
  work: IncidentWorkState | null;
  agentRuns: AgentRunAudit[];
}) {
  if (isWaitingForAgentRuntime(incident, work)) {
    const diagnosis = deriveDiagnosis(incident, work, []);
    return (
      <EmptyState icon={PauseCircle} title={diagnosis.title} description={
        <>
          {diagnosis.description} The analysis work item is <strong>READY</strong> and pinned
          to Context <code className="font-mono">{work?.analysis?.context_id}</code>. This is
          a waiting state, not a failure.
        </>
      } />
    );
  }

  const failedRun = agentRuns.find((run) => run.status !== "SUCCEEDED");
  if (failedRun) {
    return (
      <EmptyState
        icon={Ban}
        title="Analysis ran but produced no Report"
        tone="warning"
        description={
          <>
            No conclusion was stored.
            <details className="mt-2">
              <summary className="cursor-pointer">Agent run details</summary>
              Agent run <code className="font-mono">{failedRun.agent_run_id}</code> ended as{" "}
              <strong>{failedRun.status}</strong> ({failedRun.reason_code}).
              {failedRun.contract_failure && (
                <>
                  <span className="mt-2 block font-mono text-xs">
                    {failedRun.contract_failure.schema_name} · instance{" "}
                    {failedRun.contract_failure.instance_pointer || "<root>"} · keyword{" "}
                    {failedRun.contract_failure.keyword} · schema{" "}
                    {failedRun.contract_failure.schema_pointer || "<root>"} ·{" "}
                    {failedRun.contract_failure.error_count} error(s)
                  </span>
                  <span className="mt-1 block text-xs text-muted-foreground">
                    The raw model draft, invalid value, and validation message were not stored.
                  </span>
                </>
              )}
            </details>
          </>
        }
      />
    );
  }

  if (incident.status === "FAILED") {
    return (
      <EmptyState
        icon={XCircle}
        title="No Report — the Incident failed before analysis"
        tone="critical"
        description="The run ended as FAILED. Check the lifecycle stepper and Timeline for the stage that stopped it."
      />
    );
  }

  if (incident.status === "PARTIAL") {
    return (
      <EmptyState
        icon={CircleSlash}
        title="No Report — the Incident ended as PARTIAL"
        tone="warning"
        description="Collection or localization completed with gaps and analysis was not attempted. The Frozen Context tab lists the missing Evidence."
      />
    );
  }

  return (
    <EmptyState
      icon={FileText}
      title="No RCA Report yet"
      description={`This Incident is ${incident.status}. A Report appears here once analysis completes.`}
    />
  );
}
