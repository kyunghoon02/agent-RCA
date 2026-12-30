# 주간 SLI 임계값

[standalone-adapter.yaml](standalone-adapter.yaml)의 `sli` 아래에 `seasonal_weeks: 5`를 추가하면 분석과 복구 검증에서 알림을 발생시킨 진입점 SLI가 주간 이력을 사용한다. 기본값 `0`은 이전 임계값과 쿼리 동작을 유지한다. 활성화 범위는 3~8주다.

각 주의 표본은 장애의 onset lead 경계부터 `baseline_seconds` 동안의 UTC 구간을 주 단위로 이동해 수집한다. 요청량이 충분하고 실패율이 `failure_rate_minimum` 미만인 시점만 포함한다. 표본 수와 커버리지 기준을 충족한 주가 적어도 3주 필요하다. 각 주의 중앙값을 구하고, 주간 중앙값과 MAD(중앙절대편차)에 기존 최소 상승폭을 함께 적용한다. 최종 임계값은 기존 직전 기준과 주간 기준 중 높은 값이다.

Evidence 및 Report의 `threshold_basis`에는 사용한 주의 offset, 직전 기준, 주간 기준과 fallback 사유가 기록된다. 주간 이력이 부족하면 직전 기준을 적용한다. 지연 시간은 주당 최대 3개 쿼리, 실패율은 최대 2개 쿼리가 필요하다. 현재 구간을 수집하고 남은 `max_queries`와 시간 예산으로 조회하며, 복구에서는 기존 쿼리 7개를 예약한다. 복구 검증도 장애 발생 시점의 구간을 기준으로 이력을 다시 조회한다. 다운스트림 비교 및 알림 대상이 아닌 복구 SLI는 기존 기준을 사용한다.

Prometheus에서도 주간 p95 알림을 쓰려면 [standalone-seasonal-alerts.yaml](standalone-seasonal-alerts.yaml)을 기존 standalone 알림 규칙 파일 대신 `rule_files`에 등록한다. 이 예시는 평가 시점 직전 20분을 일주일씩 이동한 3개 구간과 기존 500ms 하한을 사용한다. 최소 3주 이상의 녹화 규칙 시계열을 보존해야 하며, 이력을 모으는 동안은 500ms와 최소 요청량을 적용한다. RCA는 장애 구간에 맞춘 별도의 비교를 수행하므로 두 임계값은 서로 다를 수 있다.

주간 offset은 UTC 기준이다. DST를 따르는 현지 시간이나 휴일은 별도로 보정하지 않는다.
