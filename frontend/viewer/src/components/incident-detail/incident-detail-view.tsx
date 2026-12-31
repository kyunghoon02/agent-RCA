"use client";

import * as React from "react";
import dynamic from "next/dynamic";
import Link from "next/link";
import { ArrowLeft, Clock, Database, FileText, Layers, LayoutDashboard } from "lucide-react";
import { EmptyState } from "@/components/empty-state";
import { EntityRefLabel } from "@/components/entity-ref";
import {
  DemoDataNotice,
  DisconnectedNotice,
  StaleDataNotice,
  TruncationNotice,
} from "@/components/notices";
import { IncidentStatusBadge, SeverityBadge } from "@/components/status";
import { usePublishViewerStatus } from "@/components/viewer-status";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { getViewerAdapter, ViewerApiError } from "@/lib/adapter";
import { DEFAULT_POLL_INTERVAL_MS } from "@/lib/config";
import { formatTimestamp } from "@/lib/format";
import { usePollingResource } from "@/lib/hooks/use-polling-resource";
import { deriveLifecycle, entityNamespace, reachedStatusesFromTimeline } from "@/lib/lifecycle";
import type { IncidentDetail, IncidentWorkState } from "@/lib/types";
import type { InvestigationResponse } from "@/lib/investigation";
import { RefreshControls } from "@/components/incidents/refresh-controls";
import { hasKoreanProse, type ProseLanguage } from "@/lib/report-language";
import { deriveDiagnosis } from "@/lib/diagnosis";
import { readAnalysisUpdate } from "@/lib/analysis-update";
import { DiagnosisPanel } from "./diagnosis-panel";
import { LifecycleStepper } from "./lifecycle-stepper";
import { InvestigationPanel } from "./investigation-panel";
import { WorkQueueCards } from "./work-queue-cards";
import { OverviewTab as Overview } from "./tabs/overview-tab";

const loading = () => <Skeleton className="h-32 w-full" role="status" aria-label="Loading tab" />;
const ContextTab = React.memo(dynamic(() => import("./tabs/context-tab").then((mod) => mod.ContextTab), { loading }));
const EvidenceTab = React.memo(dynamic(() => import("./tabs/evidence-tab").then((mod) => mod.EvidenceTab), { loading }));
const ReportTab = React.memo(dynamic(() => import("./tabs/report-tab").then((mod) => mod.ReportTab), { loading }));
const TimelineTab = React.memo(dynamic(() => import("./tabs/timeline-tab").then((mod) => mod.TimelineTab), { loading }));
const OverviewTab = React.memo(Overview);
const IncidentDiagnosis = React.memo(DiagnosisPanel);

const COMPLETED_POLL_INTERVAL_MS = 15_000;

// Compare the complete wire payload, including changes outside incident.updated_at.
function samePayload<T>(previous: T, next: T): boolean {
  return previous === next || JSON.stringify(previous) === JSON.stringify(next);
}

function hasPendingWork(work: IncidentWorkState | null): boolean {
  return [work?.collection, work?.localization, work?.analysis].some(
    (stage) => stage?.state === "READY" || stage?.state === "RUNNING",
  );
}

/** RCA Report sits second: it is the primary Agent output, not an artifact. */
const TABS = [
  { value: "overview", label: "Overview", icon: LayoutDashboard },
  { value: "report", label: "RCA Report", icon: FileText },
  { value: "evidence", label: "Evidence", icon: Database },
  { value: "context", label: "Frozen Context", icon: Layers },
  { value: "timeline", label: "Timeline", icon: Clock },
] as const;

