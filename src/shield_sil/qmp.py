"""Minimal QEMU Machine Protocol client."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path


class QMPError(RuntimeError):
    pass


class QMP:
    def __init__(self, path: Path, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            try:
                self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.sock.connect(str(path))
                break
            except (FileNotFoundError, ConnectionRefusedError):
                self.sock.close()
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.1)
        self.sock.settimeout(timeout)
        self._f = self.sock.makefile("rwb")
        self._read()  # greeting
        self.cmd("qmp_capabilities")

    def _read(self) -> dict:
        while True:
            line = self._f.readline()
            if not line:
                raise QMPError("QMP connection closed")
            msg = json.loads(line)
            if "event" in msg:
                continue
            return msg

    def cmd(self, command: str, **args) -> object:
        req = {"execute": command}
        if args:
            req["arguments"] = args
        self._f.write(json.dumps(req).encode() + b"\n")
        self._f.flush()
        resp = self._read()
        if "error" in resp:
            raise QMPError(f"{command}: {resp['error']}")
        return resp.get("return")

    def close(self) -> None:
        try:
            self._f.close()
        except OSError:
            pass  # An abrupt power cut can leave an unflushed command.
        try:
            self.sock.close()
        except OSError:
            pass


class QMPEvents:
    """A second QMP monitor that only listens for events, on its own thread.

    The command monitor (QMP) reads events only while a command is waiting
    and drops them; this one calls ``on_event(name, data)`` as each arrives.
    """

    def __init__(self, path: Path, on_event: Callable[[str, dict], None], timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            try:
                self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.sock.connect(str(path))
                break
            except (FileNotFoundError, ConnectionRefusedError):
                self.sock.close()
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.1)
        self._f = self.sock.makefile("rwb")
        self._on_event = on_event
        self._f.readline()  # greeting
        self._f.write(b'{"execute": "qmp_capabilities"}\n')
        self._f.flush()
        self._thread = threading.Thread(target=self._loop, name="qmp-events", daemon=True)

    def start(self) -> QMPEvents:
        self._thread.start()
        return self

    def _loop(self) -> None:
        try:
            for line in self._f:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if "event" in msg:
                    try:
                        self._on_event(msg["event"], msg.get("data") or {})
                    except Exception:  # noqa: BLE001  a handler bug must not stop the listener
                        pass
        except (OSError, ValueError):
            pass

    def close(self) -> None:
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._thread.join(timeout=2)
        self._f.close()
        try:
            self.sock.close()
        except OSError:
            pass
