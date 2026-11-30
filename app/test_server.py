"""Unit and live-HTTP tests for k8s-intake-service/app/server.py."""

from __future__ import annotations

import datetime as dt
import http.server
import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import server


class ValidationLogicTests(unittest.TestCase):
    def setUp(self) -> None:
        self.today = dt.date(2026, 11, 30)
        self.future = "2026-12-20"

    def test_valid_payload_passes(self):
        ok, errors, rec = server.validate_payload(
            {
                "full_name": "Jordan Example",
                "email": "jordan.example@example.com",
                "phone": "+1 (312) 555-0142",
                "service_type": "physical_therapy",
                "preferred_date": self.future,
                "referral_source": "google",
                "notes": "Right knee stiffness",
            },
            today=self.today,
        )
        self.assertTrue(ok)
        self.assertEqual(errors, [])
        self.assertEqual(rec["phone"], "+1 (312) 555-0142")

    def test_rejects_multiple_faults_in_one_pass(self):
        ok, errors, _ = server.validate_payload(
            {
                "full_name": "   ",
                "email": "bad-email",
                "phone": "555-12",
                "service_type": "Physical_Therapy",
                "preferred_date": "2026-02-30",
                "referral_source": "tiktok",
            },
            today=self.today,
        )
        self.assertFalse(ok)
        by_field = {e["field"]: e["rule"] for e in errors}
        self.assertEqual(
            by_field,
            {
                "full_name": "R001",
                "email": "F001",
                "phone": "F002",
                "service_type": "E001",
                "preferred_date": "D001",
                "referral_source": "E002",
            },
        )

    def test_rejects_past_date(self):
        ok, errors, _ = server.validate_payload(
            {
                "full_name": "Casey Sample",
                "email": "casey@example.com",
                "phone": "312-555-0199",
                "service_type": "chiropractic",
                "preferred_date": "2020-01-15",
            },
            today=self.today,
        )
        self.assertFalse(ok)
        self.assertEqual(errors[0]["rule"], "D002")


class LiveHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = server.RuntimeConfig()
        self.config.require_api_key = True
        self.config.api_key = "test-secret-key"
        self.config.enable_load_test = True
        self.config.pod_name = "test-pod-01"
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.config))
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def _req(self, method: str, path: str, body: dict | None = None, headers: dict | None = None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            try:
                return err.code, json.loads(err.read().decode("utf-8"))
            finally:
                err.close()

    def test_health_and_readiness_probes(self):
        code, body = self._req("GET", "/healthz")
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "alive")

        code, body = self._req("GET", "/readyz")
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "ready")

        self.config.ready = False
        code, body = self._req("GET", "/readyz")
        self.assertEqual(code, 503)

    def test_api_key_auth_and_validate_endpoint(self):
        future = (dt.date.today() + dt.timedelta(days=30)).isoformat()
        payload = {
            "full_name": "Taylor Fixture",
            "email": "taylor@example.com",
            "phone": "312-555-0188",
            "service_type": "movement_assessment",
            "preferred_date": future,
        }
        code, _ = self._req("POST", "/validate", payload)
        self.assertEqual(code, 401)

        code, body = self._req("POST", "/validate", payload, headers={"X-API-Key": "test-secret-key"})
        self.assertEqual(code, 201)
        self.assertEqual(body["status"], "accepted")
        self.assertEqual(body["handled_by_pod"], "test-pod-01")

    def test_work_endpoint_for_hpa_load_testing(self):
        code, body = self._req("GET", "/work?rounds=100")
        self.assertEqual(code, 200)
        self.assertEqual(body["rounds"], 100)


if __name__ == "__main__":
    unittest.main()
