import type { RequestCohortComparison, RequestDifferential, ServiceRanking } from "@/lib/investigation";

const rankingLabels: Record<ServiceRanking["status"], string> = {
  supported: "지지 근거 있음",
  counterevidence: "반대 근거 있음",
  held: "유지",
};

const reasonLabels: Partial<Record<string, string>> = {
  error_request_difference: "오류군에서 서비스 오류율 증가",
  error_request_counterevidence: "오류군에서 서비스 오류율 감소",
  latency_request_difference: "지연군에서 서비스 자체 처리 시간 증가",
  latency_request_counterevidence: "지연군에서 서비스 자체 처리 시간 감소",
  direct_finding_counterevidence: "직접 조사 결과의 반대 근거",
  supported_direct_finding: "관측으로 뒷받침된 직접 조사 결과",
  independent_observation_sources: "독립된 관측 출처",
  deployment_code_overlap: "배포 코드와 관측 위치가 겹침",
  possible_propagation: "장애 전파 가능성",
  earlier_corroborating_onset: "다른 근거와 일치하는 조기 이상 발생",
  counterevidence_caps_priority: "반대 근거에 따른 점수 상한 적용",
};

const cohortLabels: Record<RequestCohortComparison["status"], string> = {
  insufficient: "비교에 필요한 표본 부족",
  positive: "영향군 수치 증가",
  negative: "영향군 수치 감소",
  neutral: "기준을 넘는 차이 없음",
  mixed: "라우트별 비교 결과가 엇갈림",
};

const metricLabels = {
  error_rate: "서비스 오류율",
  duration_ms: "전체 처리 시간 중앙값",
  self_ms: "자체 처리 시간 중앙값",
} as const;

const metrics = ["error_rate", "duration_ms", "self_ms"] as const;
const number = new Intl.NumberFormat("ko-KR", { maximumFractionDigits: 2 });
const percent = new Intl.NumberFormat("ko-KR", { style: "percent", maximumFractionDigits: 2 });
const signed = new Intl.NumberFormat("ko-KR", { signDisplay: "exceptZero" });

function measurement(value: number | null, metric: typeof metrics[number]) {
  if (value === null) return "측정 없음";
  return metric === "error_rate" ? percent.format(value) : `${number.format(value)} ms`;
}

export function RequestComparison({ ranking, differential }: {
  ranking?: ServiceRanking;
  differential?: RequestDifferential;
}) {
  return (
    <details lang="ko" className="text-xs">
      <summary className="cursor-pointer font-medium">순위 근거와 요청 비교</summary>
      <div className="mt-2 space-y-3">
        {ranking && (
          <div className="space-y-1">
            <p className="font-medium">
              순위 조정 점수 {signed.format(ranking.score)}점 · {rankingLabels[ranking.status]}
            </p>
            <ul className="space-y-1 text-muted-foreground">
              {ranking.adjustments.map(({ reason, points }) => {
                const label = reasonLabels[reason];
                return label && <li key={reason}>{label} ({signed.format(points)}점)</li>;
              })}
            </ul>
          </div>
        )}
        {differential && <p className="text-muted-foreground">같은 라우트의 요청을 비교한 결과입니다.</p>}
        {differential?.error && <Cohort title="오류 요청 비교" affected="오류군" comparison={differential.error} />}
        {differential?.latency && <Cohort title="지연 요청 비교" affected="지연군" comparison={differential.latency} />}
      </div>
    </details>
  );
}

function Cohort({ title, affected, comparison }: {
  title: string;
  affected: string;
  comparison: RequestCohortComparison;
}) {
  const { routes, status, eligible_routes, route_count } = comparison;
  return (
    <section className="space-y-2">
      <h4 className="font-medium">{title}</h4>
      <p className="text-muted-foreground">
        {cohortLabels[status]} · 비교 기준 충족 라우트 {eligible_routes}/{route_count}
      </p>
      {routes.length < route_count && <p className="text-muted-foreground">표시된 라우트 {routes.length}/{route_count}</p>}
      {routes.map((route, index) => (
        <div key={index} className="space-y-1 overflow-x-auto rounded-md border border-border p-2">
          <table className="w-full text-left">
            <caption className="mb-1 text-left font-medium">라우트 {index + 1}</caption>
            <thead>
              <tr><th scope="col">측정 항목</th><th scope="col">정상군</th><th scope="col">{affected}</th><th scope="col">비교 기준</th></tr>
            </thead>
            <tbody>
              <tr>
                <th scope="row" className="font-normal">서비스 호출이 있는 요청</th>
                <td>{route.control_present}/{route.control_requests}건</td>
                <td>{route.affected_present}/{route.affected_requests}건</td>
                <td />
              </tr>
              {metrics.map((metric) => {
                const data = route[metric];
                return data && (
                  <tr key={metric}>
                    <th scope="row" className="font-normal">{metricLabels[metric]}</th>
                    <td>{measurement(data.control_value, metric)} ({data.control_samples}건)</td>
                    <td>{measurement(data.affected_value, metric)} ({data.affected_samples}건)</td>
                    <td>{data.eligible ? "충족" : "표본 부족"}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ))}
    </section>
  );
}
