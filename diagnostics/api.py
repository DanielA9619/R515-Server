#!/usr/bin/env python3
"""Unprivileged GET-only HTTP API for R515 diagnostic snapshots."""
from __future__ import annotations

import datetime as dt
import hmac
import json
import os
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

STATE_DIR = Path(os.environ.get("R515_DIAG_STATE", "/var/lib/r515-diagnostics"))
TOKEN = os.environ.get("R515_DIAG_TOKEN", "")
BIND = os.environ.get("R515_DIAG_BIND", "192.168.10.135")
PORT = int(os.environ.get("R515_DIAG_PORT", "8765"))

def read_json(name: str) -> dict:
    path = STATE_DIR / name
    try:
        return json.loads(path.read_text())
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}", "file": name}

def age_seconds(name: str):
    try:
        return round(time.time() - (STATE_DIR / name).stat().st_mtime, 1)
    except OSError:
        return None

def openapi() -> dict:
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "R515 Read-Only Diagnostics API",
            "version": "1.0.0",
            "description": (
                "GET-only API serving pre-generated sanitized diagnostics. "
                "It exposes no shell, Docker socket, file-write, or remediation action."
            ),
        },
        "servers": [{"url": f"http://{BIND}:{PORT}"}],
        "components": {
            "securitySchemes": {
                "BearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "opaque"}
            }
        },
        "security": [{"BearerAuth": []}],
        "paths": {
            "/healthz": {
                "get": {
                    "security": [],
                    "summary": "API liveness and snapshot freshness only",
                    "responses": {"200": {"description": "API process is running"}},
                }
            },
            "/v1/summary": {
                "get": {
                    "summary": "Compact first-pass triage information",
                    "responses": {"200": {"description": "High-signal diagnostic summary"}},
                }
            },
            "/v1/snapshot": {
                "get": {
                    "summary": "Current host, Docker, systemd, network, TLS, Prometheus and selected recent logs",
                    "responses": {"200": {"description": "Sanitized diagnostic snapshot"}},
                }
            },
            "/v1/deep": {
                "get": {
                    "summary": "Deep storage, large-file, backup and Caddy DNS diagnostics",
                    "responses": {"200": {"description": "Sanitized deep diagnostic snapshot"}},
                }
            },
            "/openapi.json": {
                "get": {
                    "summary": "OpenAPI schema for agent integration",
                    "responses": {"200": {"description": "OpenAPI 3.1 document"}},
                }
            },
        },
    }

class Handler(BaseHTTPRequestHandler):
    server_version = "R515Diagnostics/1.0"
    sys_version = ""

    def log_message(self, fmt, *args):
        # Authorization headers are never logged.
        super().log_message("%s %s", self.client_address[0], fmt % args)

    def auth_ok(self) -> bool:
        if not TOKEN:
            return False
        return hmac.compare_digest(self.headers.get("Authorization", ""), f"Bearer {TOKEN}")

    def send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, indent=2, sort_keys=True).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-R515-Mode", "read-only")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def route(self) -> None:
        path = urlparse(self.path).path

        if path == "/healthz":
            self.send_json(HTTPStatus.OK, {
                "ok": True,
                "mode": "read-only",
                "time": dt.datetime.now(dt.timezone.utc).isoformat(),
                "snapshot_age_seconds": age_seconds("snapshot.json"),
                "deep_age_seconds": age_seconds("deep.json"),
            })
            return

        if not self.auth_ok():
            body = b'{"error":"unauthorized"}'
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("WWW-Authenticate", "Bearer")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return

        if path == "/openapi.json":
            self.send_json(HTTPStatus.OK, openapi())
            return
        if path == "/v1/snapshot":
            self.send_json(HTTPStatus.OK, read_json("snapshot.json"))
            return
        if path == "/v1/deep":
            self.send_json(HTTPStatus.OK, read_json("deep.json"))
            return
        if path == "/v1/summary":
            snap = read_json("snapshot.json")
            deep = read_json("deep.json")
            containers = snap.get("docker", {}).get("inventory", {}).get("containers", [])
            unhealthy = [
                item for item in containers
                if item.get("status") != "running"
                or item.get("health") in {"unhealthy", "starting"}
            ]
            self.send_json(HTTPStatus.OK, {
                "schema_version": 1,
                "generated_at": snap.get("generated_at"),
                "snapshot_age_seconds": age_seconds("snapshot.json"),
                "deep_age_seconds": age_seconds("deep.json"),
                "host": snap.get("host"),
                "filesystems": snap.get("filesystems"),
                "failed_systemd_units": snap.get("systemd", {}).get("failed_units_text"),
                "unhealthy_or_stopped_containers": unhealthy,
                "functional_checks": snap.get("checks"),
                "certificate": snap.get("certificate"),
                "active_alerts": snap.get("prometheus", {}).get("alerts"),
                "prometheus_targets": snap.get("prometheus", {}).get("targets"),
                "caddy_dns": deep.get("caddy_dns"),
            })
            return

        self.send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_GET(self):
        self.route()

    def do_HEAD(self):
        self.route()

    def do_OPTIONS(self):
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Allow", "GET, HEAD, OPTIONS")
        self.end_headers()

    def read_only(self):
        body = b'{"error":"read-only API"}'
        self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
        self.send_header("Allow", "GET, HEAD, OPTIONS")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = read_only
    do_PUT = read_only
    do_PATCH = read_only
    do_DELETE = read_only

def main() -> None:
    if not TOKEN:
        raise SystemExit("R515_DIAG_TOKEN is required")
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    server.daemon_threads = True
    print(f"R515 read-only diagnostics API listening on {BIND}:{PORT}", flush=True)
    server.serve_forever()

if __name__ == "__main__":
    main()
