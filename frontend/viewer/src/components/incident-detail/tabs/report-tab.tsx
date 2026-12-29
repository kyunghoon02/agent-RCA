"use client";

import {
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
import { EmptyState } from "@/components/empty-state";
import { EntityRefLabel } from "@/components/entity-ref";
import { Notice } from "@/components/notices";
import { AgentRunStatusBadge, RcaOutcomeBadge } from "@/components/status";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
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
  RcaHypothesis,
  ReportBundle,
  ServiceChange,
} from "@/lib/types";
import { deriveDiagnosis, outcomeFromReport } from "@/lib/diagnosis";
import {
  hasKoreanProse,
  proseItems,
  proseText,
  type ProseLanguage,
} from "@/lib/report-language";
import { isWaitingForAgentRuntime } from "@/lib/work";
import { cn } from "@/lib/utils";
import { HypothesisChart } from "./hypothesis-chart";

const SLI_LABEL: Record<NonNullable<ReportBundle["report"]["symptom"]>["sli"], string> = {
  latency: "지연 시간",
  "error-rate": "오류율",
  unspecified: "알림에 명시되지 않음",
};

const LOCALIZATION_EMPTY: Record<FaultLocalization["status"], string> = {
  TOP_N_READY: "순위에 오른 하위 서비스가 없습니다.",
  NO_SUSPICIOUS_DOWNSTREAM:
    "두드러진 하위 호출이 없어, 이 순위는 알림이 발생한 서비스보다 아래를 가리키지 않습니다.",
  DRILLDOWN_BUDGET_EXHAUSTED:
    "서비스 순위를 내기 전에 탐색 한도에 도달했습니다.",
  NO_SLI_REGRESSION:
    "수집한 지표에서는 알림이 가리킨 지표가 장애 전보다 나빠진 구간을 확인하지 못했습니다.",
  INSUFFICIENT_TELEMETRY:
    "알림이 발생한 API의 지표가 부족해 장애 전과 비교하지 못했습니다.",
};

