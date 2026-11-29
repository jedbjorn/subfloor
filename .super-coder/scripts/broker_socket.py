"""Bind a broker socket without replacing a live listener on macOS."""
from __future__ import annotations

import errno
import fcntl
import os
import platform
import signal
import socket
import socketserver
import stat
import sys
from pathlib import Path


class UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def server_bind(self) -> None:
        address = Path(self.server_address)
        self._socket_lock = None
        self._socket_identity = None
        if platform.system() == "Darwin":
            self._socket_lock = os.open(
                address.with_suffix(".lock"),
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600,
            )
            fcntl.flock(self._socket_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            remove_stale_socket(address)
        else:
            address.unlink(missing_ok=True)
        super().server_bind()
        if self._socket_lock is not None:
            info = address.lstat()
            self._socket_identity = (info.st_dev, info.st_ino)
        address.chmod(0o600)

    def server_close(self) -> None:
        try:
            super().server_close()
            if getattr(self, "_socket_identity", None) is not None:
                remove_stale_socket(Path(self.server_address), self._socket_identity)
        finally:
            lock = getattr(self, "_socket_lock", None)
            if lock is not None:
                os.close(lock)
                self._socket_lock = None


def remove_stale_socket(address: Path, identity: tuple[int, int] | None = None) -> None:
    try:
        info = address.lstat()
    except FileNotFoundError:
        return
    if identity is not None and identity != (info.st_dev, info.st_ino):
        return
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
        raise OSError(f"refusing to replace an unowned broker socket at {address}")
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(0.5)
        try:
            probe.connect(str(address))
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                return
            if exc.errno != errno.ECONNREFUSED:
                raise
        else:
            raise OSError(f"broker socket is already serving at {address}")
    try:
        current = address.lstat()
    except FileNotFoundError:
        return
    if (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino):
        address.unlink()


def _on_term(_signum, _frame):
    raise KeyboardInterrupt


def serve(address: Path, handler, name: str) -> int:
    address.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        signal.signal(signal.SIGTERM, _on_term)
    server = UnixHTTPServer(str(address), handler)
    sys.stderr.write(f"[{name}] listening on {address}\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if sys.platform != "darwin":
            try:
                address.unlink()
            except OSError:
                pass
    return 0
