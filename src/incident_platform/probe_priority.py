"""Estimated information gain for ordering read-only investigation probes."""

from fractions import Fraction
from math import fsum, isfinite, log2

from .hypothesis_gate import _DIRECT_CONTENTION, _RULES


def _binary_entropy(probability):
    return -sum(p * log2(p) for p in (probability, 1 - probability) if p > 0)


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
    These probabilities are assumptions for scheduling, not assessment inputs.
    """

    def __init__(self, keys, prior_keys, config):
        self.default_cost = _cost(config.get("default_cost", 1), "default_cost")
        costs = config.get("costs", {})
        if not isinstance(costs, dict):
            raise ValueError("costs must be a mapping of probe keys to estimates")
        self.costs = {key: _cost(value, "probe cost") for key, value in costs.items()}
        limit = config.get("max_total_cost")
        self.limit = _cost(limit, "max_total_cost", allow_zero=True) if limit is not None else None
        self.spent = Fraction(0)
        self.historical = set(prior_keys)
        self.candidates = [frozenset()]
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
                    self.candidates.append(related)

    def cost(self, key):
        return self.costs.get(key, self.default_cost)

    def affordable(self, keys):
        return self.limit is None or self.spent + sum(self.cost(key) for key in keys) <= self.limit

    def rank(self, keys, directions):
        weights = [1 / len(self.candidates)] * len(self.candidates)
        for key, direction in directions.items():
            changed = direction in ("rise", "fall")
            likelihoods = (
                0.8 if (key in related) == changed else 0.2 for related in self.candidates
            )
            updated = [weight * likelihood for weight, likelihood in zip(weights, likelihoods)]
            total = fsum(updated)
            weights = [weight / total for weight in updated]

        scores = {}
        details = {}
        for key in keys:
            related_mass = fsum(
                weight for weight, related in zip(weights, self.candidates) if key in related
            )
            # I(hypothesis; outcome) = H(outcome) - H(outcome | hypothesis).
            change_probability = 0.2 + 0.6 * related_mass
            gain = max(0.0, _binary_entropy(change_probability) - _binary_entropy(0.2))
            history_weight = 1.25 if key in self.historical else 1.0
            scores[key] = Fraction(gain * history_weight) / self.cost(key)
            details[key] = {
                "expected_information_gain_bits": gain,
                "history_weight": history_weight,
                "estimated_cost": float(self.cost(key)),
                "cost_estimate_source": "configured" if key in self.costs else "default",
            }
        return {key: details[key] for key in sorted(scores, key=scores.get, reverse=True)}
