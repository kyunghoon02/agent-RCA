"""Compare candidate rankings using evidence supplied independently of both ranks."""

from collections.abc import Sequence


def _groups(groups):
    normalized = []
    seen = set()
    for group in groups:
        if not isinstance(group, Sequence) or isinstance(group, (str, bytes)) or not group:
            raise ValueError("ranking groups must be nonempty sequences of candidate IDs")
        members = []
        for candidate in group:
            if not isinstance(candidate, str) or not candidate or candidate in seen:
                raise ValueError("ranking candidate IDs must be nonempty and unique")
            seen.add(candidate)
            members.append(candidate)
        normalized.append(members)
    return normalized


def crosscheck_ranking(engine_groups, model_groups, *, supporting_services=(), counter_services=()):
    """Compare best-first tie groups of service IDs.

    Supporting and counter services identify candidates with new, scoped evidence
    for and against them, respectively. Callers must validate provenance before
    passing them. Agreement never increases confidence. An override changes only
    the leader group; the engine determines the order of its remaining candidates.
    """
    engine = _groups(engine_groups)
    model = _groups(model_groups)
    engine_top = set(engine[0]) if engine else set()
    model_top = set(model[0]) if model else set()
    support = set(supporting_services)
    counter = set(counter_services)
    result = {"decision": "keep_engine", "status": "unavailable", "candidate_groups": engine}
    if not model_top:
        return result
    if engine_top == model_top:
        return {**result, "status": "agreement"}

    introduced = model_top - engine_top
    displaced = engine_top - model_top
    model_wins = (
        model_top <= support - counter
        and displaced <= counter - support
    )
    engine_wins = (
        bool(engine_top) and engine_top <= support - counter
        and introduced <= counter - support
    )
    if model_wins and not engine_wins:
        tail = [[item for item in group if item not in model_top] for group in engine]
        return {"decision": "use_model", "status": "resolved",
                "candidate_groups": [model[0], *(group for group in tail if group)]}
    if engine_wins and not model_wins:
        return {**result, "status": "resolved"}
    contenders = list(dict.fromkeys([*(engine[0] if engine else []), *model[0]]))
    return {"decision": "hold", "status": "unresolved", "candidate_groups": [
        contenders,
        *([item for item in group if item not in model_top] for group in engine[1:]
          if any(item not in model_top for item in group)),
    ]}


_LEVEL = {"suspected": 1, "likely": 2, "highly_likely": 3, "confirmed": 4}
_MAX_CHECKS = 4


def _identity(finding):
    return finding.get("subject"), finding.get("family")


def _leaders(findings):
    supported = {
        _identity(row): _LEVEL[row["level"]]
        for row in findings
        if row.get("level") in _LEVEL and row.get("support_ids")
    }
    if not supported:
        return ()
    strongest = max(supported.values())
    return tuple(candidate for candidate, strength in supported.items() if strength == strongest)


class HypothesisCrosscheck:
    """Freeze the first competing leaders and track evidence from follow-up probes."""

    def __init__(self, subject, family):
        self.model = subject, family
        self.engine = ()
        self.checks = {}
        self.disputed = False

    def observe(self, findings):
        if self.disputed:
            return
        self.engine = _leaders(findings)
        self.disputed = bool(self.engine and self.engine != (self.model,))

    def next_probe(self, eligible, findings):
        from .hypothesis_gate import _DIRECT_CONTENTION, _RULES

        if not self.disputed or len(self.checks) >= _MAX_CHECKS:
            return None
        if self.result(findings)["decision"] != "hold":
            return None
        candidates = (*self.engine, self.model)
        assessments = {_identity(row): row for row in findings}
        choices = {}
        for subject, family in dict.fromkeys(candidates):
            rules = _RULES[family]
            if family == "contention":
                rules = (rules[0] + _DIRECT_CONTENTION[0], rules[1] + _DIRECT_CONTENTION[1])
            finding = assessments.get((subject, family), {})
            missing = finding.get("missing_signals", ())
            if finding.get("level") == "rejected" and set(finding.get("counter_ids", ())) & self.fresh_ids:
                continue
            for key in eligible:
                owner, _, signal = key.partition(":")
                if owner != subject:
                    continue
                if signal in rules[0]:
                    choices[key] = min(choices.get(key, 2), 0)
                elif signal in missing and any(signal in group for group in rules[1:]):
                    choices.setdefault(key, 1)
        return min(choices, key=choices.get, default=None)

    def record_check(self, key, evidence_ids):
        self.checks[key] = set(evidence_ids)

    @property
    def fresh_ids(self):
        return set().union(*self.checks.values())

    def result(self, findings, *, incomplete=False):
        candidates = dict.fromkeys((*self.engine, self.model))
        labels = {candidate: str(index) for index, candidate in enumerate(candidates)}
        reverse = {label: dict(zip(("subject", "family"), candidate))
                   for candidate, label in labels.items()}
        fresh = self.fresh_ids
        supporting = {}
        opposing = {}
        for finding in findings:
            candidate = _identity(finding)
            if candidate not in labels:
                continue
            label = labels[candidate]
            level = finding.get("level")
            support_ids = fresh.intersection(finding.get("support_ids", ()))
            if _LEVEL.get(level, 0) >= _LEVEL["likely"] and support_ids:
                supporting[label] = sorted(support_ids)
            counter_ids = fresh.intersection(finding.get("counter_ids", ()))
            if level in {"rejected", "suspected"} and counter_ids:
                opposing[label] = sorted(counter_ids)
        comparison = crosscheck_ranking(
            [[labels[item] for item in self.engine]] if self.engine else [],
            [[labels[self.model]]],
            supporting_services=supporting if not incomplete else (),
            counter_services=opposing if not incomplete else (),
        )
        return {
            **comparison,
            "model_hypothesis": reverse[labels[self.model]],
            "engine_hypotheses": [reverse[labels[item]] for item in self.engine],
            "candidate_groups": [
                [reverse[label] for label in group]
                for group in comparison["candidate_groups"]
            ],
            "checks": list(self.checks),
            "supporting_evidence": [
                {**reverse[label], "evidence_ids": ids} for label, ids in supporting.items()
            ],
            "counter_evidence": [
                {**reverse[label], "evidence_ids": ids} for label, ids in opposing.items()
            ],
        }

    def apply_hold(self, findings, result):
        if result["decision"] != "hold":
            return findings
        contenders = {*self.engine, self.model}
        return [
            {**row, "level": "suspected", "explanation": (
                f"{row['explanation']} Model and engine hypotheses remain unresolved."
            )}
            if _identity(row) in contenders and _LEVEL.get(row.get("level"), 0) > 1
            else row
            for row in findings
        ]
