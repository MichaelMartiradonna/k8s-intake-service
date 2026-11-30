"""Containerized fail-closed intake validation API for Kubernetes self-healing & HPA demo.

Endpoints:
  GET  /healthz   Liveness probe (200 OK with pod hostname).
  GET  /readyz    Readiness probe (200 OK when ready, 503 when draining).
  POST /validate  Fail-closed JSON intake validator returning all rule violations at once.
                  Requires `X-API-Key` header when `REQUIRE_API_KEY=true`.
  GET  /work      Optional bounded CPU work endpoint (only when ENABLE_LOAD_TEST=true)
                  for deterministic HorizontalPodAutoscaler load testing in kind/CI.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import http.server
import json
import os
import re
import secrets
import signal
import socket
import sys
import threading
import urllib.parse

MAX_BODY_BYTES = 65536


ALLOWED_SERVICES = (
    "physical_therapy",
    "chiropractic",
    "personal_training",
    "movement_assessment",
)
ALLOWED_REFERRALS = ("google", "referral", "instagram", "walk_in", "other")
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
PHONE_CHARS_RE = re.compile(r"^\+?[\d\s().-]+$")
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def is_blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


def is_real_date(date_str: str) -> bool:
    match = DATE_RE.match(date_str)
    if not match:
        return False
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    try:
        dt.date(year, month, day)
        return True
    except ValueError:
        return False


def validate_payload(
    payload: object,
    today: dt.date | None = None,
    max_notes_length: int = 500,
) -> tuple[bool, list[dict[str, str]], dict[str, str]]:
    """Evaluate every rule without stopping on the first error or mutating input values."""
    run_date = today or dt.date.today()
    errors: list[dict[str, str]] = []

    if not isinstance(payload, dict):
        errors.append(
            {
                "field": "body",
                "rule": "P001",
                "why": "Request body must be a JSON object.",
            }
        )
        return False, errors, {}

    if is_blank(payload.get("full_name")) or not isinstance(payload.get("full_name"), str):
        errors.append(
            {
                "field": "full_name",
                "rule": "R001",
                "why": "full_name is required and must be a non-empty string.",
            }
        )

    email = payload.get("email")
    if is_blank(email) or not isinstance(email, str):
        errors.append(
            {
                "field": "email",
                "rule": "R001",
                "why": "email is required and must be a non-empty string.",
            }
        )
    elif not EMAIL_RE.match(email.strip()):
        errors.append(
            {
                "field": "email",
                "rule": "F001",
                "why": "email must be a valid email address (example@domain.com).",
            }
        )

    phone = payload.get("phone")
    if is_blank(phone) or not isinstance(phone, str):
        errors.append(
            {
                "field": "phone",
                "rule": "R001",
                "why": "phone is required and must be a non-empty string.",
            }
        )
    else:
        raw_phone = phone.strip()
        digits = re.sub(r"\D", "", raw_phone)
        valid_us = len(digits) == 10 or (len(digits) == 11 and digits.startswith("1"))
        if not PHONE_CHARS_RE.match(raw_phone) or not valid_us:
            errors.append(
                {
                    "field": "phone",
                    "rule": "F002",
                    "why": "phone must be a valid 10-digit US phone number (optional leading +1).",
                }
            )

    service_type = payload.get("service_type")
    if is_blank(service_type) or not isinstance(service_type, str):
        errors.append(
            {
                "field": "service_type",
                "rule": "R001",
                "why": "service_type is required.",
            }
        )
    elif service_type not in ALLOWED_SERVICES:
        errors.append(
            {
                "field": "service_type",
                "rule": "E001",
                "why": f"service_type must be one of: {', '.join(ALLOWED_SERVICES)}.",
            }
        )

    pref_date = payload.get("preferred_date")
    if is_blank(pref_date) or not isinstance(pref_date, str):
        errors.append(
            {
                "field": "preferred_date",
                "rule": "R001",
                "why": "preferred_date is required (YYYY-MM-DD).",
            }
        )
    elif not is_real_date(pref_date):
        errors.append(
            {
                "field": "preferred_date",
                "rule": "D001",
                "why": "preferred_date must be a real calendar date in YYYY-MM-DD format.",
            }
        )
    elif dt.date.fromisoformat(pref_date) < run_date:
        errors.append(
            {
                "field": "preferred_date",
                "rule": "D002",
                "why": f"preferred_date cannot be before today ({run_date.isoformat()}).",
            }
        )

    referral = payload.get("referral_source")
    if not is_blank(referral):
        if not isinstance(referral, str) or referral not in ALLOWED_REFERRALS:
            errors.append(
                {
                    "field": "referral_source",
                    "rule": "E002",
                    "why": f"referral_source must be one of: {', '.join(ALLOWED_REFERRALS)}.",
                }
            )

    notes = payload.get("notes")
    if notes is not None:
        if not isinstance(notes, str):
            errors.append(
                {
                    "field": "notes",
                    "rule": "F003",
                    "why": "notes must be text when provided.",
                }
            )
        elif len(notes) > max_notes_length:
            errors.append(
                {
                    "field": "notes",
                    "rule": "L001",
                    "why": f"notes must be {max_notes_length} characters or fewer.",
                }
            )

    record = {
        field: payload[field] if isinstance(payload.get(field), str) else ""
        for field in (
            "full_name",
            "email",
            "phone",
            "service_type",
            "preferred_date",
            "referral_source",
            "notes",
        )
    }
    return len(errors) == 0, errors, record


def burn_cpu(rounds: int) -> str:
    """Bounded SHA-256 hashing loop for deterministic HPA CPU load testing."""
    bounded = max(1, min(rounds, 200000))
    digest = b"k8s-intake-hpa-load"
    for _ in range(bounded):
        digest = hashlib.sha256(digest).digest()
    return digest.hex()[:16]


class RuntimeConfig:
    def __init__(self) -> None:
        self.app_env = os.environ.get("APP_ENV", "local")
        self.max_notes_length = int(os.environ.get("MAX_NOTES_LENGTH", "500"))
        self.require_api_key = os.environ.get("REQUIRE_API_KEY", "false").lower() == "true"
        self.api_key = os.environ.get("INTAKE_API_KEY", "")
        self.enable_load_test = os.environ.get("ENABLE_LOAD_TEST", "false").lower() == "true"
        self.pod_name = os.environ.get("POD_NAME", socket.gethostname())
        self.ready = True


def make_handler(config: RuntimeConfig):
    class IntakeApiHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            sys.stdout.write(f"[{config.pod_name}] {format % args}\n")
            sys.stdout.flush()

        def _send_json(self, code: int, body: dict) -> None:
            raw = (json.dumps(body) + "\n").encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Pod-Name", config.pod_name)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/healthz":
                self._send_json(200, {"status": "alive", "pod": config.pod_name, "env": config.app_env})
                return

            if parsed.path == "/readyz":
                if not config.ready:
                    self._send_json(503, {"status": "draining", "pod": config.pod_name})
                    return
                self._send_json(
                    200,
                    {
                        "status": "ready",
                        "pod": config.pod_name,
                        "require_api_key": config.require_api_key,
                        "max_notes_length": config.max_notes_length,
                    },
                )
                return

            if parsed.path == "/work":
                if not config.enable_load_test:
                    self._send_json(404, {"error": "Load test endpoint is disabled."})
                    return
                if config.require_api_key:
                    provided = self.headers.get("X-API-Key", "")
                    if not config.api_key or not hmac.compare_digest(provided, config.api_key):
                        self._send_json(
                            401,
                            {"status": "unauthorized", "error": "Missing or invalid X-API-Key header."},
                        )
                        return
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    rounds = int(qs.get("rounds", ["25000"])[0])
                except ValueError:
                    self._send_json(400, {"error": "rounds query parameter must be an integer."})
                    return
                token = burn_cpu(rounds)
                self._send_json(200, {"status": "ok", "pod": config.pod_name, "rounds": rounds, "digest": token})
                return

            self._send_json(404, {"error": f"Route not found: {parsed.path}"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/validate":
                self._send_json(404, {"error": f"Route not found: {parsed.path}"})
                return

            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except ValueError:
                self._send_json(400, {"status": "rejected", "error": "Content-Length must be an integer."})
                return
            if length < 0:
                self._send_json(400, {"status": "rejected", "error": "Content-Length must be non-negative."})
                return
            if length > MAX_BODY_BYTES:
                self._send_json(
                    413,
                    {"status": "rejected", "error": f"Payload exceeds max size of {MAX_BODY_BYTES} bytes."},
                )
                return

            raw = self.rfile.read(length) if length > 0 else b""

            if config.require_api_key:
                provided = self.headers.get("X-API-Key", "")
                if not config.api_key or not hmac.compare_digest(provided, config.api_key):
                    self._send_json(
                        401,
                        {"status": "unauthorized", "error": "Missing or invalid X-API-Key header."},
                    )
                    return

            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(
                    400,
                    {
                        "status": "rejected",
                        "error_count": 1,
                        "errors": [{"field": "body", "rule": "P001", "why": "Body must be valid JSON."}],
                    },
                )
                return

            valid, errors, record = validate_payload(payload, max_notes_length=config.max_notes_length)
            now = dt.datetime.now(dt.timezone.utc)
            submission_id = f"INT-{now.strftime('%Y%m%d')}-{secrets.token_hex(4)}"

            if valid:
                self._send_json(
                    201,
                    {
                        "status": "accepted",
                        "submission_id": submission_id,
                        "received_at": now.isoformat(),
                        "handled_by_pod": config.pod_name,
                        "record": record,
                        "errors": [],
                    },
                )
            else:
                self._send_json(
                    400,
                    {
                        "status": "rejected",
                        "submission_id": submission_id,
                        "received_at": now.isoformat(),
                        "handled_by_pod": config.pod_name,
                        "error_count": len(errors),
                        "errors": errors,
                    },
                )

    return IntakeApiHandler


def request_graceful_shutdown(config: RuntimeConfig, server: http.server.ThreadingHTTPServer) -> threading.Thread:
    """Mark pod not-ready and call server.shutdown() off the serving thread to avoid SIGTERM deadlock."""
    config.ready = False
    stopper = threading.Thread(target=server.shutdown, name="sigterm-shutdown", daemon=True)
    stopper.start()
    return stopper


def main() -> int:
    port = int(os.environ.get("PORT", "8080"))
    config = RuntimeConfig()
    server = http.server.ThreadingHTTPServer(("0.0.0.0", port), make_handler(config))

    def handle_sigterm(_signum, _frame) -> None:
        request_graceful_shutdown(config, server)

    signal.signal(signal.SIGTERM, handle_sigterm)
    print(f"k8s-intake-service listening on 0.0.0.0:{port} (pod={config.pod_name})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
