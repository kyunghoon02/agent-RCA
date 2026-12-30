"use client";

import Link from "next/link";
import { ChevronRight, TriangleAlert } from "lucide-react";
import { EntityRefLabel } from "@/components/entity-ref";
import { IncidentStatusBadge, SeverityBadge } from "@/components/status";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Skeleton } from "@/components/ui/skeleton";
import { formatTimestamp } from "@/lib/format";
import {
  groupRepeatedIncidents,
  reportAvailability,
  summariseRepeatGroup,
} from "@/lib/incident-list";
import { Badge } from "@/components/ui/badge";
import * as React from "react";
import { SEVERITIES, type IncidentSummary } from "@/lib/types";
import { cn } from "@/lib/utils";

const COLUMNS = ["Alert / source", "Severity", "Analysis stage", "RCA report", "Updated", "Collector issues"];

export function IncidentTable({
  items,
  selectedId,
  onSelect,
  collapseRepeats = true,
  order = "recent",
}: {
  items: IncidentSummary[];
  selectedId: string | null;
  onSelect: (incidentId: string) => void;
  collapseRepeats?: boolean;
  order?: "recent" | "severity";
}) {
  const rows = React.useMemo(() => {
    const grouped = collapseRepeats
      ? groupRepeatedIncidents(items)
      : items.map((item) => ({ kind: "single" as const, key: item.incident_id, item }));
    if (order === "recent") return grouped;

    // Sort after grouping so distinct runs cannot merge under a different order.
    const severityRank = (row: (typeof grouped)[number]) =>
      SEVERITIES.indexOf((row.kind === "single" ? row.item : row.latest).severity);
    return grouped.sort((left, right) => severityRank(right) - severityRank(left));
  }, [items, collapseRepeats, order]);

  return (
    <Table className="incident-table" role="table">
      <caption className="sr-only">
        {order === "recent"
          ? "Incidents ordered by last update, most recent first."
          : "Incidents on this page ordered by severity, highest first."}
      </caption>
      <TableHeader>
        <TableRow>
          {COLUMNS.map((column) => (
            <TableHead key={column} scope="col">
              {column}
            </TableHead>
          ))}
        </TableRow>
      </TableHeader>
      <TableBody role="rowgroup">
        {rows.map((row) =>
          row.kind === "single" ? (
            <IncidentRow
              key={row.key}
              item={row.item}
              selected={row.item.incident_id === selectedId}
              onSelect={onSelect}
            />
          ) : (
            <RepeatGroup
              key={row.key}
              items={row.items}
              selectedId={selectedId}
              onSelect={onSelect}
            />
          ),
        )}
      </TableBody>
    </Table>
  );
}

/**
 * A run of re-fires of the same alert on the same entity, folded to one row.
 * Expanding reveals every member; nothing is hidden from the operator.
 */
function RepeatGroup({
  items,
  selectedId,
  onSelect,
}: {
  items: IncidentSummary[];
  selectedId: string | null;
  onSelect: (incidentId: string) => void;
}) {
  const [open, setOpen] = React.useState(false);
  const latest = items[0];
  const summary = summariseRepeatGroup(items);

  return (
    <>
      <TableRow role="row" className="bg-surface-sunken/60">
        <TableCell role="cell">
          <button
            type="button"
            aria-expanded={open}
            onClick={() => setOpen((current) => !current)}
            className="flex items-center gap-1.5 text-left font-medium hover:underline"
          >
            <ChevronRight
              aria-hidden="true"
              className={cn("size-3 shrink-0 transition-transform", open && "rotate-90")}
            />
            <span className="min-w-0 break-words">{latest.alert_name}</span>
          </button>
          <span className="text-xs text-muted-foreground">
            {items.length} repeated runs on this entity
          </span>
          <EntityRefLabel entity={latest.source_entity} className="incident-source" />
        </TableCell>
        <TableCell role="cell">
          <SeverityBadge severity={latest.severity} />
        </TableCell>
        <TableCell role="cell">
          {/*
           * A run can span several lifecycle statuses at once, so the newest
           * member's badge would misrepresent the group.
           */}
          {summary.isMixed ? (
            <MixedStatusCell summary={summary} />
          ) : (
            <IncidentStatusBadge status={latest.status} />
          )}
        </TableCell>
        <TableCell role="cell">
          {summary.isMixed ? (
            <span className="tabular text-xs">
              <span
                className={
                  summary.reportAvailableCount > 0
                    ? "font-medium text-status-success"
                    : "text-muted-foreground"
                }
              >
                {summary.reportAvailableCount} report
                {summary.reportAvailableCount === 1 ? "" : "s"}
              </span>
              <span className="text-muted-foreground"> / {summary.total} runs</span>
            </span>
          ) : (
            <ReportCell status={latest.status} />
          )}
        </TableCell>
        <TableCell role="cell" className="tabular text-xs">
          {formatTimestamp(latest.updated_at)}
        </TableCell>
        <TableCell role="cell" className="tabular">
          {/* The total across the run, matching how a single row reads. */}
          <CollectorProblemCell count={summary.collectorProblemTotal} />
        </TableCell>
      </TableRow>
      {open &&
        items.map((item) => (
          <IncidentRow
            key={item.incident_id}
            item={item}
            selected={item.incident_id === selectedId}
            onSelect={onSelect}
            nested
          />
        ))}
    </>
  );
}

