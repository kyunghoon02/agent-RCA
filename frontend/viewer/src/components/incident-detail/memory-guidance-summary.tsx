import type { MemoryGuidance } from "@/lib/investigation";
import type { ProseLanguage } from "@/lib/report-language";

const copy = {
  en: {
    title: "Investigation memory",
    source: "Historical hints guide what to check. Current findings rely on observations from this incident.",
    status: {
      matched: "Relevant historical hints matched.",
      no_match: "No historical hints matched. Continue with current incident signals.",
      review: "Historical hints need review before use.",
      unavailable: "Historical guidance was unavailable. Continue with current incident signals.",
      shadow: "Shadow mode recorded suggestions for evaluation only.",
    },
    suggested: "Suggested checks",
    used: "Hints used to guide checks",
    countercheck: "Counterchecks",
    missing: "Missing data to collect for the incident window",
  },
  ko: {
    title: "조사 메모리",
    source: "과거 기록은 확인할 항목을 고르는 데 참고합니다. 현재 조사 결과의 근거는 이번 장애에서 관측한 데이터입니다.",
    status: {
      matched: "관련 과거 기록에서 확인할 항목을 찾았습니다.",
      no_match: "관련 과거 기록을 찾지 못했습니다. 이번 장애의 신호를 확인하세요.",
      review: "과거 기록을 참고하기 전에 검토가 필요합니다.",
      unavailable: "과거 기록을 조회할 수 없었습니다. 이번 장애의 신호를 확인하세요.",
      shadow: "섀도 모드에서 평가용으로만 제안 항목을 기록했습니다.",
    },
    suggested: "제안된 확인 항목",
    used: "확인 항목 선정에 참고한 기록",
    countercheck: "가설을 반박할 수 있는 확인 항목",
    missing: "장애 시간대에 추가로 수집할 데이터",
  },
} satisfies Record<ProseLanguage, {
  title: string;
  source: string;
  status: Record<MemoryGuidance["status"], string>;
  suggested: string;
  used: string;
  countercheck: string;
  missing: string;
}>;

export function MemoryGuidanceSummary({ guidance, language }: {
  guidance: MemoryGuidance;
  language: ProseLanguage;
}) {
  const labels = copy[language];
  const rows = [
    { label: labels.suggested, keys: guidance.suggested_keys },
    { label: labels.used, keys: guidance.used_keys },
    { label: labels.countercheck, keys: guidance.countercheck_keys },
    { label: labels.missing, keys: guidance.missing_keys },
  ].filter(({ keys }) => keys.length > 0);

  return (
    <div lang={language} className="space-y-1 rounded-md border border-border p-2 text-xs">
      <h3 className="font-semibold">{labels.title}</h3>
      <p>{labels.status[guidance.status]}</p>
      <p className="text-muted-foreground">{labels.source}</p>
      {rows.length > 0 && (
        <dl className="space-y-1">
          {rows.map(({ label, keys }) => (
            <div key={label}>
              <dt className="inline font-medium">{label}</dt>{" "}
              <dd className="inline break-all font-mono text-muted-foreground">{keys.join(", ")}</dd>
            </div>
          ))}
        </dl>
      )}
    </div>
  );
}
