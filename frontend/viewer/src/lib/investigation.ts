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

export interface InvestigationResponse {
  incident_id: string;
  investigation: {
    findings: InvestigationFinding[];
    observations: InvestigationObservation[];
    selection?: {
      service: string;
      entrypoint: string;
      reason: "unique_leader" | "entrypoint";
    };
  } | null;
}