/** Compact per-status breakdown for a run that is not homogeneous. */
function MixedStatusCell({
  summary,
}: {
  summary: ReturnType<typeof summariseRepeatGroup>;
}) {
  return (
    <div className="flex flex-col gap-0.5">
      <Badge tone="neutral">Mixed</Badge>
      <span className="tabular text-xs leading-tight text-muted-foreground">
        {summary.statusCounts
          .map((entry) => `${entry.count} ${entry.status}`)
          .join(" · ")}
      </span>
    </div>
  );
}

/** Shared by single rows and repeat groups so both read identically. */
function CollectorProblemCell({ count }: { count: number }) {
  if (count > 0) {
    return (
      <span className="inline-flex items-center gap-1 text-xs font-medium text-status-warning">
        <TriangleAlert className="size-3" aria-hidden="true" />
        {count}
      </span>
    );
  }
  return <span className="text-xs text-muted-foreground">0</span>;
}

function ReportCell({ status }: { status: IncidentSummary["status"] }) {
  const availability = reportAvailability(status);
  if (availability === "AVAILABLE") {
    return <Badge tone="success">Available</Badge>;
  }
  if (availability === "NOT_AVAILABLE") {
    return <Badge tone="outline">None</Badge>;
  }
  return (
    <Badge tone="neutral" title="Pipeline has not reached REPORTED yet">
      Pending
    </Badge>
  );
}

function IncidentRow({
  item,
  selected,
  onSelect,
  nested = false,
}: {
  item: IncidentSummary;
  selected: boolean;
  onSelect: (incidentId: string) => void;
  nested?: boolean;
}) {
  return (
    <TableRow
      role="row"
      data-selected={selected}
      // Selection survives a refresh: rows are keyed by Incident ID, so a poll
      // that inserts new Incidents does not reset the choice.
      onClick={() => onSelect(item.incident_id)}
    >
      <TableCell role="cell" className={cn(nested && "sm:pl-6")}>
        <Link
          href={`/incidents/${item.incident_id}`}
          className="block break-words font-semibold hover:underline"
          onClick={() => onSelect(item.incident_id)}
        >
          {item.alert_name}
        </Link>
        <span className="sr-only">
          {item.incident_id}
        </span>
        <EntityRefLabel entity={item.source_entity} className="incident-source" />
      </TableCell>
      <TableCell role="cell">
        <SeverityBadge severity={item.severity} />
      </TableCell>
      <TableCell role="cell">
        <IncidentStatusBadge status={item.status} />
      </TableCell>
      <TableCell role="cell">
        <ReportCell status={item.status} />
      </TableCell>
      <TableCell role="cell" className="tabular text-xs">{formatTimestamp(item.updated_at)}</TableCell>
      <TableCell role="cell" className="tabular">
        <CollectorProblemCell count={item.collector_problem_count} />
      </TableCell>
    </TableRow>
  );
}

export function IncidentTableSkeleton({ rows = 8 }: { rows?: number }) {
  return (
    <Table className="incident-table" aria-label="Loading incidents" aria-busy="true">
      <TableHeader>
        <TableRow>
          {COLUMNS.map((column) => (
            <TableHead key={column} scope="col">
              {column}
            </TableHead>
          ))}
        </TableRow>
      </TableHeader>
      <TableBody role="rowgroup">
        {Array.from({ length: rows }, (_, index) => (
          <TableRow key={index} className="incident-skeleton-row">
            {COLUMNS.map((column) => (
              <TableCell role="cell" key={column}>
                <Skeleton className="h-4 w-full" />
              </TableCell>
            ))}
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}
