"""里程证据、保养阈值、复检范围与重复放行的领域测试。"""

import copy
import unittest

from fleetledger import build_report
from bench import observations, read


class FixtureLedgerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = observations()
        cls.policy = read("policy.json")
        cls.devices = read("devices.json")
        cls.report = build_report(cls.rows, cls.policy, cls.devices)
        cls.f4 = cls.report["bikes"][0]
        cls.segments = {s["seq"]: s for s in cls.f4["pulse_segments"]}
        cls.shifts = {s["ref"]: s for s in cls.f4["shifts"]}

    def test_no_master_data_errors(self):
        self.assertEqual(self.report["errors"], [])
        self.assertEqual(self.report["counts"]["errors"], 0)

    def test_pulse_wrap_and_wheel_specific_distance(self):
        first = self.segments[3]
        self.assertTrue(first["counter"]["wrapped"])
        self.assertEqual(first["pulses"], 34)
        self.assertAlmostEqual(first["wheel_distance_m"], 54.4)

        second_wheel = self.segments[12]
        self.assertEqual(second_wheel["pulses"], 19)
        self.assertEqual(second_wheel["circumference_m"], 2)
        self.assertEqual(second_wheel["wheel_distance_m"], 38)

    def test_raised_stand_pulses_are_proven_zero_not_usage(self):
        idle = self.segments[6]
        self.assertEqual(idle["wheel_distance_m"], 100.8)
        self.assertEqual(idle["status"], "excluded_idle")
        self.assertTrue(idle["stationary_proven"])
        self.assertEqual(idle["effective_m"]["min"], 0)
        self.assertEqual(idle["effective_m"]["max"], 0)
        self.assertEqual(idle["possible_upper_m"], 0)

    def test_conflict_keeps_bounds_and_review_adjudicates(self):
        reviewed = self.segments[7]
        self.assertEqual(reviewed["status"], "reviewed_distance")
        self.assertEqual(reviewed["effective_m"], {"min": 18, "max": 20, "basis": "review:14"})
        self.assertTrue(any(c["code"] == "wheel_review_difference" for c in reviewed["conflicts"]))

        # 只看到 statement 当时及以前的记录时，冲突仍保留 Geo 下界/上界。
        early = build_report(self.rows[:10], self.policy, self.devices)
        seg7 = next(s for s in early["bikes"][0]["pulse_segments"] if s["seq"] == 7)
        self.assertEqual(seg7["status"], "conflicted_range")
        self.assertEqual(seg7["proven_lower_m"], 10)
        self.assertEqual(seg7["possible_upper_m"], 42)
        self.assertIn("matching_review", seg7["missing_evidence"])

    def test_backfilled_pulse_is_attributed_to_original_shift(self):
        late = self.segments[13]
        self.assertEqual(late["frame"], "F4")
        self.assertEqual(late["install"], "M1")
        self.assertEqual(late["boot"], 2)
        self.assertEqual(late["arrived"], 101)
        self.assertEqual(late["shift_refs"], ["J-1"])
        self.assertEqual(late["status"], "movement_unconfirmed")
        self.assertIsNone(late["effective_m"])
        self.assertEqual(late["possible_upper_m"], 4.8)
        self.assertEqual(self.shifts["J-2"]["pulse_seqs"], [17])

    def test_statement_is_independently_verifiable_and_correction_lands_j1(self):
        j1 = self.shifts["J-1"]
        statement = j1["statements"][0]
        self.assertTrue(statement["matches"])
        self.assertEqual(statement["claimed_m"], [61, 98])
        self.assertEqual(statement["recomputed_m"], [61, 98])

        self.assertEqual(j1["verified_m"], {"min": 69, "max": 76})
        self.assertEqual(j1["possible_upper_m"], 80.8)
        correction = j1["correction"]
        self.assertEqual(correction["current_verified_m"], {"min": 69, "max": 76})
        self.assertEqual(correction["pending_segment_seqs"], [13])
        self.assertEqual(
            correction["possible_range_including_pending_m"],
            {"min": 69, "max": 80.8},
        )
        self.assertIsNone(self.shifts["J-2"]["correction"])

    def test_no_evidence_is_not_proven_zero(self):
        j2 = self.shifts["J-2"]
        self.assertEqual(j2["status"], "movement_unconfirmed")
        self.assertFalse(j2["stationary_proven"])
        self.assertIsNone(j2["verified_m"])
        self.assertEqual(j2["possible_upper_m"], 32)

        empty = build_report([
            {"seq": 1, "device": "bike", "kind": "mount", "at": 0, "frame": "X",
             "sensor": "rear", "size": "large_m", "install": "X1"},
            {"seq": 2, "device": "desk", "kind": "shift", "from": 0, "until": 10,
             "frame": "X", "ref": "X-SHIFT"},
        ], self.policy, self.devices)
        shift = empty["bikes"][0]["shifts"][0]
        self.assertEqual(shift["status"], "no_evidence")
        self.assertFalse(shift["stationary_proven"])
        self.assertIsNone(shift["verified_m"])
        self.assertIsNone(shift["possible_upper_m"])

    def test_maintenance_threshold_boundary_and_service_continuation(self):
        early = build_report(self.rows[:10], self.policy, self.devices)
        cycle = early["bikes"][0]["maintenance_cycles"][0]["threshold_assessment"]
        self.assertEqual(cycle["proven_lower_total_m"], 981)
        self.assertEqual(cycle["possible_upper_total_m"], 1018)
        self.assertEqual(cycle["status"], "boundary_uncertain")
        self.assertIn("J-1", str(cycle["pending_segments"]))

        cycles = {c["cycle_id"]: c for c in self.f4["maintenance_cycles"]}
        initial = cycles["policy-previous-F4"]
        self.assertEqual(initial["baseline_verified_m"], 920)
        self.assertEqual(initial["ended_at"], 120)
        self.assertEqual(initial["closed_by_seq"], 15)

        current = self.f4["current_maintenance"]["threshold_assessment"]
        self.assertEqual(current["baseline_m"], 0)
        self.assertEqual(current["possible_upper_total_m"], 32)
        self.assertEqual(current["status"], "within_all_possible_bounds")

    def test_new_device_counter_does_not_overwrite_verified_previous_service(self):
        # M2 starts at raw count zero, but the approved policy baseline remains 920
        # for the pre-service cycle.
        initial = self.f4["maintenance_cycles"][0]
        self.assertEqual(initial["baseline_verified_m"], 920)
        self.assertIn(12, initial["segment_seqs"])
        self.assertEqual(self.segments[12]["install"], "M2")

    def test_slip_order_closed_only_by_matching_scope(self):
        order = self.f4["service_orders"][0]
        self.assertEqual(order["id"], "SLIP-F4-9")
        self.assertEqual(order["status"], "closed_after_recheck")
        self.assertEqual(order["matching_review_seq"], 14)
        self.assertEqual(order["restored_scope"]["frame"], "F4")
        self.assertEqual(order["restored_scope"]["install"], "M1")
        self.assertEqual(order["restored_scope"]["covered"], [50, 68])
        self.assertFalse(order["threshold"]["crossed_by_evidence"])
        self.assertTrue(order["threshold"]["raw_count_crosses"])

    def test_release_is_not_clear_while_shift_evidence_pending(self):
        release = self.f4["release"]
        self.assertFalse(release["dispatch_allowed"])
        self.assertFalse(release["mileage_cleared"])
        codes = {(h["severity"], h.get("shift")) for h in release["holds"]}
        self.assertIn(("evidence", "J-2"), codes)
        self.assertIn(("evidence", "J-1"), codes)