export function IncidentDetailView({ incidentId }: { incidentId: string }) {
  const adapter = React.useMemo(() => getViewerAdapter(), []);
  const [polling, setPolling] = React.useState(true);
  const [selectedInterval, setSelectedInterval] = React.useState<number | null>(null);
  const [slowPolling, setSlowPolling] = React.useState(false);
  const [language, setLanguage] = React.useState<ProseLanguage>("ko");
  const [tab, setTab] = React.useState<string>("overview");
  const [focusedEvidenceId, setFocusedEvidenceId] = React.useState<string | null>(null);
  const intervalMs = selectedInterval ??
    (slowPolling ? COMPLETED_POLL_INTERVAL_MS : DEFAULT_POLL_INTERVAL_MS);

  const detailFetcher = React.useCallback(
    (signal: AbortSignal) => adapter.getIncidentDetail(incidentId, signal),
    [adapter, incidentId],
  );
  const workFetcher = React.useCallback(
    (signal: AbortSignal) => adapter.getIncidentWorkState(incidentId, signal),
    [adapter, incidentId],
  );

  const detail = usePollingResource<IncidentDetail>({
    fetcher: detailFetcher,
    fetchKey: `detail:${incidentId}`,
    intervalMs: polling ? intervalMs : 0,
    isEqual: samePayload,
  });

  const work = usePollingResource<IncidentWorkState>({
    fetcher: workFetcher,
    fetchKey: `work:${incidentId}`,
    intervalMs: polling ? intervalMs : 0,
    isEqual: samePayload,
  });

  const investigation = usePollingResource<InvestigationResponse | null>({
    fetcher: (signal) => adapter.getIncidentInvestigation?.(incidentId, signal) ?? Promise.resolve(null),
    fetchKey: `investigation:${incidentId}`,
    intervalMs: polling ? intervalMs : 0,
    enabled: Boolean(adapter.getIncidentInvestigation),
    isEqual: samePayload,
  });

  const status = detail.data?.incident.status;
  const complete = status === "REPORTED" || status === "PARTIAL" || status === "FAILED";
  React.useEffect(() => {
    setSlowPolling(complete && work.data !== null && !hasPendingWork(work.data) &&
      !detail.error && !work.error);
  }, [complete, detail.error, work.data, work.error]);

  const data = detail.data;
  const analysisUpdate = React.useMemo(
    () => data?.incident.incident_id === incidentId
      ? readAnalysisUpdate(data.analysis_update, data.reports)
      : undefined,
    [data, incidentId],
  );
  const workData = work.data;
  const lifecycle = React.useMemo(() => data && deriveLifecycle(
    data.incident.status,
    reachedStatusesFromTimeline(data.timeline),
  ), [data]);
  const diagnosis = React.useMemo(
    () => data && deriveDiagnosis(data.incident, workData, data.reports),
    [data, workData],
  );

  usePublishViewerStatus({
    mode: adapter.mode,
    error: detail.error,
    isStale: detail.isStale,
    lastUpdatedAt: detail.lastUpdatedAt,
  });

  /** Evidence IDs are cross-referenced everywhere; one click jumps to the item. */
  const focusEvidence = React.useCallback((evidenceId: string) => {
    setFocusedEvidenceId(evidenceId);
    setTab("evidence");
  }, []);
  const openReport = React.useCallback(() => setTab("report"), []);

  const { refresh: refreshDetail } = detail;
  const { refresh: refreshWork } = work;
  const { refresh: refreshInvestigation } = investigation;
  const refreshAll = React.useCallback(() => {
    refreshDetail();
    refreshWork();
    refreshInvestigation();
  }, [refreshDetail, refreshWork, refreshInvestigation]);

  if (detail.isLoading) return <DetailSkeleton />;

  if (!data || !lifecycle || !diagnosis) {
    const notFound =
      detail.error instanceof ViewerApiError && detail.error.kind === "not-found";
    return (
      <div className="flex flex-col gap-3">
        <BackLink />
        {notFound ? (
          <EmptyState
            icon={FileText}
            title={`Incident ${incidentId} was not found`}
            description="It may have been removed, or the identifier may be wrong."
          />
        ) : (
          detail.error && <DisconnectedNotice error={detail.error} />
        )}
        <Button
          variant="outline"
          className="w-fit"
          onClick={refreshAll}
          disabled={detail.isFetching}
        >
          {detail.isFetching ? "Retrying…" : "Retry loading incident"}
        </Button>
      </div>
    );
  }

  const incident = data.incident;
  const namespace = entityNamespace(incident.source_entity);

  // overflow-x-clip, not -hidden: `overflow-x: hidden` forces `overflow-y` to
  // `auto`, which turns this wrapper into a scroll container that swallows
  // scrollIntoView from Evidence deep links. `clip` clips horizontally without
  // creating one.
  return (
    <div className="flex min-w-0 flex-col gap-3 overflow-x-clip [--text-sm:14px] [--text-xs:12px]">
      <BackLink />

      <header className="min-w-0">
        <div className="flex flex-wrap items-center gap-2">
          <h1 className="break-words text-xl font-semibold tracking-tight sm:text-2xl">
            {incident.alert.name}
          </h1>
          <SeverityBadge severity={incident.severity} />
        </div>
        <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
          <EntityRefLabel entity={incident.source_entity} showNamespace={false} />
          {namespace && <span>Namespace {namespace}</span>}
          <span className="tabular">Incident start {formatTimestamp(incident.window.incident_start)}</span>
        </div>
      </header>
      {detail.isStale && detail.error && (
        <StaleDataNotice error={detail.error} lastUpdatedAt={detail.lastUpdatedAt} />
      )}
      <IncidentDiagnosis
        incident={incident}
        work={work.data}
        reports={data.reports}
        diagnosis={diagnosis}
        analysisUpdate={analysisUpdate}
        updateLanguage={language}
        evidence={data.evidence}
        language={tab === "report" && data.reports[0] && hasKoreanProse(data.reports[0].report) ? language : "en"}
        onOpenReport={tab !== "report" ? openReport : undefined}
        onFocusEvidence={focusEvidence}
      />

      <Tabs value={tab} onValueChange={setTab}>
        <TabsList>
          {TABS.map(({ value, label, icon: Icon }) => (
            <TabsTrigger key={value} value={value}>
              <Icon className="size-3.5" aria-hidden="true" />
              {label}
              <TabCount value={value} detail={data} />
            </TabsTrigger>
          ))}
        </TabsList>

        <TabsContent value="overview">
          <OverviewTab detail={data} />
        </TabsContent>
        <TabsContent value="evidence">
          <EvidenceTab
            evidence={data.evidence}
            contexts={data.contexts}
            reports={data.reports}
            focusedEvidenceId={focusedEvidenceId}
          />
        </TabsContent>
        <TabsContent value="context">
          <ContextTab
            contexts={data.contexts}
            evidence={data.evidence}
            incidentStatus={incident.status}
            onFocusEvidence={focusEvidence}
          />
        </TabsContent>
        <TabsContent value="report">
          <ReportTab
            incident={incident}
            reports={data.reports}
            agentRuns={data.agent_runs}
            languagePreference={language}
            onLanguageChange={setLanguage}
            work={work.data}
            onFocusEvidence={focusEvidence}
          />
        </TabsContent>
        <TabsContent value="timeline">
          <TimelineTab
            timeline={data.timeline}
            evidence={data.evidence}
            onFocusEvidence={focusEvidence}
          />
        </TabsContent>
      </Tabs>

      {investigation.data?.incident_id === incidentId &&
        (investigation.data.investigation || (complete && investigation.data.status)) && (
        <InvestigationPanel
          key={incidentId}
          language={language}
          result={investigation.data.investigation}
          status={investigation.data.status}
          evidenceIds={data.evidence.map((item) => item.evidence_id)}
          onFocusEvidence={focusEvidence}
          stale={investigation.isStale}
        />
      )}
      <TruncationNotice truncated={data.truncated} />
      {adapter.mode === "fixture" && <DemoDataNotice />}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="break-all font-mono text-xs text-muted-foreground">{incident.incident_id}</span>
        <RefreshControls
          polling={polling}
          onPollingChange={setPolling}
          intervalMs={intervalMs}
          onIntervalChange={setSelectedInterval}
          automatic={selectedInterval === null}
          onAutomaticInterval={() => setSelectedInterval(null)}
          onRefresh={refreshAll}
          isFetching={detail.isFetching || work.isFetching}
        />
      </div>
      <details className="rounded-lg border border-border p-3">
        <summary className="cursor-pointer text-sm font-semibold">Pipeline and workers</summary>
        <div className="mt-3 flex flex-col gap-3">
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <IncidentStatusBadge status={incident.status} />
            <span>Triggered {formatTimestamp(incident.triggered_at)}</span>
            <span>Updated {formatTimestamp(incident.updated_at)}</span>
          </div>
          <LifecycleStepper steps={lifecycle} />
          <WorkQueueCards incident={incident} work={work.data} isLoading={work.isLoading} />
        </div>
      </details>
    </div>
  );
}

