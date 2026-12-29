"""Cap the host CPU the emulator may use, so the SIL never out-computes a Shield.

QEMU reproduces the Cortex-A53 instruction set but not its timing: on a fast
host the guest could run faster than the real board. The cap bounds the
emulator to ``host_cores`` worth of host CPU time. ``calibrate`` (see
docs/calibration.md) checks the result against a measurement from a real unit.
"""

from __future__ import annotations

import os
import signal
import threading
import time
from pathlib import Path

PERIOD_US = 100_000


class CpuCap:
    def __init__(self, pid: int, host_cores: float, method: str = "auto", name: str = "shield-sil") -> None:
        self.pid = pid
        self.host_cores = host_cores
        self.name = f"{name}-{pid}"
        self.method = "none"
        self._cg: Path | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.core_fraction = 1.0
        order = ["cgroup2", "cgroup1", "duty"] if method == "auto" else [method]
        errors = []
        for m in order:
            if m == "none":
                return
            try:
                getattr(self, f"_apply_{m}")()
                self.method = m
                return
            except (OSError, RuntimeError) as e:
                errors.append(f"{m}: {e}")
        raise RuntimeError("could not cap emulator CPU: " + "; ".join(errors))

    # ------------------------------------------------------------------
    def _apply_cgroup2(self) -> None:
        for root in (Path("/sys/fs/cgroup"), Path("/sys/fs/cgroup/unified")):
            if (root / "cgroup.controllers").exists():
                break
        else:
            raise RuntimeError("no cgroup v2 hierarchy")
        if "cpu" not in (root / "cgroup.controllers").read_text().split():
            raise RuntimeError("cgroup v2 cpu controller not available")
        if "cpu" not in (root / "cgroup.subtree_control").read_text().split():
            (root / "cgroup.subtree_control").write_text("+cpu")
        cg = root / self.name
        cg.mkdir()
        try:
            (cg / "cpu.max").write_text(f"{int(self.host_cores * PERIOD_US)} {PERIOD_US}")
            if (cg / "cgroup.type").read_text().strip() == "domain invalid":
                # Docker's populated cgroup can already be a threaded domain.
                (cg / "cgroup.type").write_text("threaded")
                # Move the leader first so it creates new threads inside the cap.
                for _ in range(4):
                    tasks = set(os.listdir(f"/proc/{self.pid}/task"))
                    missing = tasks.difference((cg / "cgroup.threads").read_text().split())
                    if not missing:
                        break
                    for tid in sorted(missing, key=lambda t: t != str(self.pid)):
                        try:
                            (cg / "cgroup.threads").write_text(tid)
                        except ProcessLookupError:
                            continue
                else:
                    raise OSError("QEMU thread membership did not stabilize")
            else:
                # Cross the domain boundary with the entire QEMU process.
                (cg / "cgroup.procs").write_text(str(self.pid))
        except OSError:
            if (cg / "cgroup.type").read_text().strip() == "threaded":
                for tid in (cg / "cgroup.threads").read_text().split():
                    (root / "cgroup.threads").write_text(tid)
            cg.rmdir()
            raise
        self._cg = cg

    def _apply_cgroup1(self) -> None:
        root = Path("/sys/fs/cgroup/cpu")
        if not (root / "cpu.cfs_quota_us").exists():
            raise RuntimeError("no cgroup v1 cpu controller")
        cg = root / self.name
        cg.mkdir(exist_ok=True)
        (cg / "cpu.cfs_period_us").write_text(str(PERIOD_US))
        (cg / "cpu.cfs_quota_us").write_text(str(int(self.host_cores * PERIOD_US)))
        (cg / "cgroup.procs").write_text(str(self.pid))
        self._cg = cg

    def _apply_duty(self) -> None:
        """Fallback: SIGSTOP/SIGCONT so QEMU runs a fraction of each period.

        Coarser than a cgroup quota. ``host_cores`` is converted to a duty
        cycle relative to the cores QEMU can use (one per vCPU).
        """
        os.kill(self.pid, 0)
        self._thread = threading.Thread(target=self._duty_loop, name="cpucap", daemon=True)
        self._thread.start()

    def _duty_loop(self) -> None:
        period = 0.05
        while not self._stop.is_set():
            # QEMU may be started before it creates its named vCPU threads.
            try:
                vcpus = max(len(self.vcpu_threads()), 1)
            except FileNotFoundError:
                return
            duty = min(self.host_cores / vcpus, self.core_fraction)
            if duty >= 1.0:
                time.sleep(period)
                continue
            try:
                time.sleep(period * duty)
                os.kill(self.pid, signal.SIGSTOP)
                time.sleep(period * (1 - duty))
                os.kill(self.pid, signal.SIGCONT)
            except ProcessLookupError:
                return

    # ------------------------------------------------------------------
    # Per-core speed limit
    def vcpu_threads(self) -> list[int]:
        """Thread ids of QEMU's vCPU threads ("CPU n/TCG", "CPU n/KVM")."""
        tids = []
        for tid in os.listdir(f"/proc/{self.pid}/task"):
            try:
                comm = Path(f"/proc/{self.pid}/task/{tid}/comm").read_text().strip()
            except OSError:
                continue
            if comm.startswith("CPU ") and "/" in comm:
                tids.append(int(tid))
        return sorted(tids)

    def set_core_fraction(self, fraction: float) -> str:
        """Limit every emulated core to ``fraction`` of one host core.

        The overall cap (``host_cores``) bounds the whole emulator; this bounds
        each vCPU on its own, so one busy guest core runs at most as fast as one
        Shield core even on a host with fast cores to spare. Each vCPU thread gets
        its own child cgroup (threaded on cgroup v2) with that quota. When
        child groups are unavailable, the shared quota must also constrain a
        single busy core. The duty fallback pauses all vCPUs together.
        """
        fraction = max(min(fraction, 1.0), 0.01)
        tids = self.vcpu_threads()
        if self.method in ("cgroup2", "cgroup1") and self._cg and tids:
            try:
                for i, tid in enumerate(tids):
                    child = self._cg / f"vcpu{i}"
                    child.mkdir(exist_ok=True)
                    if self.method == "cgroup2":
                        if (child / "cgroup.type").read_text().strip() != "threaded":
                            (child / "cgroup.type").write_text("threaded")
                        if i == 0:
                            (self._cg / "cgroup.subtree_control").write_text("+cpu")
                        (child / "cpu.max").write_text(f"{int(fraction * PERIOD_US)} {PERIOD_US}")
                        (child / "cgroup.threads").write_text(str(tid))
                        quota, period = map(int, (child / "cpu.max").read_text().split())
                        if quota != int(fraction * PERIOD_US) or period != PERIOD_US or (
                            str(tid) not in (child / "cgroup.threads").read_text().split()
                        ):
                            raise RuntimeError("vCPU quota readback failed")
                    else:  # v1: child groups take thread ids in 'tasks'
                        (child / "cpu.cfs_period_us").write_text(str(PERIOD_US))
                        (child / "cpu.cfs_quota_us").write_text(str(int(fraction * PERIOD_US)))
                        (child / "tasks").write_text(str(tid))
                        if (int((child / "cpu.cfs_quota_us").read_text()) != int(fraction * PERIOD_US)
                                or int((child / "cpu.cfs_period_us").read_text()) != PERIOD_US
                                or str(tid) not in (child / "tasks").read_text().split()):
                            raise RuntimeError("vCPU quota readback failed")
                self.core_fraction = fraction
                return f"{self.method}-per-vcpu"
            except OSError:
                # Do not mix partially applied per-thread quotas with a total cap.
                tasks = "cgroup.threads" if self.method == "cgroup2" else "tasks"
                for child in self._cg.glob("vcpu*"):
                    for tid in (child / tasks).read_text().split():
                        (self._cg / tasks).write_text(tid)
                    child.rmdir()
        if not tids:
            raise RuntimeError("no vCPU threads found (QEMU needs -name ...,debug-threads=on)")
        total = min(self.host_cores, fraction)
        if self._cg and self.method == "cgroup2":
            (self._cg / "cpu.max").write_text(f"{int(total * PERIOD_US)} {PERIOD_US}")
        elif self._cg and self.method == "cgroup1":
            (self._cg / "cpu.cfs_quota_us").write_text(str(int(total * PERIOD_US)))
        self.core_fraction = fraction
        return f"{self.method}-total"

    # ------------------------------------------------------------------
    def usage_seconds(self) -> float | None:
        """Total host CPU seconds consumed under the cap (cgroup methods only)."""
        if not self._cg:
            return None
        if (self._cg / "cpu.stat").exists() and self.method == "cgroup2":
            for line in (self._cg / "cpu.stat").read_text().splitlines():
                k, v = line.split()
                if k == "usage_usec":
                    return int(v) / 1e6
        acct = Path("/sys/fs/cgroup/cpuacct") / self.name / "cpuacct.usage"
        if acct.exists():
            return int(acct.read_text()) / 1e9
        return None

    def release(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
            try:
                os.kill(self.pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
        if self._cg and self._cg.exists():
            for child in self._cg.glob("vcpu*"):
                try:
                    child.rmdir()
                except OSError:
                    pass
            try:
                self._cg.rmdir()
            except OSError:
                pass  # still has tasks if QEMU is alive; it will be removed with them
