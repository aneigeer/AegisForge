"""Standalone mock OTLP/SIEM collector for local integration testing.

Pure standard library implementation (no third-party dependencies) so it can run
inside a bare ``python:3.14-slim`` container. It accepts OTLP trace payloads and
SIEM webhook deliveries, records each one, and exposes a health probe used by the
compose healthcheck.
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 4318

_received: list[dict[str, Any]] = []
_received_lock = threading.Lock()


def _record(entry: dict[str, Any]) -> None:
    with _received_lock:
        _received.append(entry)


class _MockHandler(BaseHTTPRequestHandler):
    server_version = "AegisForgeMockOtelSiem/1.0"

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length > 0 else b""

    def do_GET(self) -> None:  # noqa: N802 (BaseHTTPRequestHandler API)
        if self.path.split("?", 1)[0] == "/health":
            self._send_json(200, {"status": "ok", "received": len(_received)})
        else:
            self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802 (BaseHTTPRequestHandler API)
        path = self.path.split("?", 1)[0]
        raw = self._read_body()
        if path == "/v1/traces":
            _record({"kind": "traces", "body": raw.decode("utf-8", "replace")})
            self._send_json(200, {"accepted": "traces"})
        elif path == "/webhook":
            _record(
                {
                    "kind": "webhook",
                    "signature": self.headers.get("X-AegisForge-Signature"),
                    "body": raw.decode("utf-8", "replace"),
                }
            )
            self._send_json(200, {"accepted": "webhook"})
        else:
            self._send_json(404, {"error": "not_found"})

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def main(argv: list[str] | None = None) -> int:
    port = DEFAULT_PORT
    if argv:
        for index, arg in enumerate(argv):
            if arg == "--port" and index + 1 < len(argv):
                port = int(argv[index + 1])
    server = ThreadingHTTPServer((DEFAULT_HOST, port), _MockHandler)
    print(f"mock_otel_siem listening on {DEFAULT_HOST}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))