"use client";

import * as React from "react";
import { Inbox, SearchX, SlidersHorizontal } from "lucide-react";
import { EmptyState } from "@/components/empty-state";
import {
  DemoDataNotice,
  DisconnectedNotice,
  StaleDataNotice,
} from "@/components/notices";
import { usePublishViewerStatus } from "@/components/viewer-status";
import { Card } from "@/components/ui/card";
import { getViewerAdapter } from "@/lib/adapter";
import { DEFAULT_PAGE_SIZE, DEFAULT_POLL_INTERVAL_MS } from "@/lib/config";
import { usePollingResource } from "@/lib/hooks/use-polling-resource";
import { INCIDENT_STATUSES, SEVERITIES, type IncidentListQuery, type IncidentListResult, type IncidentStatus } from "@/lib/types";
import {
  hasCollectorProblems,
  hasGroupableRepeats,
  hasStableEntityIdentity,
  QUICK_FILTERS,
  type QuickFilter,
} from "@/lib/incident-list";
import { Button } from "@/components/ui/button";
import { CursorPagination } from "./pagination";
import { EMPTY_FILTERS, IncidentFilters, type FilterState } from "./incident-filters";
import { IncidentTable, IncidentTableSkeleton } from "./incident-table";
import { RefreshControls } from "./refresh-controls";
import { SummaryCards } from "./summary-cards";

function buildQuery(filters: FilterState, cursor: string | null): IncidentListQuery {
  return {
    schema_version: "1.0.0",
    statuses: filters.statuses,
    severities: filters.severities,
    namespace: filters.namespace.trim() || null,
    search: filters.search.trim() || null,
    limit: DEFAULT_PAGE_SIZE,
    cursor,
  };
}

interface StoredListState {
  filters: FilterState;
  cursorStack: (string | null)[];
  quickFilterId: string | null;
  order: "recent" | "severity";
}

function restoreListState(key: string): StoredListState | null {
  try {
    const saved: StoredListState | null = JSON.parse(sessionStorage.getItem(key) ?? "null");
    if (!saved) return null;
    const { filters, cursorStack, quickFilterId, order } = saved;
    if (
      !Array.isArray(filters?.statuses) ||
      !filters.statuses.every((status) => INCIDENT_STATUSES.includes(status)) ||
      !Array.isArray(filters.severities) ||
      !filters.severities.every((severity) => SEVERITIES.includes(severity)) ||
      typeof filters.namespace !== "string" ||
      typeof filters.search !== "string" ||
      !Array.isArray(cursorStack) ||
      cursorStack[0] !== null ||
      !cursorStack.slice(1).every((cursor) => typeof cursor === "string") ||
      (quickFilterId !== null && !QUICK_FILTERS.some((filter) => filter.id === quickFilterId)) ||
      (order !== "recent" && order !== "severity")
    ) return null;

    return saved;
  } catch {
    return null;
  }
}