class ReviewScopeTest(unittest.TestCase):
    def _scene(self, review):
        policy = read("policy.json")
        devices = read("devices.json")
        rows = [
            {"seq": 1, "device": "bike", "kind": "mount", "at": 0, "frame": "B",
             "sensor": "front", "size": "small_m", "install": "I1"},
            {"seq": 2, "device": "bike", "kind": "slip", "from": 10, "until": 20,
             "frame": "B", "install": "I1", "support": "inconclusive"},
            {"seq": 3, "device": "front", "kind": "pulse", "from": 10, "until": 20,
             "frame": "B", "install": "I1", "boot": 1, "start": 0, "end": 10},
            review,
        ]
        return build_report(rows, policy, devices)

    def test_wrong_install_or_range_does_not_restore(self):
        wrong_install = {
            "seq": 4, "device": "desk", "kind": "review", "at": 30, "frame": "B",
            "install": "OTHER", "covered": [10, 20],
            "distance": {"min_m": 15, "max_m": 16}, "finding": "controlled-slip",
        }
        report = self._scene(wrong_install)
        order = report["bikes"][0]["service_orders"][0]
        self.assertNotEqual(order["status"], "closed_after_recheck")

        wrong_range = copy.deepcopy(wrong_install)
        wrong_range["install"] = "I1"
        wrong_range["covered"] = [10, 19]
        report = self._scene(wrong_range)
        order = report["bikes"][0]["service_orders"][0]
        self.assertNotEqual(order["status"], "closed_after_recheck")

    def test_matching_scope_restores(self):
        good = {
            "seq": 4, "device": "desk", "kind": "review", "at": 30, "frame": "B",
            "install": "I1", "covered": [10, 20],
            "distance": {"min_m": 15, "max_m": 16}, "finding": "controlled-slip",
        }
        report = self._scene(good)
        order = report["bikes"][0]["service_orders"][0]
        self.assertEqual(order["status"], "closed_after_recheck")
        segment = next(s for s in report["bikes"][0]["pulse_segments"] if s["seq"] == 3)
        self.assertEqual(segment["status"], "reviewed_distance")
        self.assertEqual(segment["effective_m"]["min"], 15)


