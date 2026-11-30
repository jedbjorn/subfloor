#!/usr/bin/env python3
"""pm2 Broker — the host-side authority that observes + manages the host's
pm2-supervised app stack.

A fork's shells run in a sandbox container that has no pm2 binary, no route to
the host's 127.0.0.1-bound ports, and no way to watch a host-run `make deploy`.
This broker runs ON THE HOST, where pm2 and the app live, and exposes narrow
verbs over a unix socket inside the bind-mounted engine dir
(`.super-coder/run/pm2-broker.sock`). The `pm2` skill curls that socket; the
sandbox names verbs and holds nothing. It is the third sibling of the Windows
VM broker (api/vm_broker.py) and the tailnet broker (api/ts_broker.py): one
host process holds the capability so nothing downstream needs it. Spec:
.super-coder/docs/pm2-broker.md.

Routes (all JSON `{ok, ...}`):

    GET  /health               liveness (of the broker, not the app)
    GET  /pm2                  read the operator's pm2 policy
    PUT  /pm2                  refused (403 policy_host_only): host CLI only
    GET  /status                parsed `pm2 jlist`, declared processes only
    GET  /app-health            curl the app's local health_url, host-side
    POST /logs      {proc, lines?}  tail one process's out+err logs
    POST /restart   {proc}      pm2 restart (allowlisted procs)
    POST /stop      {proc}      pm2 stop  (+ allow_lifecycle gate)
    POST /start     {proc}      pm2 start (+ allow_lifecycle gate)
    POST /validate/{check}      one live setup check against the saved policy
                                (a candidate `pm2` block is refused, 403)

Every route acts on the operator's host-private `pm2` policy
(scripts/broker_policy.py, decision #479): nothing a caller sends chooses the
pm2 binary, the health URL or the processes. Every verb is fail-closed on the block's `processes`
allowlist — the sandbox can only see + bounce what the fork declared. The
socket is fs-perm gated (0600) — reachable only by processes sharing the bind
mount; no network surface, no auth token.

Run on the HOST (never in the sandbox):
    ./sc pm2-broker        foreground
    ./sc pm2-broker-up     background (pidfile) ; ./sc pm2-broker-down to stop
"""
from __future__ import annotations

import json
import os
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from broker_socket import UnixHTTPServer, serve  # noqa: E402
import broker_policy  # noqa: E402  (the host-private policy store)
import pm2  # noqa: E402  (config + checks + loop verbs + socket path)

HOST_ONLY = {
    "ok": False, "error": "policy_host_only",
    "message": ("the pm2 broker policy is host-private: only the host operator "
                "changes it, with ./sc broker-policy set pm2 '<json>' in a "
                "host terminal"),
}


__all__ = ["UnixHTTPServer", "Handler", "main"]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # AF_UNIX peers have no address — the default logger would IndexError on it.
    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[pm2-broker] " + (fmt % args) + "\n")

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode() or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    def do_GET(self) -> None:
        try:
            if self.path == "/health":
                return self._send(200, {"ok": True, "service": "pm2-broker"})
            if self.path == "/pm2":
                return self._send(200, {"pm2": pm2.read()})
            if self.path == "/status":
                return self._send(200, pm2.do_status())
            if self.path == "/app-health":
                return self._send(200, pm2.do_health())
        except Exception as e:  # never let one bad call kill a worker thread
            return self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
        return self._send(404, {"ok": False, "error": "no such route"})

    def do_PUT(self) -> None:
        if self.path == "/pm2":
            return self._send(403, HOST_ONLY)
        return self._send(404, {"ok": False, "error": "no such route"})

    def do_POST(self) -> None:
        try:
            if self.path == "/logs":
                b = self._body()
                return self._send(200, pm2.do_logs(b.get("proc", ""),
                                                   int(b.get("lines", 100))))
            if self.path in ("/restart", "/stop", "/start"):
                return self._send(200, pm2.do_lifecycle(self.path.lstrip("/"),
                                                        self._body().get("proc", "")))
            if self.path.startswith("/validate/"):
                body = self._body()
                if not isinstance(body, dict) or "pm2" in body:
                    return self._send(403, HOST_ONLY)
                check = self.path.rsplit("/", 1)[1]
                cfg = pm2.read()
                if not cfg:
                    return self._send(200, {"ok": False, "check": check,
                                            "output": broker_policy.unconfigured("pm2")})
                r = pm2.validate(check, cfg)
                if r is None:
                    return self._send(404, {"ok": False, "error": "no such check"})
                return self._send(200, r)
        except Exception as e:  # never let one bad call kill a worker thread
            return self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
        return self._send(404, {"ok": False, "error": "no such route"})


def main(argv: list[str]) -> int:
    if os.environ.get("SC_SANDBOX"):
        sys.exit("pm2-broker must run on the HOST (pm2 + the app live there), "
                 "not inside the sandbox. Run `./sc pm2-broker` on the host.")
    return serve(pm2.SOCKET, Handler, "pm2-broker")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
