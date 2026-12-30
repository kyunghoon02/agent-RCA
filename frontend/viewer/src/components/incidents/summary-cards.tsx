"use client";

import { Activity, CircleCheck, CircleX, TriangleAlert } from "lucide-react";
import type { LucideIcon } from "lucide-react";
import type { IncidentStatus, IncidentSummary } from "@/lib/types";
import { cn } from "@/lib/utils";

const IN_FLIGHT: IncidentStatus[] = ["RECEIVED", "COLLECTING", "LOCALIZING", "ANALYZING"];

interface SummaryCard {
  key: string;
  label: string;
  icon: LucideIcon;
  statuses: IncidentStatus[];
  accent: string;
}

const CARDS: SummaryCard[] = [
  {
    key: "active",
    label: "Analysis in progress",
    icon: Activity,
    statuses: IN_FLIGHT,
    accent: "text-status-running",
  },
  {
    key: "partial",
    label: "Incomplete",
    icon: TriangleAlert,
    statuses: ["PARTIAL"],
    accent: "text-status-warning",
  },
  {
    key: "reported",
    label: "Reported",
    icon: CircleCheck,
    statuses: ["REPORTED"],
    accent: "text-status-success",
  },
  {
    key: "failed",
    label: "Failed",
    icon: CircleX,
    statuses: ["FAILED"],
    accent: "text-status-critical",
  },
];

/**
 * Counts are scoped to the Incidents currently loaded, and say so.
 *
 * The list API returns one bounded page and no totals, so a cluster-wide count
 * would have to be invented. Each card instead doubles as a filter shortcut,
 * which asks the server the question properly.
 */
export function SummaryCards({
  items,
  activeStatuses,
  onSelectStatuses,
}: {
  items: IncidentSummary[];
  activeStatuses: IncidentStatus[];
  onSelectStatuses: (statuses: IncidentStatus[]) => void;
}) {
  const sameSelection = (statuses: IncidentStatus[]) =>
    statuses.length === activeStatuses.length &&
    statuses.every((status) => activeStatuses.includes(status));

  return (
    <section aria-label="Analysis counts on this page">
      <p className="mb-1 text-xs font-medium text-muted-foreground">Analysis on this page</p>
      <div className="grid grid-cols-2 gap-px overflow-hidden rounded-md border border-border bg-border sm:grid-cols-4">
        {CARDS.map((card) => {
          const count = items.filter((item) => card.statuses.includes(item.status)).length;
          const isActive = sameSelection(card.statuses);
          const Icon = card.icon;
          return (
            <button
              key={card.key}
              type="button"
              aria-pressed={isActive}
              onClick={() => onSelectStatuses(isActive ? [] : card.statuses)}
              className={cn(
                "flex min-h-9 items-center gap-1.5 bg-card px-2 py-1 text-left hover:bg-accent focus-visible:outline-offset-[-2px] sm:gap-2 sm:px-3",
                isActive && "bg-accent text-primary underline underline-offset-2",
              )}
            >
              <Icon className={cn("size-4 shrink-0", card.accent)} aria-hidden="true" />
              <span className="min-w-0">
                <span className="text-xs font-medium">
                  {card.label}
                </span>
                <span className="tabular ml-1.5 text-sm font-semibold">{count}</span>
                <span className="sr-only">
                  of {items.length} loaded
                </span>
              </span>
            </button>
          );
        })}
      </div>
    </section>
  );
}
