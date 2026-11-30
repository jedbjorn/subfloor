"""Resolve the existing broker client sockets on each runtime."""
import os
from pathlib import Path


DARWIN_ENDPOINTS = Path("/run/subfloor/brokers")
DARWIN_MARKER = "SC_DARWIN_BROKER_ENDPOINTS"


def client_socket(native: Path) -> Path:
    if os.environ.get("SC_SANDBOX") == "1" and os.environ.get(DARWIN_MARKER) == "1":
        return DARWIN_ENDPOINTS / native.name
    return native
