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
    "investigation_error" | "query_failure" | "telemetry_missing" |
    "time_budget" | "cost_budget" | "probe_budget" | "insufficient_evidence"
  )[];
}

export interface CrossServiceInvestigation {
  services: {
    service: string;
    original_rank: number | null;
    rank: number | null;
    onset: string | null;
    role: string;
    status?: InvestigationStatus;
    findings: InvestigationFinding[];
    observations: InvestigationObservation[];
    code_correlations: CodeOverlap[];
  }[];
  relations: { source: string; target: string; reason: string }[];
}

export interface InvestigationResponse {
  incident_id: string;
  status?: InvestigationStatus;
  investigation: {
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
