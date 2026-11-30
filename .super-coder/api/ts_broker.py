#!/usr/bin/env python3
"""Tailnet Broker — the host-side authority that drives the tailnet.

A fork's shells run in a sandbox container that cannot join the tailnet (no
route, no TUN, no NET_ADMIN) and must not hold a tailnet credential. This broker
runs ON THE HOST, where the node is already `tailscale up`, and exposes the loop
verbs over a unix socket inside the bind-mounted engine dir
(`.super-coder/run/ts-broker.sock`). The `tailscale` skill curls that socket; the
tailnet identity never enters the fork. It is the sibling of the Windows VM
broker (api/vm_broker.py): one host process holds the credential so nothing
downstream needs it. Spec: .super-coder/docs/tailscale-broker.md.

Routes (all JSON `{ok, ...}`):

    GET  /health               liveness
    GET  /ts                   read the operator's ts policy
    PUT  /ts                   refused (403 policy_host_only): the policy is
                               host-private and set only with the host CLI
    GET  /status               `tailscale status --json` -> self + peers summary
    POST /exec      {host,command,timeout?}  tailscale ssh -> {ok, exit, stdout, stderr}
                    readonly_hosts are limited to ts.READONLY_COMMANDS and
                    refuse unsafe input as {error: readonly_refused, token}
    POST /validate/{check}     one live setup check against the saved policy
                               ({hosts?} narrows peer/ssh; a candidate `ts`
                               block is refused, 403 policy_host_only)

Every route acts on the operator's host-private `ts` policy
(scripts/broker_policy.py, decision #479). Nothing a caller sends chooses the
binary, the hosts or the users. The socket is fs-perm gated
(0600) — reachable only by processes sharing the bind mount; no network surface,
no auth token.

Run on the HOST (never in the sandbox):
    ./sc ts-broker        foreground
    ./sc ts-broker-up     background (pidfile) ; ./sc ts-broker-down to stop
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
import ts  # noqa: E402  (config + checks + loop verbs + socket path)

HOST_ONLY = {
    "ok": False, "error": "policy_host_only",
    "message": ("the tailnet broker policy is host-private: only the host "
                "operator changes it, with ./sc ts init / add-host / "
                "remove-host in a host terminal"),
}


__all__ = ["UnixHTTPServer", "Handler", "main"]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # AF_UNIX peers have no address — the default logger would IndexError on it.
    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[ts-broker] " + (fmt % args) + "\n")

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

    def _guard(self, action) -> None:
        """Every route answers JSON. An exception that escapes a handler
        closes the connection with no reply (`Empty reply from server`), which
        reads as a dead broker instead of the failure it is."""
        try:
            action()
        except Exception as e:  # never let one bad call kill a worker thread
            self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})

    def do_GET(self) -> None:
        self._guard(self._do_get)

    def _do_get(self) -> None:
        if self.path == "/health":
            return self._send(200, {"ok": True, "service": "ts-broker"})
        if self.path == "/ts":
            return self._send(200, {"ts": ts.read()})
        if self.path == "/status":
            return self._send(200, ts.do_status())
        return self._send(404, {"ok": False, "error": "no such route"})

    def do_PUT(self) -> None:
        self._guard(self._do_put)

    def _do_put(self) -> None:
        if self.path == "/ts":
            return self._send(403, HOST_ONLY)
        return self._send(404, {"ok": False, "error": "no such route"})

    def do_POST(self) -> None:
        try:
            if self.path == "/exec":
                b = self._body()
                return self._send(200, ts.do_exec(b.get("host", ""),
                                                  b.get("command", ""),
                                                  int(b.get("timeout", 120))))
            if self.path.startswith("/validate/"):
                body = self._body()
                if not isinstance(body, dict) or "ts" in body:
                    return self._send(403, HOST_ONLY)
                check = self.path.rsplit("/", 1)[1]
                cfg = ts.read()
                if not cfg:
                    return self._send(200, {"ok": False, "check": check,
                                            "output": broker_policy.unconfigured("ts")})
                hosts = body.get("hosts")
                r = ts.validate(check, cfg, hosts if isinstance(hosts, list) else None)
                if r is None:
                    return self._send(404, {"ok": False, "error": "no such check"})
                return self._send(200, r)
        except Exception as e:  # never let one bad call kill a worker thread
            return self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
        return self._send(404, {"ok": False, "error": "no such route"})


def main(argv: list[str]) -> int:
    if os.environ.get("SC_SANDBOX"):
        sys.exit("ts-broker must run on the HOST (the tailnet node + tailscale "
                 "CLI live there), not inside the sandbox. Run `./sc ts-broker` "
                 "on the host.")
    return serve(ts.SOCKET, Handler, "ts-broker")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
