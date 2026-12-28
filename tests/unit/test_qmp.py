"""QMP event listener: events reach the handler as they arrive."""

import json
import socket
import threading

from shield_sil.qmp import QMPEvents


def test_events_reach_the_handler(tmp_path):
    path = tmp_path / "qmp-events.sock"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.listen(1)
    got: list[tuple[str, dict]] = []
    done = threading.Event()

    def qemu():
        conn, _ = srv.accept()
        f = conn.makefile("rwb")
        f.write(b'{"QMP": {"version": {}, "capabilities": []}}\n')
        f.flush()
        assert json.loads(f.readline())["execute"] == "qmp_capabilities"
        f.write(b'{"return": {}}\n')
        f.write(b'{"event": "RESET", "data": {"guest": true, "reason": "guest-reset"}}\n')
        f.write(b'{"event": "NIC_RX_FILTER_CHANGED"}\n')
        f.flush()
        done.wait(5)
        conn.close()

    threading.Thread(target=qemu, daemon=True).start()

    def on_event(name, data):
        got.append((name, data))
        if len(got) == 2:
            done.set()

    ev = QMPEvents(path, on_event).start()
    assert done.wait(5)
    ev.close()
    assert got == [("RESET", {"guest": True, "reason": "guest-reset"}), ("NIC_RX_FILTER_CHANGED", {})]
