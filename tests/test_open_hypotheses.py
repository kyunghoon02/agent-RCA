import copy
import unittest
from datetime import datetime, timedelta, timezone

from incident_platform.open_hypotheses import assess_open


class OpenHypothesesTests(unittest.TestCase):
    start = datetime(2026, 12, 31, tzinfo=timezone.utc)
    keys = ("cache:evictions", "api:latency_ms", "cache:hit_rate")
    proposal = {
        "title": "캐시 축출 증가",
        "subject": "cache",
        "checks": [
            {"key": keys[0], "expect": "rise", "role": "support"},
            {"key": keys[1], "expect": "rise", "role": "support"},
            {"key": keys[2], "expect": "stable", "role": "refute"},
        ],
    }

    def row(self, index, value, *, second=None, **overrides):
        subject, signal = self.keys[index].split(":")
        return {
            "evidence_id": f"sample-{index}",
            "subject": subject,
            "signal": signal,
            "service": "api",
            "source": f"source-{index}",
            "baseline": 10,
            "value": value,
            "at": (self.start + timedelta(seconds=index if second is None else second)).isoformat(),
            **overrides,
        }

    def assess(self, rows, proposals=None):
        return assess_open(
            [self.proposal] if proposals is None else proposals, rows, service="api",
            start=self.start, end=self.start + timedelta(seconds=120), allowed_keys=self.keys,
        )

    def test_new_cause_requires_independent_corroboration_and_completed_refutation(self):
        rows = [self.row(0, 20), self.row(1, 20), self.row(2, 5)]
        finding, = self.assess(rows)
        self.assertEqual(finding["level"], "likely")
        self.assertEqual(finding["title"], self.proposal["title"])
        self.assertEqual((finding["family"], finding["role"]), ("open", "upstream"))
        self.assertEqual(finding["support_ids"], ["sample-0", "sample-1"])
        self.assertIn("unconfirmed", finding["explanation"])
        self.assertEqual(self.assess(rows[:2])[0]["missing_signals"], [self.keys[2]])
        self.assertEqual(self.assess(rows[:2])[0]["level"], "suspected")
        rows[2]["source"] = " SOURCE-0 "
        self.assertEqual(self.assess(rows)[0]["level"], "suspected")
        rows[2]["source"] = "source-2"
        rows[1]["source"] = "source-0"
        self.assertEqual(self.assess(rows)[0]["level"], "suspected")

    def test_refutation_and_conflicting_evidence_ids(self):
        rows = [self.row(0, 20), self.row(1, 20), self.row(2, 10)]
        finding = self.assess(rows)[0]
        self.assertEqual((finding["level"], finding["counter_ids"]), ("rejected", ["sample-2"]))
        rows.append(self.row(2, 5, service="different"))
        finding = self.assess(rows)[0]
        self.assertEqual((finding["level"], finding["counter_ids"]), ("suspected", []))
        rows.append(self.row(0, 10, evidence_id="normal"))
        self.assertEqual(self.assess(rows)[0]["counter_ids"], ["normal"])

    def test_rejects_proposals_supported_only_by_stability(self):
        proposal = copy.deepcopy(self.proposal)
        for check in proposal["checks"][:2]:
            check["expect"] = "stable"
        proposal["checks"][2]["expect"] = "rise"
        self.assertEqual(self.assess([self.row(i, 10) for i in range(3)], [proposal]), [])

    def test_stable_primary_cannot_anchor_likely(self):
        proposal = copy.deepcopy(self.proposal)
        proposal["checks"][0]["expect"] = "stable"
        rows = [self.row(0, 10), self.row(1, 20), self.row(2, 5)]
        self.assertEqual(self.assess(rows, [proposal])[0]["level"], "suspected")

    def test_only_changes_on_distinct_keys_and_sources_count(self):
        proposal = copy.deepcopy(self.proposal)
        proposal["checks"][1]["expect"] = "stable"
        rows = [
            self.row(0, 20),
            self.row(0, 20, evidence_id="duplicate-signal", source="another-source"),
            self.row(1, 10),
            self.row(2, 5),
        ]
        finding, = self.assess(rows, [proposal])
        self.assertEqual(finding["level"], "suspected")
        self.assertIn("sample-1", finding["support_ids"])

    def test_refutation_can_precede_primary_observation(self):
        rows = [self.row(0, 20, second=61), self.row(1, 20, second=62)]
        finding, = self.assess([*rows, self.row(2, 10, second=1)])
        self.assertEqual((finding["level"], finding["counter_ids"]), ("rejected", ["sample-2"]))
        finding, = self.assess([*rows, self.row(2, 10, second=0)])
        self.assertEqual((finding["level"], finding["counter_ids"]), ("suspected", []))

    def test_time_order_episode_and_window(self):
        for seconds in (0, 1, 63, 121):
            with self.subTest(seconds=seconds):
                rows = [self.row(0, 20, second=2), self.row(1, 20, second=seconds),
                        self.row(2, 5, second=3)]
                finding = self.assess(rows)[0]
                self.assertEqual(finding["level"], "suspected")
                self.assertIn(self.keys[1], finding["missing_signals"])
        rows[1] = self.row(1, 20, second=62)
        self.assertEqual(self.assess(rows)[0]["level"], "likely")

    def test_noise_invalid_measurements_and_cross_service(self):
        for row in (self.row(0, 11), self.row(0, True), self.row(0, float("inf")),
                    self.row(0, 20, service="other"), self.row(0, 20, second=-1)):
            with self.subTest(row=row):
                self.assertEqual(self.assess([row])[0]["level"], "unknown")

    def test_rejects_invalid_and_duplicate_proposals(self):
        invalid = [
            {"level": "confirmed"}, {"subject": "worker"}, {"title": "Confirmed cache issue"},
            {"title": "https://example.org"}, {"title": "캐시\n축출"},
            {"title": "Cache token"}, {"title": "AKIAIOSFODNN7EXAMPLE"},
            {"checks": [*self.proposal["checks"], {"key": self.keys[0], "expect": "fall", "role": "support"}]},
            {"checks": self.proposal["checks"][:2]},
        ]
        injected = copy.deepcopy(self.proposal)
        injected["checks"][0]["status"] = "likely"
        unknown = copy.deepcopy(self.proposal)
        unknown["checks"][0]["key"] = "cache:uncataloged"
        proposals = [
            *[dict(self.proposal, **overrides) for overrides in invalid],
            injected, unknown, self.proposal, dict(self.proposal, title="Cache eviction increase"),
        ]
        self.assertEqual([item["title"] for item in self.assess([], proposals)], [self.proposal["title"]])
        self.assertEqual(self.assess([{}] * 1025), [])