class RepeatOnboardingTest(unittest.TestCase):
    def test_new_bike_wheel_and_crew_can_be_evaluated_independently(self):
        policy = read("policy.json")
        devices = read("devices.json")
        rows = [
            {"seq": 1, "device": "bike", "kind": "mount", "at": 0, "frame": "N9",
             "sensor": "rear", "size": "large_m", "install": "W9"},
            {"seq": 2, "device": "desk", "kind": "shift", "from": 0, "until": 10,
             "frame": "N9", "ref": "CREW-A", "crew": "甲班"},
            {"seq": 3, "device": "rear", "kind": "pulse", "from": 0, "until": 10,
             "frame": "N9", "install": "W9", "boot": 1, "start": 10, "end": 20},
            {"seq": 4, "device": "geo", "kind": "distance", "from": 0, "until": 10,
             "frame": "N9", "min_m": 19, "max_m": 21},
        ]
        report = build_report(rows, policy, devices)
        bike = report["bikes"][0]
        shift = bike["shifts"][0]
        self.assertEqual(shift["crew"], "甲班")
        self.assertEqual(shift["status"], "verified")
        self.assertEqual(shift["verified_m"], {"min": 19, "max": 21})
        self.assertTrue(shift["evidence_complete"])

    def test_wheel_rediameter_uses_effective_profile_for_old_segment(self):
        policy = read("policy.json")
        devices = read("devices.json")
        rows = [
            {"seq": 1, "device": "bike", "kind": "mount", "at": 0, "frame": "N10",
             "sensor": "rear", "size": "small_m", "install": "W10"},
            {"seq": 2, "device": "bike", "kind": "wheel_profile", "at": 50,
             "frame": "N10", "install": "W10", "size": "large_m"},
            {"seq": 3, "device": "rear", "kind": "pulse", "from": 10, "until": 20,
             "frame": "N10", "install": "W10", "boot": 1, "start": 0, "end": 10},
            {"seq": 4, "device": "rear", "kind": "pulse", "from": 60, "until": 70,
             "frame": "N10", "install": "W10", "boot": 1, "start": 10, "end": 20},
        ]
        bike = build_report(rows, policy, devices)["bikes"][0]
        by_seq = {s["seq"]: s for s in bike["pulse_segments"]}
        self.assertEqual(by_seq[3]["circumference_m"], 1.6)
        self.assertEqual(by_seq[3]["wheel_distance_m"], 16)
        self.assertEqual(by_seq[4]["circumference_m"], 2)
        self.assertEqual(by_seq[4]["wheel_distance_m"], 20)

    def test_geo_only_movement_is_not_lost(self):
        policy = read("policy.json")
        rows = [
            {"seq": 1, "device": "bike", "kind": "mount", "at": 0, "frame": "G1",
             "sensor": "rear", "size": "large_m", "install": "G1"},
            {"seq": 2, "device": "desk", "kind": "shift", "from": 0, "until": 10,
             "frame": "G1", "ref": "G-SHIFT"},
            {"seq": 3, "device": "geo", "kind": "distance", "from": 0, "until": 10,
             "frame": "G1", "min_m": 5, "max_m": 7},
        ]
        bike = build_report(rows, policy, {})["bikes"][0]
        shift = bike["shifts"][0]
        self.assertEqual(shift["status"], "verified")
        self.assertEqual(shift["verified_m"], {"min": 5, "max": 7})
        self.assertTrue(shift["evidence_complete"])

    def test_proven_stationary_is_distinct_from_missing_records(self):
        policy = read("policy.json")
        rows = [
            {"seq": 1, "device": "bike", "kind": "mount", "at": 0, "frame": "S1",
             "sensor": "rear", "size": "large_m", "install": "S1"},
            {"seq": 2, "device": "desk", "kind": "shift", "from": 0, "until": 10,
             "frame": "S1", "ref": "S-SHIFT"},
            {"seq": 3, "device": "stand", "kind": "support", "from": 0, "until": 10,
             "frame": "S1", "raised": True},
            {"seq": 4, "device": "rear", "kind": "pulse", "from": 0, "until": 10,
             "frame": "S1", "install": "S1", "boot": 1, "start": 0, "end": 9},
        ]
        bike = build_report(rows, policy, {"rear": {"modulus": 256}})["bikes"][0]
        shift = bike["shifts"][0]
        self.assertEqual(shift["status"], "proven_stationary")
        self.assertTrue(shift["stationary_proven"])
        self.assertEqual(shift["verified_m"], {"min": 0, "max": 0})
        self.assertTrue(shift["evidence_complete"])

    def test_upcoming_shift_can_be_released_before_evidence_exists(self):
        policy = read("policy.json")
        rows = [
            {"seq": 1, "device": "bike", "kind": "mount", "at": 0, "frame": "NEW",
             "sensor": "rear", "size": "large_m", "install": "NEW1"},
            {"seq": 2, "device": "desk", "kind": "shift", "from": 100, "until": 160,
             "frame": "NEW", "ref": "FUTURE"},
        ]
        report = build_report(rows, policy, {}, as_of=0)
        release = report["bikes"][0]["release"]
        shift = report["bikes"][0]["shifts"][0]
        self.assertEqual(shift["schedule"], "upcoming")
        self.assertIsNone(shift["evidence_complete"])
        self.assertFalse(shift["reconciliation_due"])
        self.assertTrue(release["dispatch_allowed"])
        self.assertEqual(release["status"], "released_pending_shift_reconciliation")


if __name__ == "__main__":
    unittest.main()