function TabCount({ value, detail }: { value: string; detail: IncidentDetail }) {
  const counts: Record<string, number | null> = {
    overview: null,
    evidence: detail.evidence.length,
    context: detail.contexts.length,
    report: detail.reports.length,
    timeline: detail.timeline.length,
  };
  const count = counts[value];
  if (count === null || count === undefined) return null;
  return <span className="tabular text-xs text-muted-foreground">{count}</span>;
}

function BackLink() {
  return (
    <Button asChild variant="ghost" size="sm" className="w-fit -ml-1">
      <Link href="/incidents">
        <ArrowLeft className="size-3.5" aria-hidden="true" />
        All Incidents
      </Link>
    </Button>
  );
}

function DetailSkeleton() {
  return (
    <div className="flex flex-col gap-3">
      <Skeleton className="h-7 w-32" />
      <Card className="p-3">
        <Skeleton className="h-5 w-full max-w-64" />
        <Skeleton className="mt-2 h-4 w-full max-w-96" />
        <Skeleton className="mt-4 h-12 w-full" />
      </Card>
      <div className="grid gap-2 md:grid-cols-3">
        {Array.from({ length: 3 }, (_, index) => (
          <Skeleton key={index} className="h-48" />
        ))}
      </div>
      <Skeleton className="h-9 w-full max-w-96" />
      <Skeleton className="h-64 w-full" />
    </div>
  );
}
