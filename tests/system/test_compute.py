"""The emulated Shield must not have more compute than the real board."""

import re

import pytest


def test_cpu_is_four_cortex_a53(shield):
    info = shield.sh("cat /proc/cpuinfo")
    parts = re.findall(r"CPU part\s*:\s*(0x[0-9a-f]+)", info)
    assert parts == ["0xd03"] * shield.profile["compute"]["cpu_cores"]  # 0xd03 = Cortex-A53


def test_ram_does_not_exceed_profile(shield):
    kb = int(re.search(r"MemTotal:\s+(\d+)", shield.sh("cat /proc/meminfo")).group(1))
    ram_mb = shield.profile["compute"]["ram_mb"]
    assert ram_mb * 1024 * 0.9 < kb <= ram_mb * 1024


def test_storage_matches_emmc_size(shield):
    dev = shield.emmc_dev if shield.profile["image"].get("storage") == "emmc" else "vda"
    blocks = int(shield.sh(f"cat /sys/block/{dev}/size"))  # 512-byte sectors (eMMC: user area)
    assert blocks * 512 == shield.profile["compute"]["emmc_gb"] * 1024**3


def test_host_cpu_is_capped(shield):
    assert shield.cpucap is not None and shield.cpucap.method != "none"


def test_sil_is_not_faster_than_device(shield):
    """One emulated core is no faster than one Shield core (Dhrystone, docs/calibration.md)."""
    ref = shield.profile["compute"]["cpu_cap"].get("device_dmips_per_core", 0)
    if not ref:
        pytest.skip("no device_dmips_per_core in the profile (docs/calibration.md)")
    if not shield.has_dhrystone():
        pytest.skip("image has no dhrystone (speed probe)")
    dmips = shield.dmips()
    assert dmips <= ref * 1.05, (
        f"a SIL core runs {dmips:.0f} DMIPS, a Shield core {ref}: speed limit not applied "
        f"({shield.speed})")


def test_shell_loop_not_faster_than_device(shield):
    """A BusyBox ash loop takes no less time than on a Shield.

    A second speed reference next to Dhrystone, measured on a real Shield v1.5 with
    the same OpenWrt release and BusyBox, so it needs no published figure.
    """
    ref = float(shield.profile["compute"]["cpu_cap"].get("device_shell_loop_s", 0) or 0)
    if not ref:
        pytest.skip("no device_shell_loop_s in the profile")
    if shield.guest.kind != "openwrt":
        pytest.skip("reference measured with BusyBox ash on OpenWrt")
    loop = "i=0; while [ $i -lt 1000000 ]; do i=$((i+1)); done"
    out = shield.sh(f"time sh -c '{loop}' 2>&1", timeout=300)
    m = re.search(r"real\s+(\d+)m\s*([\d.]+)s", out)
    assert m, out
    secs = int(m.group(1)) * 60 + float(m.group(2))
    assert secs >= ref * 0.95, (
        f"the loop took {secs:.2f} s in the SIL, {ref} s on a Shield: a SIL core is faster "
        f"({shield.speed})")