export function IncidentListView() {
  const adapter = React.useMemo(() => getViewerAdapter(), []);

  const [filters, setFilters] = React.useState<FilterState>(EMPTY_FILTERS);
  const [cursorStack, setCursorStack] = React.useState<(string | null)[]>([null]);
  const [polling, setPolling] = React.useState(true);
  const [intervalMs, setIntervalMs] = React.useState(DEFAULT_POLL_INTERVAL_MS);
  const [selectedId, setSelectedId] = React.useState<string | null>(null);
  const [quickFilterId, setQuickFilterId] = React.useState<string | null>(null);
  const [collapseRepeats, setCollapseRepeats] = React.useState(true);

  const [order, setOrder] = React.useState<StoredListState["order"]>("recent");
  const [ready, setReady] = React.useState(false);
  const [showFilters, setShowFilters] = React.useState(false);
  const storageKey = `viewer:incident-list:v1:${adapter.mode}`;

  React.useEffect(() => {
    const saved = restoreListState(storageKey);
    if (saved) {
      setFilters(saved.filters);
      setCursorStack(saved.cursorStack);
      setQuickFilterId(saved.quickFilterId);
      setOrder(saved.order);
    }
    setReady(true);
  }, [storageKey]);

  React.useEffect(() => {
    if (!ready) return;
    try {
      sessionStorage.setItem(storageKey, JSON.stringify({ filters, cursorStack, quickFilterId, order }));
    } catch {
      // The list still works with browser storage disabled.
    }
  }, [cursorStack, filters, order, quickFilterId, ready, storageKey]);

  const cursor = cursorStack[cursorStack.length - 1] ?? null;
  const query = React.useMemo(() => buildQuery(filters, cursor), [filters, cursor]);

  const fetcher = React.useCallback(
    (signal: AbortSignal) => adapter.listIncidents(query, signal),
    [adapter, query],
  );

  // Pausing zeroes the interval rather than disabling the resource, so the
  // first load still happens and the rows already on screen are kept.
  const { data, error, isLoading, isFetching, isStale, lastUpdatedAt, refresh } =
    usePollingResource<IncidentListResult>({
      fetcher,
      fetchKey: JSON.stringify(query),
      intervalMs: polling ? intervalMs : 0,
      enabled: ready,
    });

  usePublishViewerStatus({
    mode: adapter.mode,
    error,
    isStale,
    lastUpdatedAt,
  });

  /** Changing filters starts a new cursor chain: old cursors are filter-bound. */
  const applyFilters = React.useCallback((next: FilterState) => {
    setFilters(next);
    setCursorStack([null]);
  }, []);

  const applyStatuses = React.useCallback(
    (statuses: IncidentStatus[]) => {
      setQuickFilterId(null);
      applyFilters({ ...filters, statuses });
    },
    [applyFilters, filters],
  );

  const toggleQuickFilter = React.useCallback(
    (filter: QuickFilter) => {
      const next = quickFilterId === filter.id ? null : filter.id;
      setQuickFilterId(next);
      const statuses = next && !filter.clientOnly ? filter.statuses : [];
      applyFilters({ ...filters, statuses });
    },
    [applyFilters, filters, quickFilterId],
  );

  const activeQuick = QUICK_FILTERS.find((f) => f.id === quickFilterId) ?? null;
  const rawItems = data?.items ?? [];
  // Only the client-only filter is applied after fetching; status filters are
  // sent to the API so pagination stays correct.
  const items = activeQuick?.clientOnly
    ? rawItems.filter(hasCollectorProblems)
    : rawItems;
  /*
   * The control is only meaningful when this page actually holds a foldable
   * run. Live Kubernetes entities often arrive without `cluster_id` or `uid`,
   * and grouping on namespace/name would merge unrelated Incidents — so the
   * control is disabled and says why rather than appearing to do nothing.
   */
  const groupable = React.useMemo(() => hasGroupableRepeats(items), [items]);

  const hasFilters =
    Boolean(activeQuick) ||
    filters.statuses.length > 0 ||
    filters.severities.length > 0 ||
    Boolean(filters.namespace) ||
    Boolean(filters.search);

  return (
    <div className="mx-auto flex w-full max-w-[100rem] flex-col gap-2.5 sm:gap-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-xl font-semibold tracking-tight sm:text-2xl">Incidents</h1>
        </div>
        <RefreshControls
          polling={polling}
          onPollingChange={setPolling}
          intervalMs={intervalMs}
          onIntervalChange={setIntervalMs}
          onRefresh={refresh}
          isFetching={isFetching}
        />
      </div>

      {adapter.mode === "fixture" && <DemoDataNotice />}
      {error && !isStale && <DisconnectedNotice error={error} />}
      {isStale && error && <StaleDataNotice error={error} lastUpdatedAt={lastUpdatedAt} />}

      <SummaryCards
        items={items}
        activeStatuses={filters.statuses}
        onSelectStatuses={applyStatuses}
      />

      <Card className="flex flex-col gap-2 p-2 sm:p-3">
        <div className="flex flex-wrap items-center justify-between gap-2 lg:items-end">
          <div id="list-filters" className={showFilters ? "order-last w-full lg:order-first lg:w-auto" : "hidden lg:order-first lg:block"}>
            <IncidentFilters
              value={filters}
              onChange={(next) => {
                setQuickFilterId(null);
                applyFilters(next);
              }}
            />
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Button
              type="button"
              variant={hasFilters ? "secondary" : "outline"}
              size="sm"
              className="lg:hidden"
              aria-expanded={showFilters}
              aria-controls="list-filters list-quick-filters"
              onClick={() => setShowFilters((current) => !current)}
            >
              <SlidersHorizontal className="size-3.5" aria-hidden="true" />
              {hasFilters ? "Filters applied" : "Filters"}
            </Button>
            <label className="flex items-center gap-1.5 text-xs font-medium">
              Sort
              <select
                className="h-8 rounded-md border border-input bg-card px-2 text-xs"
                value={order}
                onChange={(event) => setOrder(event.target.value === "severity" ? "severity" : "recent")}
              >
                <option value="recent">Recently updated</option>
                <option value="severity">Severity (this page)</option>
              </select>
            </label>
            <Button
              type="button"
              variant={collapseRepeats && groupable ? "secondary" : "outline"}
              size="sm"
              disabled={!groupable}
              aria-pressed={groupable && collapseRepeats}
              className="aria-pressed:border-ring aria-pressed:text-primary"
              aria-describedby={groupable || items.length === 0 ? undefined : "collapse-repeats-note"}
              onClick={() => setCollapseRepeats((current) => !current)}
            >
              Collapse repeats
            </Button>
            {!groupable && items.length > 0 && (
              <details className="text-xs text-muted-foreground">
                <summary id="collapse-repeats-note" className="cursor-pointer">Why unavailable?</summary>
                <p className="mt-1 max-w-prose">
                  Collapse repeats is unavailable on this page.{" "}
                  {items.some(hasStableEntityIdentity)
                    ? "There are no consecutive re-fires of the same alert and severity from the same source on a stable entity."
                    : "Grouping needs a graph entity ID or a Kubernetes cluster ID and UID."}
                </p>
              </details>
            )}
          </div>
        </div>
        <div id="list-quick-filters" className={showFilters ? "block" : "hidden lg:block"}>
          <div className="flex flex-wrap items-center gap-1.5">
            {QUICK_FILTERS.map((filter) => (
              <Button
                key={filter.id}
                type="button"
                variant={quickFilterId === filter.id ? "secondary" : "outline"}
                size="sm"
                aria-pressed={quickFilterId === filter.id}
                className="aria-pressed:border-ring aria-pressed:text-primary"
                title={filter.description}
                onClick={() => toggleQuickFilter(filter)}
              >
                {filter.label}
              </Button>
            ))}
          </div>
        </div>
      </Card>

      <Card>
        {isLoading ? (
          <IncidentTableSkeleton />
        ) : error && !isStale ? null : items.length === 0 ? (
          <div className="p-4">
            {hasFilters ? (
              <EmptyState
                icon={SearchX}
                title="No Incidents match these filters"
                description="Adjust or clear the status, severity, namespace and search filters to widen the query."
              />
            ) : (
              <EmptyState
                icon={Inbox}
                title="No Incidents are stored"
                description="Nothing has been received yet. Incidents appear here once the receiver accepts an alert."
              />
            )}
          </div>
        ) : (
          <IncidentTable
            order={order}
            items={items}
            selectedId={selectedId}
            onSelect={setSelectedId}
            collapseRepeats={collapseRepeats && groupable}
          />
        )}
        {!isLoading && data && (
          <CursorPagination
            page={cursorStack.length}
            loadedCount={items.length}
            hasPrevious={cursorStack.length > 1}
            hasNext={Boolean(data?.next_cursor)}
            disabled={isFetching}
            onPrevious={() => setCursorStack((stack) => stack.slice(0, -1))}
            onNext={() =>
              setCursorStack((stack) =>
                data?.next_cursor ? [...stack, data.next_cursor] : stack,
              )
            }
          />
        )}
      </Card>
    </div>
  );
}
