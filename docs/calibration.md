# Compute limits and calibration

## What is fixed

| Resource | Shield | SIL |
| --- | --- | --- |
| CPU | 4x Cortex-A53 @ 1.8 GHz, or 1.6 GHz with `--cpu-mhz 1600` (both seen on units) | `-cpu cortex-a53 -smp 4`; `/proc/cpuinfo` reports CPU part `0xd03` |
| RAM | 4 GB LPDDR4 | `-m 4096M` |
| Storage | 32 GB eMMC | 32 GB eMMC (QEMU `emmc`, 32 GiB user area) on OpenWrt 24.10.3 / 25.12.3 and Ubuntu 26.04; 32 GB virtio disk on 23.05.6 |

`tests/system/test_compute.py` checks all three on every run.

## CPU speed

QEMU runs the real A53 instruction set, but it does not model timing: guest speed
depends on the host. On a fast host one emulated core would outrun a Shield core.
Three mechanisms bound it:

1. **Overall cap.** QEMU runs under a CPU quota of `compute.cpu_cap.host_cores`
   (default 4.0 host cores), set with cgroups, or with a SIGSTOP/SIGCONT duty
   cycle when cgroups are not writable.
2. **Per-core speed limit.** After boot the SIL runs Dhrystone 2.1 in the guest
   (`dhrystone`, built with GCC `-O3` from a pinned public copy of the original
   sources; see `image/openwrt/packages/dhrystone`). If one core scores more than
   `compute.cpu_cap.device_dmips_per_core`, each vCPU thread is put in its own
   cgroup with a quota where supported. If thread quotas are unavailable,
   the emulator shares one reduced quota or pauses all vCPUs together.
   `run.json` records the method, whether a per-vCPU quota was applied and
   whether calibration converged. If the measured score still exceeds the
   target by more than 3% after six adjustments, startup fails. Turn off
   calibration with `compute.cpu_cap.limit_speed = false`.
3. **Check.** `test_sil_is_not_faster_than_device` measures a core again and
   fails if it is more than 5 % over the target.

The SIL only slows a fast host down. A host that is slower than a Shield (QEMU
without KVM on a CI runner, for example: about 1,500 DMIPS per core) stays slower;
nothing can make emulation faster.

### Where the target comes from

| | |
| --- | --- |
| Clock | **1.8 GHz by default, 1.6 GHz as an option** (`compute.cpu_mhz`, `--cpu-mhz 1600`). Shield v1.5 units ship with either, depending on the chip's speed grade (consumer 1.8 GHz, industrial 1.6 GHz). |
| Per-MHz score | Cortex-A53, Dhrystone 2.1, GCC 9.2 `-O3`: 3557 DMIPS at 1.2 GHz, about 2.96 DMIPS/MHz per core (TI, *AM62x Benchmarks*, SPRAD45B, sect. 2.1). Arm publishes no official A53 figure. |
| Target | 3557 / 1200 x 1800 = **5336 DMIPS per core** (1.6 GHz: 4743) |

The clock is measured on a Shield; the per-MHz score is a published A53
measurement, because the unit has no `dhrystone`. Memory, cache and eMMC speed
differences are not included. A second check needs no published figure: a
BusyBox shell loop timed on a unit (12.99 s at 1.8 GHz, 14.45 s at 1.6 GHz, `device_shell_loop_s`), which
`test_shell_loop_not_faster_than_device` runs on the OpenWrt images. To replace
the Dhrystone target with the unit's own number:

```sh
echo 20000000 | dhrystone     # on the Shield, built the same way
```

DMIPS = "Dhrystones per Second" / 1757. Put it in
`device_dmips_per_core` under `[compute.cpu_speeds.<MHz>]` in
`config/shield-v1.5.toml`; the profile copies the entry for `compute.cpu_mhz`
into `compute.cpu_cap` when it loads.
`sudo -E shield-sil calibrate` boots the SIL, applies the limit and prints the
measured score next to the target.

## Known gaps

* The NPU is not emulated.
* Memory bandwidth, cache sizes and eMMC throughput are not modelled.
* Dhrystone runs from the L1 cache: it bounds core speed, not memory-bound
  workloads.
* The quota is applied in 100 ms periods, so a throttled core runs in bursts.
* Only the OpenWrt 24.10.3 and 25.12.3 images ship `dhrystone`; the others are
  not speed-limited yet and their speed test is skipped.