const LOCALIZATION_METHOD: Record<FaultLocalization["method"], string> = {
  "krca-api-propagation":
    "알림이 발생한 API와 오류·지연이 얼마나 함께 움직였는지로 서비스 순위를 매겼습니다.",
  "sli-association":
    "장애 전보다 나빠졌고 알림이 발생한 API와 함께 움직인 서비스만 순위에 올렸습니다.",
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
  onFocusEvidence,
}: {
  incident: Incident;
  reports: ReportBundle[];
  agentRuns: AgentRunAudit[];
  work: IncidentWorkState | null;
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
  // Korean is the default reading language, but only where the Report has it.
  const bilingual = hasKoreanProse(report);
  const language: ProseLanguage = bilingual ? chosenLanguage : "en";
  const run = agentRuns.find((item) => item.context_id === report.context_id) ?? agentRuns.at(0);
  const outcome = outcomeFromReport(bundle);
  const isAbstain = outcome === "ABSTAIN";

  return (
    <div className="flex flex-col gap-3">
      <Card>
        <CardHeader className="gap-1.5 pb-2">
          <div className="flex flex-wrap items-center gap-2">
            <CardTitle className="font-mono">{report.report_id}</CardTitle>
            <RcaOutcomeBadge outcome={outcome} />
            <Badge tone="outline">{report.path} path</Badge>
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
                    onClick={() => setChosenLanguage(option)}
                    className={cn(
                      "rounded border px-1.5 py-0.5 text-[11px]",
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
            <span className="tabular ml-auto text-[11px] text-muted-foreground">
              generated {formatTimestamp(report.generated_at)}
            </span>
          </div>
          {/* Pipeline status and RCA outcome are distinct facts; show both. */}
          <p className="text-xs text-muted-foreground">
            Pipeline <span className="font-mono text-foreground">{incident.status}</span> ·
            RCA outcome <span className="font-mono text-foreground">{outcome}</span> ·
            recorded status{" "}
            <span className="font-mono text-foreground">{report.status}</span>
          </p>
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
            <section className="rounded border border-status-success/40 bg-status-success-surface px-3 py-2.5">
              <h3 className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-status-success">
                <CheckCircle2 className="size-3" aria-hidden="true" />
                Root cause
              </h3>
              <p className="mt-1 text-sm leading-relaxed">
                {proseText(report.root_cause.summary, report.root_cause.summary_ko, language)}
              </p>
              {report.root_cause.cause_id && (
                <p className="mt-1 font-mono text-[11px] text-status-success">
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
                tone="support"
              />
            </section>
          ) : (
            <section className="rounded border border-border bg-surface-sunken px-3 py-2.5">
              <h3 className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
                <CircleSlash className="size-3" aria-hidden="true" />
                Root cause
              </h3>
              <p className="mt-1 text-sm text-muted-foreground">
                No root cause was stated for this Incident.
              </p>
            </section>
          )}

          {report.symptom && (
            <SymptomSection
              symptom={report.symptom}
              localization={report.fault_localization ?? null}
              onFocusEvidence={onFocusEvidence}
            />
          )}

          <ChangesSection
            changes={report.sli_assessment?.changes ?? []}
            incomplete={report.sli_assessment?.incomplete_changes ?? []}
            onFocusEvidence={onFocusEvidence}
          />

          <section>
            <h3 className="mb-1.5 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
              Ranked hypotheses ({report.hypotheses.length})
            </h3>
            {report.hypotheses.length > 1 && (
              <div className="mb-2 rounded border border-border p-2">
                <HypothesisChart hypotheses={report.hypotheses} />
              </div>
            )}
            <ol className="flex flex-col gap-2">
              {[...report.hypotheses]
                .sort((left, right) => left.rank - right.rank)
                .map((hypothesis) => (
                  <li key={hypothesis.rank}>
                    <HypothesisCard
                      hypothesis={hypothesis}
                      language={language}
                      onFocusEvidence={onFocusEvidence}
                    />
                  </li>
                ))}
            </ol>
          </section>

          <div className="grid gap-2 md:grid-cols-2">
            <section className="rounded border border-border px-3 py-2.5">
              <h3 className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
                <Lightbulb className="size-3" aria-hidden="true" />
                Remediation suggestions
              </h3>
              <p className="mt-1 text-[11px] text-muted-foreground">
                Suggestions only. This Viewer cannot apply any of them.
              </p>
              {report.remediation.suggestions.length === 0 ? (
                <p className="mt-1.5 text-xs text-muted-foreground">None proposed.</p>
              ) : (
                <ul className="mt-1.5 flex list-disc flex-col gap-1 pl-4 text-xs">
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
              <h3 className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
                Verification conditions
              </h3>
              <ul className="mt-1.5 flex list-disc flex-col gap-1 pl-4 text-xs">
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

          {report.limitations.length > 0 && (
            <section className="rounded border border-border bg-surface-sunken px-3 py-2.5">
              <h3 className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
                <Info className="size-3" aria-hidden="true" />
                Limitations
              </h3>
              <ul className="mt-1.5 flex list-disc flex-col gap-1 pl-4 text-xs">
                {proseItems(report.limitations, report.limitations_ko, language).map((limitation, index) => (
                  <li key={`${index}:${limitation}`}>{limitation}</li>
                ))}
              </ul>
            </section>
          )}
        </CardContent>
      </Card>

      <BudgetCard report={report} run={run} />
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
    // The page is declared English; this section's wording is Korean.
    <section lang="ko" className="rounded border border-border px-3 py-2.5">
      <h3 className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
        <MapPin className="size-3" aria-hidden="true" />
        어디를 볼 것인가
      </h3>
      <dl className="mt-1.5 flex flex-wrap gap-x-6 gap-y-1 text-xs">
        <div>
          <dt className="text-[11px] text-muted-foreground">위반된 지표</dt>
          <dd>{SLI_LABEL[symptom.sli]}</dd>
        </div>
        {localization && (
          <div>
            <dt className="text-[11px] text-muted-foreground">알림이 발생한 API</dt>
            <dd className="font-mono">
              {localization.alerting_api.service} · {localization.alerting_api.operation}
            </dd>
          </div>
        )}
      </dl>

      {localization === null ? (
        <p className="mt-1.5 text-xs text-muted-foreground">
          순위를 낼 수 없습니다. Frozen Context에 이 알림에 사용할 호출 경로 지표가
          없습니다.
        </p>
      ) : (
        <>
          <p className="mt-1.5 text-[11px] text-muted-foreground">
            {LOCALIZATION_METHOD[localization.method]} 순위에 오른 서비스는 조사할 위치이며
            증명된 원인이 아닙니다.
          </p>
          {localization.status === "DRILLDOWN_BUDGET_EXHAUSTED" &&
            localization.candidates.length > 0 && (
              <p className="mt-1 text-[11px] text-status-warning">
                탐색 한도에 도달해 더 아래 서비스는 평가하지 못했습니다.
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
                      {isTied(candidate, localization.candidates) && " (동률)"}
                    </span>
                    <span className="font-mono text-xs">{candidate.api.service}</span>
                    <span className="tabular text-[11px] text-muted-foreground">
                      {localizationScore(candidate)}
                    </span>
                  </div>
                  <p className="mt-1 break-words font-mono text-[11px] text-muted-foreground">
                    {candidate.path.join(" → ")}
                  </p>
                  <div className="mt-1">
                    {candidate.entity ? (
                      <EntityRefLabel entity={candidate.entity} />
                    ) : (
                      <span className="text-[11px] text-muted-foreground">
                        Frozen Context에 이 서비스의 Entity가 없습니다.
                      </span>
                    )}
                  </div>
                  <EvidenceIdList
                    label="순위 근거"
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
    <section lang="ko" className="rounded border border-border px-3 py-2.5">
      <h3 className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
        <History className="size-3" aria-hidden="true" />
        함께 바뀐 것
      </h3>
      <p className="mt-1.5 text-[11px] text-muted-foreground">
        {changes.length > 0
          ? "악화 직전에 바뀐 순서입니다. 시점만 비교한 것이며 증명된 원인이 아닙니다."
          : "비교한 항목 중에는 바뀐 것이 없습니다."}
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
                className="tabular text-[11px] text-muted-foreground"
                title={formatTimestamp(change.onset_at)}
              >
                {changeTiming(change)}
              </span>
              {change.reason_codes.includes("NO_BASELINE_LOG_LINES") && (
                <span className="text-[11px] text-status-warning">
                  기준 구간에 log 없음
                </span>
              )}
            </div>
            <EvidenceIdList
              label="근거"
              ids={[change.evidence_id]}
              onFocus={onFocusEvidence}
              tone="neutral"
            />
          </li>
        ))}
      </ul>
      {incomplete.length > 0 && (
        <div className="mt-2">
          <h4 className="text-[11px] text-status-warning">
            비교하지 못했거나 자료가 부족한 항목
          </h4>
          <ul lang="en" className="mt-1 flex list-disc flex-col gap-1 pl-4 text-xs">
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
  if (offset === null) return `${formatTimestamp(onset)}부터`;
  if (offset === 0) return "악화와 동시에";
  return `악화 ${Math.abs(offset)}초 ${offset < 0 ? "전" : "뒤"}부터`;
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
    ? `상관계수 ${score.toFixed(2)}`
    : `점수 ${score.toFixed(2)} · 오류율 ${failureRate.toFixed(2)} · 지연 ${latency.toFixed(2)}`;
}

function HypothesisCard({
  hypothesis,
  language,
  onFocusEvidence,
}: {
  hypothesis: RcaHypothesis;
  language: ProseLanguage;
  onFocusEvidence: (evidenceId: string) => void;
}) {
  return (
    <div className="rounded border border-border px-3 py-2.5">
      <div className="flex flex-wrap items-center gap-2">
        <span className="tabular text-xs font-semibold">#{hypothesis.rank}</span>
        <Badge tone={HYPOTHESIS_TONE[hypothesis.status]}>{hypothesis.status}</Badge>
        {hypothesis.cause_id && (
          <span className="font-mono text-[10px] text-muted-foreground">
            {hypothesis.cause_id}
          </span>
        )}
        <span className="tabular text-[11px] text-muted-foreground">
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
              hypothesis.status === "rejected" && "bg-status-neutral",
            )}
            style={{ width: `${Math.round(hypothesis.confidence * 100)}%` }}
          />
        </div>
      </div>

      <p className="mt-1.5 text-sm leading-relaxed">
        {proseText(hypothesis.summary, hypothesis.summary_ko, language)}
      </p>
      <div className="mt-1">
        <EntityRefLabel entity={hypothesis.entity} />
      </div>

      <EvidenceIdList
        label="Supporting"
        ids={hypothesis.supporting_evidence_ids}
        onFocus={onFocusEvidence}
        tone="support"
      />
      <EvidenceIdList
        label="Contradicting"
        ids={hypothesis.contradicting_evidence_ids}
        onFocus={onFocusEvidence}
        tone="contradict"
      />

      {hypothesis.missing_evidence.length > 0 && (
        <div className="mt-1.5">
          <p className="text-[11px] font-medium text-muted-foreground">Missing Evidence</p>
          <ul className="mt-0.5 flex list-disc flex-col gap-0.5 pl-4 text-[11px] text-muted-foreground">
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
      <span className="text-[11px] text-muted-foreground">{label}:</span>
      {ids.map((id) => (
        <button
          key={id}
          type="button"
          onClick={() => onFocus(id)}
          title="Open this Evidence item"
          className={cn(
            "rounded border px-1.5 py-0.5 font-mono text-[11px] hover:bg-accent",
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
                <span className="font-mono text-[11px] text-muted-foreground">
                  {run.agent_run_id}
                </span>
                <AgentRunStatusBadge status={run.status} />
                <Badge tone="outline">{run.reason_code}</Badge>
                <Badge tone="outline">knowledge {run.knowledge_status}</Badge>
                <span className="tabular text-[11px] text-muted-foreground">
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
      <dt className="text-[11px] uppercase tracking-wide text-muted-foreground">{term}</dt>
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
            Agent run <code className="font-mono">{failedRun.agent_run_id}</code> ended as{" "}
            <strong>{failedRun.status}</strong> ({failedRun.reason_code}). No conclusion was
            stored.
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
