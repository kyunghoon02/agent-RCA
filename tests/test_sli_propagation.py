from datetime import datetime, timedelta, timezone
import unittest

from incident_platform.krca import APIRef
from incident_platform.propagation import analyze_propagation


ENTRY = APIRef("entry", "/")
ORDERS = APIRef("orders", "/orders")
PAYMENTS = APIRef("payments", "/charges")
STOCK = APIRef("stock", "/reserve")
BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def ref(api):
    return {"service": api.service, "operation": api.operation}


def signal(seconds, kind="failure_rate"):
    return {
        "kind": kind,
        "onset_at": None if seconds is None else (BASE + timedelta(seconds=seconds)).isoformat(),
    }


def hop(api, seconds, path, *, kind="failure_rate"):
    return {
        **ref(api),
        "status": "ASSOCIATED" if path else "NOT_ASSOCIATED",
        "signal": signal(seconds, kind),
        "path": [ref(node) for node in path],
        "reason_codes": [] if path else ["CALL_PATH_NOT_CONTIGUOUS"],
    }


class SLIPropagationTests(unittest.TestCase):
    def analyze(self, hops, edges, conflicts=()):
        return analyze_propagation(ENTRY, signal(180), hops, edges, 30, set(conflicts))

    def test_chain_orders_symptoms_against_call_direction(self):
        result = self.analyze(
            [hop(PAYMENTS, 30, [ENTRY, ORDERS, PAYMENTS]), hop(ORDERS, 120, [ENTRY, ORDERS])],
            [(ORDERS, PAYMENTS), (ENTRY, ORDERS), (ORDERS, PAYMENTS)],
        )
        self.assertEqual(
            [(link["relation"], link["caller_minus_callee_seconds"]) for link in result["links"]],
            [("CALLEE_BEFORE_CALLER", 60), ("CALLEE_BEFORE_CALLER", 90)],
        )
        self.assertEqual(
            [(item["service"], item["role"]) for item in result["services"]],
            [("orders", "POSSIBLE_RELAY"), ("payments", "POSSIBLE_ORIGIN")],
        )
        self.assertEqual(result["independent_origin_candidates"], [])
        self.assertFalse(result["causality_verified"])

    def test_distinct_branches_support_only_conditional_independent_origins(self):
        for seconds, edges, expected in (
            (60, [], ["orders", "payments"]),
            (120, [], []),
            (60, [(ORDERS, STOCK), (PAYMENTS, STOCK)], []),
            (60, [(ORDERS, PAYMENTS)], []),
        ):
            with self.subTest(seconds=seconds, edges=edges):
                result = self.analyze(
                    [hop(ORDERS, 120, [ENTRY, ORDERS]), hop(PAYMENTS, seconds, [ENTRY, PAYMENTS])],
                    [(ENTRY, ORDERS), (ENTRY, PAYMENTS), *edges],
                )
                self.assertEqual(result["independent_origin_candidates"], expected)

    def test_ambiguous_onsets_and_direction_leave_services_unresolved(self):
        for seconds, kind, conflicts, extra, reason in (
            (180, "failure_rate", (), [], "WITHIN_ONSET_TOLERANCE"),
            (150, "failure_rate", (), [], "WITHIN_ONSET_TOLERANCE"),
            (240, "failure_rate", (), [], "CALLER_BEFORE_CALLEE"),
            (None, "failure_rate", (), [], "MISSING_ONSET"),
            (100, "latency", (), [], "DIFFERENT_SLI_KINDS"),
            (100, "failure_rate", (ORDERS,), [], "CONFLICTING_ONSETS"),
            (100, "failure_rate", (), [(ORDERS, STOCK), (STOCK, ENTRY)], "CYCLIC_OR_SAME_SERVICE"),
        ):
            with self.subTest(reason=reason, seconds=seconds):
                result = self.analyze(
                    [hop(ORDERS, seconds, [ENTRY, ORDERS], kind=kind)],
                    [(ENTRY, ORDERS), *extra],
                    conflicts,
                )
                service = result["services"][0]
                self.assertEqual(service["role"], "UNRESOLVED")
                self.assertEqual(service["reason_codes"], [reason])
                self.assertEqual(result["independent_origin_candidates"], [])

    def test_disconnected_path_and_duplicate_service_symptoms(self):
        second_api = APIRef("orders", "/retry")
        result = self.analyze(
            [hop(ORDERS, 60, [ENTRY, ORDERS]), hop(second_api, 75, [ENTRY, second_api]),
             hop(PAYMENTS, 30, [])],
            [(ENTRY, ORDERS), (ENTRY, second_api), (STOCK, PAYMENTS)],
        )
        orders, payments = result["services"]
        self.assertEqual(orders["operations"], ["/orders", "/retry"])
        self.assertEqual(orders["reason_codes"], ["MULTIPLE_OPERATIONS_SAME_SERVICE"])
        self.assertEqual(payments["reason_codes"], ["ASSOCIATED_CALL_PATH_MISSING"])
        self.assertEqual(result["independent_origin_candidates"], [])
        self.assertIsNone(self.analyze([], []))

    def test_reverse_order_at_deeper_hop_does_not_make_caller_a_relay(self):
        result = self.analyze(
            [hop(ORDERS, 60, [ENTRY, ORDERS]), hop(PAYMENTS, 120, [ENTRY, ORDERS, PAYMENTS])],
            [(ENTRY, ORDERS), (ORDERS, PAYMENTS)],
        )
        self.assertEqual(
            [service["reason_codes"] for service in result["services"]],
            [["DOWNSTREAM_ONSET_ORDER_UNRESOLVED"], ["CALLER_BEFORE_CALLEE"]],
        )
