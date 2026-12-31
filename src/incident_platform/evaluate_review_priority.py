"""Compare initial probe rankings using a frozen temporal holdout, offline."""

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path
from statistics import mean

from .errors import ContractViolation
from .evidence import parse_time
from .investigation_calibration import ReviewedInvestigation, _cause_truth, _timestamp
from .learned_priority import _learn, _votes
from .probe_priority import ProbePriority


def _cases(rows, available_at, *, after=None):
    """A row is the effective review revision in its partition's export."""
    if not isinstance(rows, list):
        raise ValueError("training and holdout must be arrays")
    cases = {}
    recoveries = set()
    catalogs = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("result"), dict):
            raise ValueError("each case requires a result object")
        data = dict(row)
        incident = data.get("incident_id")
        if not isinstance(incident, str) or not incident or incident in cases:
            raise ValueError("incident IDs must be non-empty and unique per partition")
        intervention = data.pop("intervention", None)
        catalog = data.pop("catalog", None)
        if data.get("verified_recovery"):
            raise ValueError("use an intervention with a point-in-time available_at")
        if intervention is not None:
            if (not isinstance(intervention, dict) or
                    intervention.get("outcome") not in ("recovered", "unsuccessful")):
                raise ValueError("intervention outcome must be recovered or unsuccessful")
            intervention_at = parse_time(intervention.get("available_at"), "intervention.available_at")
            if intervention_at < available_at:
                if intervention["outcome"] == "recovered":
                    data["verified_recovery"] = True
                else:
                    recoveries.add(incident)
        for key in ("recorded_at", "service_reviewed_at", "cause_reviewed_at"):
            if data.get(key) is not None:
                data[key] = parse_time(data[key], key)
        case = ReviewedInvestigation(**data)
        if case.recorded_at >= available_at:
            raise ValueError("snapshot recording must precede its export cutoff")
        if intervention is not None and intervention_at <= case.recorded_at:
            raise ValueError("intervention must become available after snapshot recording")
        if case.service_reviewed_at is None or case.service_reviewed_at >= available_at:
            case = replace(case, confirmed_service=None)
        if after is not None:
            measurement = case.result.get("measurement")
            began = _timestamp(measurement.get("incident_started_at")) if isinstance(measurement, dict) else None
            if began is None or not after <= began <= case.recorded_at:
                raise ValueError("holdout requires incident_started_at at/after the cutoff and before recording")
            if (not isinstance(catalog, list) or not catalog or
                    any(not isinstance(key, str) or not all(key.partition(":")) for key in catalog)):
                raise ValueError("holdout requires an incident-time catalog of subject:signal keys")
            catalogs[incident] = sorted(set(catalog))
        cases[incident] = case
    return cases, recoveries, catalogs


def evaluate(document, cutoff, as_of):
    """Fit once at cutoff and score against reviewed support visible before as_of."""
    if cutoff >= as_of:
        raise ValueError("as_of must follow cutoff")
    scope = document.get("scope")
    fields = ("environment", "cluster_id", "namespace", "service", "symptom")
    if not isinstance(scope, dict) or set(scope) != set(fields) or any(
        not isinstance(scope[key], str) or not scope[key].strip() for key in fields
    ):
        raise ValueError("scope requires environment, cluster_id, namespace, service and symptom")
    training, unsuccessful, _ = _cases(document.get("training"), cutoff)
    holdout, _, catalogs = _cases(document.get("holdout"), as_of, after=cutoff)
    if training.keys() & holdout.keys():
        raise ValueError("training and holdout incident IDs must be disjoint")
    if any(
        (case.environment, case.cluster, case.namespace, case.service, case.cohort)
        != (scope["environment"], scope["cluster_id"], scope["namespace"], scope["service"], "real")
        for case in (*training.values(), *holdout.values())
    ):
        raise ValueError("all cases must match the declared scope and real cohort")
    history = sorted(training.values(), key=lambda case: (-case.recorded_at.timestamp(), case.incident_id))

    def history_at(window):
        return [case for case in history if window.since <= case.recorded_at < window.until][:window.limit]

    # Keys only restrict which historical observations can vote.
    # Fit each incident-time catalog separately so its
    # support floors and signal reliability match the online scheduler.
    learned_by_catalog = {}
    pairs = []
    for incident, case in holdout.items():
        truth = _cause_truth(case.confirmed_cause) if isinstance(case.confirmed_cause, str) else None
        if (truth is None or not case.cause_reviewed_at
                or not case.recorded_at < case.cause_reviewed_at < as_of
                or case.confirmed_service not in (None, scope["service"])):
            continue
        keys = tuple(catalogs[incident])
        target = {key for key, _ in _votes(case, truth, set(keys), support_only=True)}
        if not target:
            continue
        if keys not in learned_by_catalog:
            learned_by_catalog[keys] = _learn(
                document.get("learning", {}), {**scope, "incident_id": incident}, cutoff, keys,
                history_at, lambda *_: unsuccessful,
            )
        learned = learned_by_catalog[keys]
        priority = document.get("priority", {})
        baseline = ProbePriority(keys, (), priority)
        candidate = ProbePriority(keys, (), priority, learned)
        ranks = []
        for scheduler in (baseline, candidate):
            order = scheduler.rank(keys, {})
            ranks.append(next(index for index, key in enumerate(order, 1) if key in target))
        pairs.append(tuple(ranks))

    def metrics(ranks):
        if not ranks:
            return {"top_1_rate": None, "mean_reciprocal_rank": None}
        return {"top_1_rate": mean(rank == 1 for rank in ranks),
                "mean_reciprocal_rank": mean(1 / rank for rank in ranks)}

    return {
        "cutoff": cutoff.isoformat(), "as_of": as_of.isoformat(), "scope": scope,
        "training_cases_supplied": len(training), "holdout_cases": len(holdout),
        "scored_cases": len(pairs), "unscored_cases": len(holdout) - len(pairs),
        "baseline": metrics([before for before, _ in pairs]),
        "learned": metrics([after for _, after in pairs]),
        "improved": sum(after < before for before, after in pairs),
        "regressed": sum(after > before for before, after in pairs),
        "tied": sum(after == before for before, after in pairs),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "Provide a JSON object with scope, training, and holdout. Scope describes one real "
        "environment/cluster_id/namespace/service/symptom segment for both partitions. "
        "Each array holds ReviewedInvestigation fields as JSON, with ISO timestamps. Use "
        "effective review revisions as of cutoff (training) and as-of (holdout), including "
        "withdrawals. Holdout result.measurement.incident_started_at and the incident-time "
        "catalog array are required. Optional intervention {outcome, available_at} attests "
        "a completed same-scope check. Optional learning and priority objects use runtime settings. "
        "Scores initial ordering against collected reviewed support and omits budget, exploration, "
        "and adaptive probe outcomes."
    ))
    parser.add_argument("input", type=Path)
    parser.add_argument("--cutoff", required=True, help="Exclusive training review timestamp")
    parser.add_argument("--as-of", required=True, help="Exclusive holdout review timestamp")
    args = parser.parse_args(argv)
    try:
        document = json.loads(args.input.read_text(encoding="utf-8"))
        report = evaluate(document, parse_time(args.cutoff, "cutoff"), parse_time(args.as_of, "as_of"))
    except (AttributeError, ContractViolation, OSError, TypeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
