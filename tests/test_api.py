"""HTTP 接入、补送重算与持久化的接口测试。"""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from bench import listen, observations, read
from ingest import EventStore


class HttpApiTest(unittest.TestCase):
    def setUp(self):
        self.rows = observations()
        self.policy = read("policy.json")
        self.devices = read("devices.json")
        self.server = listen(self.rows, 0, self.policy, self.devices)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def get(self, path):
        with urlopen(self.base + path, timeout=4) as response:
            return response.status, json.load(response)

    def post(self, path, body):
        data = json.dumps(body, ensure_ascii=False).encode()
        request = Request(
            self.base + path, data=data, method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=4) as response:
                return response.status, json.load(response)
        except Exception as exc:
            if hasattr(exc, "code"):
                return exc.code, json.load(exc)
            raise

    def test_report_and_rider_views(self):
        status, report = self.get("/report?bike=F4")
        self.assertEqual(status, 200)
        self.assertEqual(report["bikes"][0]["frame"], "F4")

        status, rider = self.get("/rider?shift=J-1")
        self.assertEqual(status, 200)
        self.assertEqual(rider["mileage"]["verified_m"], {"min": 69, "max": 76})
        self.assertIn("correction", rider)

        status, statement = self.get("/statements?seq=10")
        self.assertEqual(status, 200)
        self.assertTrue(statement["statements"][0]["matches"])

        status, early = self.get("/report?bike=F4&known_by_seq=10")
        self.assertEqual(status, 200)
        cycle = early["bikes"][0]["maintenance_cycles"][0]["threshold_assessment"]
        self.assertEqual(cycle["possible_upper_total_m"], 1018)

    def test_event_backfill_is_idempotent_and_recomputes_report(self):
        event = {
            "id": "backfill-J2-proof",
            "device": "geo",
            "kind": "distance",
            "from": 121,
            "until": 159,
            "frame": "F4",
            "min_m": 31,
            "max_m": 33,
        }
        status, body = self.post("/events", event)
        self.assertEqual(status, 202)
        self.assertTrue(body["results"][0]["created"])

        status, body = self.post("/readings", event)
        self.assertEqual(status, 200)
        self.assertFalse(body["results"][0]["created"])

        _, rider = self.get("/rider?shift=J-2")
        self.assertEqual(rider["mileage"]["status"], "verified")
        self.assertEqual(rider["mileage"]["verified_m"], {"min": 31, "max": 33})

        # J-1 remains a historical correction, but the current cycle is no longer blocked.
        status, release = self.post("/release", {"frame": "F4", "id": "RELEASE-F4-1"})
        self.assertEqual(status, 201)
        self.assertTrue(release["release"]["dispatch_allowed"])
        self.assertEqual(release["release"]["status"], "released_with_historical_correction")

    def test_service_order_endpoint(self):
        status, body = self.post("/service-orders", {
            "id": "WO-TEST", "frame": "F4", "install": "M2",
            "issue": "brake-check", "at": 170,
        })
        self.assertEqual(status, 201)
        _, orders = self.get("/orders?bike=F4")
        self.assertTrue(any(o["id"] == "WO-TEST" for o in orders["orders"]))

    def test_statement_correction_can_be_issued_idempotently(self):
        body = {"shift": "J-1", "id": "CORR-1"}
        status, first = self.post("/corrections", body)
        self.assertEqual(status, 201)
        self.assertEqual(first["correction"]["current_verified_m"], {"min": 69, "max": 76})

        status, second = self.post("/corrections", body)
        self.assertEqual(status, 200)
        self.assertFalse(second["created"])

        _, listed = self.get("/corrections?shift=J-1")
        self.assertTrue(listed["issued_records"])

    def test_release_is_blocked_for_unresolved_fixture_but_allows_new_schedule(self):
        status, body = self.post("/release", {"frame": "F4"})
        self.assertEqual(status, 409)
        self.assertFalse(body["release"]["dispatch_allowed"])

        status, body = self.post("/onboarding", {"fleet": [{
            "frame": "REL1",
            "wheels": [{"install": "REL1-W1", "sensor": "rear", "size": "large_m", "at": 0}],
            "shifts": [{"ref": "REL1-S1", "from": 100, "until": 160, "crew": "乙班"}],
        }]})
        self.assertEqual(status, 202)

        status, body = self.post("/release", {"frame": "REL1", "as_of": 0, "granted_by": "值班员"})
        self.assertEqual(status, 201, body)
        self.assertEqual(body["release"]["status"], "released_pending_shift_reconciliation")

        _, releases = self.get("/releases?bike=REL1")
        self.assertEqual(len(releases["releases"]), 1)


class PersistentStoreTest(unittest.TestCase):
    def test_posted_events_survive_reload_and_duplicate_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "inbox.ndjson"
            store = EventStore([], path)
            row, created = store.add({"id": "E1", "kind": "shift", "frame": "N1",
                                      "ref": "S1", "from": 0, "until": 1})
            self.assertTrue(created)
            self.assertEqual(row["seq"], 1)

            reloaded = EventStore([], path)
            _, created = reloaded.add({"id": "E1", "kind": "shift"})
            self.assertFalse(created)
            self.assertEqual(len(reloaded.all()), 1)


if __name__ == "__main__":
    unittest.main()
