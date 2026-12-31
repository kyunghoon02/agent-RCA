"""Estimated information gain for ordering read-only investigation probes."""

from fractions import Fraction
from math import fsum, isfinite, log2

from .hypothesis_gate import _DIRECT_CONTENTION, _RULES


def _entropy(probabilities):
    return -fsum(p * log2(p) for p in probabilities if p > 0)


_DIRECTIONS = ("stable", "rise", "fall")


def _cost(value, name, *, allow_zero=False):
    if type(value) not in (float, int):
        raise ValueError(f"{name} must be a finite number")
    try:
        valid = isfinite(value) and (value >= 0 if allow_zero else value > 0)
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"{name} must be finite and {'nonnegative' if allow_zero else 'positive'}")
    return Fraction(str(value))


class ProbePriority:
    """Rank by expected bits per estimated cost, with a historical key bonus.

    Each catalog subject and applicable registered family is a candidate, along
    with a null candidate. Candidates start equally likely. Assume independent
    binary outcomes conditional on the candidate: P(change) is 0.8 for related
    keys and 0.2 otherwise. Rise and fall count as change, stable as no change.
    Missing, failed, and mixed-direction reads supply no likelihood update.
    Admitted open proposals model stable, rise, and fall separately. Support
    checks favor the expected direction and refutation checks disfavor it.
    These probabilities are assumptions for scheduling, not assessment inputs.
    Ranking deprioritizes probes whose registered groups all have a rising
    alternative. A key can still cover a new group in another family.
    """

    def __init__(self, keys, prior_keys, config, learned=None):
        self.default_cost = _cost(config.get("default_cost", 1), "default_cost")
        costs = config.get("costs", {})
        if not isinstance(costs, dict):
            raise ValueError("costs must be a mapping of probe keys to estimates")
        self.costs = {key: _cost(value, "probe cost") for key, value in costs.items()}
        limit = config.get("max_total_cost")
        self.limit = _cost(limit, "max_total_cost", allow_zero=True) if limit is not None else None
        self.exploration_left = config.get("max_exploration_probes", 1)
        if type(self.exploration_left) is not int or self.exploration_left < 0:
            raise ValueError("max_exploration_probes must be a nonnegative integer")
        self.spent = Fraction(0)
        self.historical = set(prior_keys)
        self.learned = learned
        self.candidates = [{}]
        self.candidate_families = [None]
        self.open_keys = set()
        self.modeled_keys = set()
        self.signal_groups = {}
        keys_by_subject = {}
        for key in keys:
            subject, _, signal = key.partition(":")
            keys_by_subject.setdefault(subject, {})[signal] = key
        for subject_keys in keys_by_subject.values():
            for family, groups in _RULES.items():
                if family == "contention" and "lock_conflict" in subject_keys:
                    groups = _DIRECT_CONTENTION
                related = frozenset(
                    subject_keys[signal] for group in groups for signal in group
                    if signal in subject_keys
                )
                if related:
                    self.candidates.append(dict.fromkeys(related, None))
                    self.candidate_families.append(family)
                    self.modeled_keys.update(related)
                    for group in groups:
                        alternatives = frozenset(subject_keys[signal] for signal in group
                                                 if signal in subject_keys)
                        for key in alternatives:
                            self.signal_groups.setdefault(key, []).append(alternatives)

    def admit_open(self, proposal):
        checks = {check["key"]: (check["expect"], check["role"]) for check in proposal["checks"]}
        self.candidates.append(checks)
        self.candidate_families.append(None)
        self.open_keys.update(checks)
        self.modeled_keys.update(checks)

    def exploration_key(self, eligible):
        if self.exploration_left and any(key in self.modeled_keys for key in eligible):
            return next((key for key in eligible if key not in self.modeled_keys), None)
        return None

    def _outcomes(self, candidate, key):
        if key not in self.open_keys:
            change = 0.8 if key in candidate else 0.2
            return (1 - change, change)
        check = candidate.get(key)
        if check is None:
            return (0.2, 0.4, 0.4) if key in candidate else (1 / 3,) * 3
        expected, role = check
        match = 0.8 if role == "support" else 0.1
        return tuple(match if direction == expected else (1 - match) / 2
                     for direction in _DIRECTIONS)

    def cost(self, key):
        return self.costs.get(key, self.default_cost)

    def affordable(self, keys):
        return self.limit is None or self.spent + sum(self.cost(key) for key in keys) <= self.limit

    def _learned_weight(self, key, probabilities):
        if self.learned is None:
            return 1
        family_delta = fsum(
            probability * (self.learned.family_weights.get(family, {}).get(key, 1) - 1)
            for candidate, family, probability in
            zip(self.candidates, self.candidate_families, probabilities)
            if family is not None and key in candidate
        )
        reliability = self.learned.signal_reliability.get(key.partition(":")[2], 1)
        return Fraction(self.learned.weights.get(key, 1) * (1 + family_delta) * reliability)

    def rank(self, keys, directions, *, memory_order=None):
        weights = [1 / len(self.candidates)] * len(self.candidates)
        rising = {key for key, direction in directions.items() if direction == "rise"}
        for key, direction in directions.items():
            if key not in self.modeled_keys or direction not in _DIRECTIONS:
                continue
            index = _DIRECTIONS.index(direction) if key in self.open_keys else int(direction != "stable")
            updated = [weight * self._outcomes(candidate, key)[index]
                       for weight, candidate in zip(weights, self.candidates)]
            total = fsum(updated)
            weights = [weight / total for weight in updated]

        scores = {}
        details = {}
        for key in keys:
            gain = 0.0
            if key in self.modeled_keys:
                outcomes = [self._outcomes(candidate, key) for candidate in self.candidates]
                marginal = [fsum(weight * p for weight, p in zip(weights, probabilities))
                            for probabilities in zip(*outcomes)]
                conditional = fsum(weight * _entropy(probs) for weight, probs in zip(weights, outcomes))
                gain = max(0.0, _entropy(marginal) - conditional)
            history_weight = 1.25 if memory_order is None and key in self.historical else 1.0
            learned_weight = self._learned_weight(key, weights) if memory_order is None else 1
            groups = self.signal_groups.get(key, ())
            redundant = (
                bool(groups) and key not in self.open_keys
                and all((group - {key}) & rising for group in groups)
            )
            ranked_gain = 0.0 if redundant else gain
            scores[key] = (Fraction(ranked_gain * history_weight) * learned_weight / self.cost(key),
                           Fraction(history_weight) * learned_weight / self.cost(key))
            if memory_order is not None:
                scores[key] += (-memory_order.get(key, len(memory_order)),)
            details[key] = {
                "expected_information_gain_bits": gain,
                "history_weight": history_weight,
                "estimated_cost": float(self.cost(key)),
                "cost_estimate_source": "configured" if key in self.costs else "default",
            }
        return {key: details[key] for key in sorted(scores, key=scores.get, reverse=True)}
