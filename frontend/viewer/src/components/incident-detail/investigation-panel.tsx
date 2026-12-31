"use client";

import { useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { formatTimestamp } from "@/lib/format";
import { isInvestigationStopReason, isMemoryGuidance, readInvestigationAttribution, sameMemoryGuidance } from "@/lib/investigation";
import type { ProseLanguage } from "@/lib/report-language";
import { MemoryGuidanceSummary } from "./memory-guidance-summary";
import { RequestComparison } from "./request-comparison";
import type {
  CodeOverlap,
  CrossServiceInvestigation,
  InvestigationAttribution,
  InvestigationFinding,
  InvestigationObservation,
  InvestigationResponse,
  InvestigationStatus,
  InvestigationStopReason,
  MemoryGuidance,
  RequestComparisonSummary,
} from "@/lib/investigation";

const comparisonIssues = {
  insufficient: "Insufficient comparable requests. Check trace coverage for both request groups in the investigation window.",
  unavailable: "Trace collection was unavailable. Check that the request collector is enabled and reachable.",
  failed: "Trace collection failed. Check the collector logs and trace backend.",
  invalid_config: "Request comparison configuration is invalid. Check the trace limit, cost settings, and latency threshold if used.",
  budget_exceeded: "The collection budget was too low. Increase the budget or lower the trace limit.",
} satisfies Record<Exclude<RequestComparisonSummary["status"], "success">, string>;

function ComparisonCollectionStatus({ summary }: { summary: RequestComparisonSummary }) {
  const { status, http_requests, cost } = summary;
  if (status === "success") return null;

  return (
    <div className="text-muted-foreground">
      <p><span className="font-medium text-foreground">Request comparison.</span>{" "}{comparisonIssues[status]}</p>
      {http_requests !== undefined && (
        <p>{http_requests} HTTP requests{status === "failed" && " (may be an upper bound)"}</p>
      )}
      {cost !== undefined && <p>Estimated relative cost {cost}</p>}
    </div>
  );
}

const groups = [
  { role: "direct", label: "Direct findings" },
  { role: "upstream", label: "Upstream hypotheses" },
] as const;

const levels: Record<InvestigationFinding["level"], string> = {
  confirmed: "Confirmed",
  highly_likely: "Highly likely",
  likely: "Likely",
  suspected: "Suspected",
  unknown: "Unknown",
  rejected: "Rejected",
};

const levelPriority: Record<InvestigationFinding["level"], number> = {
  confirmed: 0,
  highly_likely: 1,
  likely: 2,
  suspected: 3,
  unknown: 4,
  rejected: 5,
};
const visibleFindingLimit = 3;

const executionLabels: Record<InvestigationStatus["execution"], string> = {
  completed: "조사 조회 완료",
  partial: "일부 조회 성공",
  failed: "조사 실패",
  limited: "조사 범위 제한",
  unknown: "조회 상태 미확인",
};

const assessmentLabels: Record<InvestigationStatus["assessment"], string> = {
  anomaly_observed: "이상 관측",
  normal_observed: "관측 지표 정상 확인",
  insufficient_evidence: "증거 부족",
};

const reasonDetails: Record<InvestigationStatus["reasons"][number], [string, string]> = {
  result_missing: ["조사 결과 없음", "조사 대기열과 워커의 실행 기록, 결과 저장 상태를 확인하세요."],
  investigation_error: ["조사 실행 오류", "워커 로그에서 실행 오류를 확인하세요."],
  query_failure: ["조회 실패", "데이터 소스 연결과 조회 권한을 확인하세요."],
  telemetry_missing: ["계측 누락", "장애 시간대의 지표 수집과 서비스 라벨을 확인하세요."],
  time_budget: ["시간 한도 소진", "같은 시간 범위에서 미확인 신호를 개별 조회하세요."],
  cost_budget: ["비용 한도 소진", "조회 비용과 남은 예산을 확인하세요."],
  probe_budget: ["조회 횟수 한도 소진", "미확인 신호를 우선순위 순으로 조회하세요."],
  insufficient_evidence: ["증거 부족", "장애 전후의 독립 지표와 로그를 대조하세요."],
};

const stopDetails = {
  en: {
    time_budget: ["Time limit reached", "Query the remaining signals for the incident window."],
    cost_budget: ["Cost limit reached", "Check query costs and the remaining budget."],
    probe_budget: ["Probe limit reached", "Check the highest-priority remaining signals first."],
    result_missing: ["Investigation result missing", "Check the job queue and result storage."],
    investigation_error: ["Investigation failed", "Check the worker logs for the error."],
    probes_exhausted: ["Available probes completed", "If evidence is insufficient, check for additional telemetry."],
    sufficient_evidence: ["Sufficient evidence collected", "The investigation verified a directly observed failure mechanism and ended early."],
  },
  ko: {
    time_budget: ["시간 한도 도달", "장애 시간대의 남은 신호를 조회하세요."],
    cost_budget: ["비용 한도 도달", "조회 비용과 남은 예산을 확인하세요."],
    probe_budget: ["조회 횟수 한도 도달", "남은 신호를 우선순위 순으로 확인하세요."],
    result_missing: ["조사 결과 없음", "작업 대기열과 결과 저장소를 확인하세요."],
    investigation_error: ["조사 실행 오류", "워커 로그에서 오류를 확인하세요."],
    probes_exhausted: ["준비된 조회 완료", "증거가 부족하면 추가 계측 데이터를 확인하세요."],
    sufficient_evidence: ["충분한 근거 확보", "직접 관측한 장애 기전을 확인해 조사를 조기에 종료했습니다."],
  },
} satisfies Record<ProseLanguage, Record<InvestigationStopReason, [string, string]>>;

export function StopReason({ reason, language }: { reason: InvestigationStopReason; language: ProseLanguage }) {
  const [label, next] = stopDetails[language][reason];
  return (
    <p lang={language} className="text-xs text-muted-foreground">
      <span className="font-medium text-foreground">{label}</span>{" · "}{next}
    </p>
  );
}

function StatusSummary({ status, stopReason }: { status: InvestigationStatus; stopReason?: InvestigationStopReason }) {
  const { queries } = status;
  const reasons = status.reasons.filter((reason) => reason !== stopReason);
  return (
    <div lang="ko" className="space-y-1 text-xs">
      <div className="flex flex-wrap gap-2">
        <Badge tone="outline">{executionLabels[status.execution]}</Badge>
        <Badge tone="outline">{assessmentLabels[status.assessment]}</Badge>
      </div>
      <p className="text-muted-foreground">
        {queries
          ? `조회 성공 ${queries.success}건 · 실패 ${queries.failure}건 · 누락 ${queries.missing}건`
          : "조회 건수 기록 없음"}
      </p>
      {reasons.length > 0 && (
        <ul className="space-y-1 text-muted-foreground" aria-label="조사 사유와 다음 확인 방법">
          {reasons.map((reason) => {
            const details = reasonDetails[reason];
            if (!details) return null;
            const [label, next] = details;
            return <li key={reason}><span className="font-medium">{label}</span>{" · "}{next}</li>;
          })}
        </ul>
      )}
    </div>
  );
}

interface EvidenceLookup {
  observations: ReadonlyMap<string, InvestigationObservation>;
  evidenceIds: ReadonlySet<string>;
  onFocusEvidence?: (id: string) => void;
}

export function InvestigationPanel({
  result,
  status,
  evidenceIds,
  onFocusEvidence,
  stale,
  language = "en",
}: {
  result: InvestigationResponse["investigation"];
  status?: InvestigationStatus;
  evidenceIds: string[];
  onFocusEvidence: (id: string) => void;
  stale: boolean;
  language?: ProseLanguage;
}) {
  const crossService = result?.cross_service;
  const overlaps = result?.code_correlations;
  const attribution = readInvestigationAttribution(result?.attribution);
  const guidance = result?.memory_guidance;
  const hasGuidance = isMemoryGuidance(guidance);
  const stopReason = isInvestigationStopReason(result?.stop_reason) ? result.stop_reason : undefined;
  const hasOriginal = result && (result.selection || result.findings.length || result.observations.length);
  if (!status && !hasOriginal && !crossService && !overlaps?.length && !hasGuidance && !stopReason && !attribution) return null;

  const lookup: EvidenceLookup = {
    observations: new Map(result?.observations.map((item) => [item.evidence_id, item])),
    evidenceIds: new Set(evidenceIds),
    onFocusEvidence,
  };

  return (
    <section aria-labelledby="additional-investigation">
      <Card className="flex min-w-0 flex-col gap-3 p-3">
        <div>
          <h2 id="additional-investigation" className="text-sm font-semibold">
            Additional investigation
          </h2>
          <p className="text-xs text-muted-foreground">
            Confidence levels apply to these findings. See the RCA Report for the original assessment.
          </p>
          {stale && (
            <p className="mt-1 text-xs text-muted-foreground" role="status">
              Showing the last loaded investigation.
            </p>
          )}
        </div>
        {status && <StatusSummary status={status} stopReason={stopReason} />}
        {stopReason && <StopReason reason={stopReason} language={language} />}
        {attribution && <AttributionSummary attribution={attribution} lookup={lookup} />}
        {hasGuidance && <MemoryGuidanceSummary guidance={guidance} language={language} />}
        {crossService && (
          <ServiceReassessment
            result={crossService}
            language={language}
            originalService={result?.selection?.service}
            originalGuidance={hasGuidance ? guidance : undefined}
            originalStopReason={stopReason}
          />
        )}
        {overlaps && <CodeOverlaps overlaps={overlaps} lookup={lookup} />}
        {result && Boolean(hasOriginal) && (crossService ? (
          <details className="text-xs">
            <summary className="cursor-pointer font-medium">Original investigation evidence</summary>
            <div className="mt-2 space-y-3">
              <OriginalInvestigation result={result} lookup={lookup} investigatedService={attribution?.investigated_service} />
            </div>
          </details>
        ) : <OriginalInvestigation result={result} lookup={lookup} investigatedService={attribution?.investigated_service} />)}
      </Card>
    </section>
  );
}

function AttributionSummary({ attribution, lookup }: {
  attribution: InvestigationAttribution;
  lookup: EvidenceLookup;
}) {
  const { investigated_service, affected_services, cause_candidates } = attribution;
  return (
    <div className="space-y-2 text-xs">
      {(investigated_service || affected_services.length > 0) && (
        <dl className="space-y-1 break-words">
          {investigated_service && (
            <div>
              <dt className="inline font-medium">Service investigated</dt>{" "}
              <dd className="inline">{investigated_service}</dd>
            </div>
          )}
          {affected_services.length > 0 && (
            <div>
              <dt className="inline font-medium">Affected services</dt>{" "}
              <dd className="inline">{affected_services.join(", ")}</dd>
            </div>
          )}
        </dl>
      )}
      {cause_candidates.length > 0 && (
        <div className="space-y-2">
          <h3 className="font-semibold">Cause resource candidates</h3>
          <p className="text-muted-foreground">
            Confidence applies to supporting findings. Cause attribution remains provisional.
          </p>
          <ul className="space-y-2">
            {cause_candidates.map(({ resource, family, level, support_ids }, index) => (
              <li key={index} className="space-y-1 rounded-md border border-border p-2">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="break-all font-medium">{resource}</span>
                  {family && <span className="break-all text-muted-foreground">{family}</span>}
                  {Object.hasOwn(levels, level) && (
                    <Badge tone="outline">Finding confidence: {levels[level as keyof typeof levels]}</Badge>
                  )}
                </div>
                <EvidenceReferences label="Supporting evidence" ids={support_ids} lookup={lookup} />
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

function OriginalInvestigation({ result, lookup, investigatedService }: {
  result: NonNullable<InvestigationResponse["investigation"]>;
  lookup: EvidenceLookup;
  investigatedService?: string;
}) {
  const { selection } = result;
  return (
    <>
      {selection && (
        <dl className="space-y-1 break-words text-xs">
          {selection.service !== investigatedService && (
            <div>
              <dt className="inline font-medium">{investigatedService ? "Initially selected service" : "Service investigated"}</dt>{" "}
              <dd className="inline">{selection.service}</dd>
            </div>
          )}
          <div>
            <dt className="inline font-medium">Alert entry point</dt>{" "}
            <dd className="inline">{selection.entrypoint}</dd>
          </div>
          <div>
            <dt className="inline font-medium">Selection reason</dt>{" "}
            <dd className="inline">
              {selection.reason === "unique_leader"
                ? "Only service ranked first during initial triage."
                : "Investigation used the alert entry point."}
            </dd>
          </div>
        </dl>
      )}
      {groups.map(({ role, label }) => {
        const findings = result.findings
          .filter((finding) => finding.role === role)
          .sort((a, b) => levelPriority[a.level] - levelPriority[b.level]);
        if (!findings.length) return null;

        const visible = findings
          .slice(0, visibleFindingLimit)
          .filter(({ level }) => level !== "unknown" && level !== "rejected");
        const remaining = findings.slice(visible.length);
        return (
          <div key={role} className="space-y-2">
            <h3 className="text-xs font-semibold">{label}</h3>
            {visible.length > 0 ? (
              <FindingList findings={visible} lookup={lookup} />
            ) : (
              <p className="text-xs text-muted-foreground">
                All findings in this group are unknown or rejected.
              </p>
            )}
            {remaining.length > 0 && (
              <details className="text-xs">
                <summary className="cursor-pointer font-medium">
                  {label} ({remaining.length} more)
                </summary>
                <div className="mt-2">
                  <FindingList findings={remaining} lookup={lookup} />
                </div>
              </details>
            )}
          </div>
        );
      })}
      <Observations observations={result.observations} lookup={lookup} />
    </>
  );
}

function ServiceReassessment({
  result, language, originalService, originalGuidance, originalStopReason,
}: {
  result: CrossServiceInvestigation;
  language: ProseLanguage;
  originalService?: string;
  originalGuidance?: MemoryGuidance;
  originalStopReason?: InvestigationStopReason;
}) {
  const [selectedService, setSelectedService] = useState<string>();
  const services = [...result.services].sort(
    (left, right) => (left.rank ?? Infinity) - (right.rank ?? Infinity),
  );
  const rankCounts = new Map<number, number>();
  for (const { rank } of services) {
    if (rank !== null) rankCounts.set(rank, (rankCounts.get(rank) ?? 0) + 1);
  }
  const hasScopedDetails = services.some(({ memory_guidance, stop_reason }) =>
    isMemoryGuidance(memory_guidance) || isInvestigationStopReason(stop_reason),
  );
  const activeService = services.find(({ service }) => service === selectedService)
    ?? services.find(({ service }) => service === originalService)
    ?? services[0];
  const selectLabel = language === "ko" ? "조사 세부 정보를 볼 서비스" : "Service for investigation details";

  return (
    <div className="space-y-2 text-xs">
      <h3 className="font-semibold">Cross-service reassessment</h3>
      {hasScopedDetails && services.length > 1 && (
        <label lang={language} className="flex flex-wrap items-center gap-2">
          {selectLabel}
          <select
            className="max-w-full rounded-md border border-border bg-background p-1"
            value={activeService?.service}
            onChange={(event) => setSelectedService(event.target.value)}
          >
            {services.map(({ service }) => <option key={service} value={service}>{service}</option>)}
          </select>
        </label>
      )}
      {result.differential && <ComparisonCollectionStatus summary={result.differential} />}
      {result.relations.length > 0 && (
        <div className="space-y-1">
          <h4 className="font-medium">Propagation evidence</h4>
          <ul className="space-y-1">
            {result.relations.map(({ source, target, reason }, index) => (
              <li key={index} className="break-words">
                <span className="font-medium">{source} &rarr; {target}</span>{" · "}{reason}
              </li>
            ))}
          </ul>
        </div>
      )}
      <ul className="space-y-2">
        {services.map(({
          service, rank, original_rank, onset, role, findings, observations,
          code_correlations, status, ranking, differential, memory_guidance, stop_reason,
        }) => {
          const tied = rank !== null && (rankCounts.get(rank) ?? 0) > 1;
          const selected = service === activeService?.service;
          const isOriginalService = service === originalService;
          const stopReason = selected && isInvestigationStopReason(stop_reason) ? stop_reason : undefined;
          const showGuidance = selected && isMemoryGuidance(memory_guidance) &&
            !(isOriginalService && originalGuidance && sameMemoryGuidance(originalGuidance, memory_guidance));
          const lookup: EvidenceLookup = {
            observations: new Map(observations.map((item) => [item.evidence_id, item])),
            // Service-local IDs cannot be resolved against the incident evidence index.
            evidenceIds: new Set(),
          };
          return (
            <li key={service} className="space-y-2 rounded-md border border-border p-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="break-all font-medium">{service}</span>
                <Badge tone="outline">
                  {rank === null ? "Unranked" : `${tied ? "Tied rank" : "Rank"} ${rank}`}
                </Badge>
                {role && <span className="break-words capitalize">{role.replaceAll("_", " ")}</span>}
              </div>
              {(original_rank !== null || onset) && (
                <p className="flex flex-wrap gap-x-3 text-muted-foreground">
                  {original_rank !== null && <span>Initial rank {original_rank}</span>}
                  {onset && <span>Onset {formatTimestamp(onset)}</span>}
                </p>
              )}
              {status && <StatusSummary status={status} stopReason={stopReason} />}
              {stopReason && !(isOriginalService && stopReason === originalStopReason) && (
                <StopReason reason={stopReason} language={language} />
              )}
              {showGuidance && <MemoryGuidanceSummary guidance={memory_guidance} language={language} />}
              {(ranking || differential) && <RequestComparison ranking={ranking} differential={differential} />}
              <CodeOverlaps overlaps={code_correlations} lookup={lookup} />
              {(findings.length > 0 || observations.length > 0) && (
                <details>
                  <summary className="cursor-pointer font-medium">Evidence for {service}</summary>
                  <div className="mt-2 space-y-2">
                    {findings.length > 0 && <FindingList findings={findings} lookup={lookup} />}
                    <Observations observations={observations} lookup={lookup} />
                  </div>
                </details>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function CodeOverlaps({ overlaps, lookup }: { overlaps: CodeOverlap[]; lookup: EvidenceLookup }) {
  if (!overlaps.length) return null;
  return (
    <details className="text-xs">
      <summary className="cursor-pointer font-medium">Code and observation overlaps ({overlaps.length})</summary>
      <p className="mt-1 text-muted-foreground">These overlaps indicate correlation only.</p>
      <ul className="mt-2 space-y-2">
        {overlaps.map((overlap, index) => (
          <li key={index} className="space-y-1 rounded-md border border-border p-2">
            <p className="break-all font-mono">{overlap.file} · {overlap.function}</p>
            <p className="break-all font-mono">Before {overlap.before_sha}</p>
            <p className="break-all font-mono">After {overlap.after_sha}</p>
            <ul>
              {overlap.changed_lines.map(({ old, new: current }, spanIndex) => (
                <li key={spanIndex}>
                  {old && <span>Old lines {old.join("–")} </span>}
                  {current && <span>New lines {current.join("–")}</span>}
                </li>
              ))}
            </ul>
            <EvidenceReferences label="Observations" ids={overlap.evidence_ids} lookup={lookup} />
          </li>
        ))}
      </ul>
    </details>
  );
}

function Observations({ observations, lookup }: {
  observations: InvestigationObservation[];
  lookup: EvidenceLookup;
}) {
  if (!observations.length) return null;
  return (
    <details className="text-xs">
      <summary className="cursor-pointer font-medium">
        Observations ({observations.length})
      </summary>
      <ul className="mt-2 space-y-2">
        {observations.map((observation, index) => (
          <li key={index} className="rounded-md border border-border p-2">
            <EvidenceReference id={observation.evidence_id} lookup={lookup} />
            <ObservationDetails observation={observation} />
          </li>
        ))}
      </ul>
    </details>
  );
}

function FindingList({
  findings,
  lookup,
}: {
  findings: InvestigationFinding[];
  lookup: EvidenceLookup;
}) {
  return (
    <ul className="space-y-2">
      {findings.map((finding, index) => (
        <li key={index} className="space-y-2 rounded-md border border-border p-2 text-xs">
          <div className="flex flex-wrap items-center gap-2">
            <span className="break-words font-medium">
              {finding.title || finding.subject || finding.family}
            </span>
            {finding.title && finding.subject && (
              <span className="break-all text-muted-foreground">{finding.subject}</span>
            )}
            {finding.family === "open" ? (
              <span className="text-muted-foreground">Unconfirmed causal hypothesis</span>
            ) : finding.subject && finding.family && (
              <span className="break-all text-muted-foreground">{finding.family}</span>
            )}
            <Badge tone="outline">{levels[finding.level]}</Badge>
          </div>
          {finding.explanation && <p className="break-words">{finding.explanation}</p>}
          <EvidenceReferences label="Supporting evidence" ids={finding.support_ids} lookup={lookup} />
          <EvidenceReferences label="Counterevidence" ids={finding.counter_ids} lookup={lookup} />
          {finding.missing_signals.length > 0 && (
            <p className="break-words text-muted-foreground">
              <span className="font-medium">Missing signals</span>{" "}
              {finding.missing_signals.join(", ")}
            </p>
          )}
        </li>
      ))}
    </ul>
  );
}

function EvidenceReferences({
  label,
  ids,
  lookup,
}: {
  label: string;
  ids: string[];
  lookup: EvidenceLookup;
}) {
  if (!ids.length) return null;
  return (
    <details>
      <summary className="cursor-pointer font-medium">{label} ({ids.length})</summary>
      <ul className="mt-1 space-y-2 pl-3">
        {ids.map((id, index) => {
          const observation = lookup.observations.get(id);
          return (
            <li key={index}>
              <EvidenceReference id={id} lookup={lookup} />
              {observation && <ObservationDetails observation={observation} />}
            </li>
          );
        })}
      </ul>
    </details>
  );
}

function EvidenceReference({ id, lookup }: { id: string; lookup: EvidenceLookup }) {
  return lookup.onFocusEvidence && lookup.evidenceIds.has(id) ? (
    <Button
      variant="link"
      className="h-auto max-w-full whitespace-normal break-all p-0 text-left font-mono text-xs"
      onClick={() => lookup.onFocusEvidence?.(id)}
    >
      {id}
    </Button>
  ) : <span className="break-all font-mono">{id}</span>;
}

function ObservationDetails({ observation }: { observation: InvestigationObservation }) {
  const { service, subject, signal, source, at, value, baseline } = observation;
  return (
    <div className="space-y-1 break-words text-muted-foreground">
      <p>{[service, subject, signal, source, at && formatTimestamp(at)].filter(Boolean).join(" · ")}</p>
      {(value !== null || baseline !== null) && (
        <p className="flex flex-wrap gap-x-3">
          {value !== null && <span>Observed {String(value)}</span>}
          {baseline !== null && <span>Baseline {String(baseline)}</span>}
        </p>
      )}
    </div>
  );
}
