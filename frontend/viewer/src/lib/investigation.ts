export interface InvestigationFinding {
  family: string;
  subject: string;
  title?: string;
  level: "confirmed" | "highly_likely" | "likely" | "suspected" | "unknown" | "rejected";
  role: "direct" | "upstream";
  support_ids: string[];
  counter_ids: string[];
  missing_signals: string[];
  explanation: string;
}

export interface InvestigationObservation {
  evidence_id: string;
  service: string;
  subject: string;
  signal: string;
  source: string;
  at: string | null;
  value: string | number | boolean | null;
  baseline: string | number | boolean | null;
}

export interface CodeOverlap {
  file: string;
  function: string;
  before_sha: string;
  after_sha: string;
  changed_lines: { old: [number, number] | null; new: [number, number] | null }[];
  evidence_ids: string[];
}

export interface InvestigationStatus {
  execution: "partial" | "failed" | "limited" | "completed" | "unknown";
  assessment: "anomaly_observed" | "normal_observed" | "insufficient_evidence";
  queries: { success: number; failure: number; missing: number } | null;
  reasons: (
    "result_missing" | "investigation_error" | "query_failure" | "telemetry_missing" |
    "time_budget" | "cost_budget" | "probe_budget" | "insufficient_evidence"
  )[];
}

export interface ServiceRanking {
  score: number;
  status: "supported" | "counterevidence" | "held";
  adjustments: { reason: string; points: number }[];
}

export interface RequestMetricComparison {
  control_samples: number;
  affected_samples: number;
  control_value: number | null;
  affected_value: number | null;
  eligible: boolean;
}

export interface RequestRouteComparison {
  control_requests: number;
  affected_requests: number;
  control_present: number;
  affected_present: number;
  error_rate?: RequestMetricComparison;
  duration_ms?: RequestMetricComparison;
  self_ms?: RequestMetricComparison;
}

export interface RequestCohortComparison {
  status: "insufficient" | "positive" | "negative" | "neutral" | "mixed";
  eligible_routes: number;
  route_count: number;
  routes: RequestRouteComparison[];
}

export type RequestDifferential = Partial<Record<"error" | "latency", RequestCohortComparison>>;

export interface RequestComparisonSummary {
  status: "success" | "insufficient" | "unavailable" | "failed" | "invalid_config" | "budget_exceeded";
  http_requests?: number;
  cost?: number;
}

export interface CrossServiceInvestigation {
  differential?: RequestComparisonSummary;
  services: {
    service: string;
    original_rank: number | null;
    rank: number | null;
    onset: string | null;
    role: string;
    status?: InvestigationStatus;
    stop_reason?: InvestigationStopReason;
    memory_guidance?: MemoryGuidance;
    ranking?: ServiceRanking;
    differential?: RequestDifferential;
    findings: InvestigationFinding[];
    observations: InvestigationObservation[];
    code_correlations: CodeOverlap[];
  }[];
  relations: { source: string; target: string; reason: string }[];
}

const investigationStopReasons = [
  "time_budget", "cost_budget", "probe_budget", "result_missing", "investigation_error", "probes_exhausted",
  "sufficient_evidence",
] as const;

export type InvestigationStopReason = (typeof investigationStopReasons)[number];

export function isInvestigationStopReason(value: unknown): value is InvestigationStopReason {
  return investigationStopReasons.some((reason) => reason === value);
}

const memoryGuidanceStatuses = ["matched", "no_match", "review", "unavailable", "shadow"] as const;
const memoryGuidanceKeyFields = ["suggested_keys", "used_keys", "countercheck_keys", "missing_keys"] as const;

export type MemoryGuidance = {
  status: (typeof memoryGuidanceStatuses)[number];
} & Record<(typeof memoryGuidanceKeyFields)[number], string[]>;

export function sameMemoryGuidance(left: MemoryGuidance, right: MemoryGuidance): boolean {
  return left.status === right.status && memoryGuidanceKeyFields.every((field) =>
    left[field].length === right[field].length && left[field].every((key, index) => key === right[field][index]),
  );
}

export function isMemoryGuidance(value: unknown): value is MemoryGuidance {
  if (!value || typeof value !== "object" || !("status" in value)) return false;
  if (!memoryGuidanceStatuses.some((status) => status === value.status)) return false;

  const fields = value as Record<string, unknown>;
  return memoryGuidanceKeyFields.every((field) => {
    const keys = fields[field];
    return Array.isArray(keys) && keys.every((key) => typeof key === "string");
  });
}

export interface InvestigationResponse {
  incident_id: string;
  status?: InvestigationStatus;
  investigation: {
    attribution?: InvestigationAttribution;
    memory_guidance?: MemoryGuidance;
    stop_reason?: InvestigationStopReason;
    findings: InvestigationFinding[];
    observations: InvestigationObservation[];
    cross_service?: CrossServiceInvestigation;
    code_correlations?: CodeOverlap[];
    selection?: {
      service: string;
      entrypoint: string;
      reason: "unique_leader" | "entrypoint";
    };
  } | null;
}

export interface InvestigationAttribution {
  investigated_service: string;
  affected_services: string[];
  cause_candidates: {
    resource: string;
    family: string;
    level: string;
    support_ids: string[];
  }[];
}

function attributionText(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function attributionList(value: unknown): string[] {
  return Array.isArray(value) ? [...new Set(value.map(attributionText).filter(Boolean))] : [];
}

export function readInvestigationAttribution(value: unknown): InvestigationAttribution | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return;

  const raw = value as Record<string, unknown>;
  const investigated_service = attributionText(raw.investigated_service);
  const affected_services = attributionList(raw.affected_services);
  const cause_candidates = Array.isArray(raw.cause_candidates) ? raw.cause_candidates.flatMap((entry: unknown) => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
    const candidate = entry as Record<string, unknown>;
    const resource = attributionText(candidate.resource);
    if (!resource) return [];

    return [{
      resource,
      family: attributionText(candidate.family),
      level: attributionText(candidate.level),
      support_ids: attributionList(candidate.support_ids),
    }];
  }) : [];

  if (investigated_service || affected_services.length || cause_candidates.length) {
    return { investigated_service, affected_services, cause_candidates };
  }
}
