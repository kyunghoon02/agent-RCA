import type { RcaReport } from "./types";

/** Language of the sentences written during analysis. Labels are unaffected. */
export type ProseLanguage = "ko" | "en";

/** True when the Report carries a Korean rendering of any analysis sentence. */
export function hasKoreanProse(report: RcaReport): boolean {
  return (
    report.root_cause?.summary_ko !== undefined ||
    report.hypotheses.some(
      (hypothesis) =>
        hypothesis.summary_ko !== undefined || hypothesis.missing_evidence_ko !== undefined,
    ) ||
    report.remediation.suggestions_ko !== undefined ||
    report.remediation.verification_conditions_ko !== undefined ||
    report.limitations_ko !== undefined
  );
}

/**
 * The sentence in the requested language. A field without a Korean rendering
 * is shown as written rather than left blank.
 */
export function proseText(
  original: string,
  korean: string | undefined,
  language: ProseLanguage,
): string {
  return language === "ko" && korean !== undefined ? korean : original;
}

export function proseItems(
  original: string[],
  korean: string[] | undefined,
  language: ProseLanguage,
): string[] {
  return language === "ko" && korean !== undefined ? korean : original;
}
