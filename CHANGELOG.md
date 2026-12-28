# Changelog

All notable changes to Shield SIL are listed here. Versions follow
[Semantic Versioning](https://semver.org/).

## v1.1.0 (2026-12-28)

First release compared with real Shield v1.5 units. Highlights: the EM7595
modem now speaks MBIM as the real one does, the CPU clock comes from real units
(1.8 GHz by default, 1.6 GHz as an option), and the modem comes back after a
guest reboot.

### Fixed

- **USB devices come back after a guest reboot.** Over QEMU user-net a
  rebooting guest never resets its USB/IP connections, so the server kept the
  i2c adapters, button and modem imported by the old guest and refused the new
  one's attach; after any reboot the modem never reappeared and cellular stayed
  down. The SIL now listens for QEMU's RESET event on a second QMP socket and
  drops every USB/IP session, as a real host's reboot does.
  `test_usb_devices_attach_again_after_reboot` (eMMC images) checks it.

### Changed

- **CPU clock from real Shields: 1.8 GHz by default, 1.6 GHz as an option.**
  Shield v1.5 units ship with either clock, depending on the i.MX 8M Plus
  speed grade fitted. The profile lists the speed references for each clock in
  `[compute.cpu_speeds]` and `compute.cpu_mhz` picks one: 1800 (default) uses
  5336 DMIPS per core and a 12.99 s shell loop, 1600 uses 4743 and 14.45 s.
  Pick 1.6 GHz with `./sil up --cpu-mhz 1600`, `shield-sil --cpu-mhz 1600`, or
  `SIL_CPU_MHZ=1600` for `./sil test` / `./sil all`.
- **Shell-loop speed check.** `device_shell_loop_s` (measured on units) and
  `test_shell_loop_not_faster_than_device`.
- **Charger registers from a unit.** The BQ25792 model returns the unit's
  VBUS_STAT, open-pin VBAT and VSYS readings with no battery fitted.
- **EM7595 over MBIM, as on Shield v1.5.** The modem now presents the unit's
  MBIM composition (`cdc_mbim` on interfaces 12/13, `GPS` interface 4, the
  unit's functional descriptors) and answers MBIM Basic Connect plus QMI over
  MBIM; data runs in NTB16 blocks. `modem.control = "qmi"` keeps the old QMI
  composition. Guest images add `kmod-usb-net-cdc-mbim` and `mbim-utils`.
  Firmware string is the unit's (`SWIX12C_02.02.03.00`).
- **EM7595 MBIM services from the unit.** The modem now lists the unit's 19
  MBIM services and answers the MBIMEx version exchange as the unit does
  (MBIM 1.00 / MBIMEx 3.00), then uses the v2/v3 layouts ModemManager parses.
  New: MS Basic Connect Extensions (system and device caps, slot mappings and
  slot status, LTE attach configuration and status, PCO, base stations,
  location, modem configuration, provisioned contexts v2, device reset), ATDS
  signal and location, SMS (empty PDU store), UICC low-level access
  (application list, GID1/GID2 reads; `Sim.gid1`/`gid2`), SAR, and Basic
  Connect preferred providers, network idle hint, emergency mode and IP packet
  filters. Uplink rate is the unit's 100 Mb/s.
- **Modem reset soak.** `SIL_MODEM_RESETS=<n> ./sil test <image>
  tests/system/test_modem_resets.py` power-cycles the modem n times and stops at
  the first that cellular does not recover from. `./sil test` now runs only the
  test paths given, when any are. An uplink timeout also saves `mmcli -L`,
  `ifstatus wanb` and the whole guest log to the run directory.

### Known issues

- **Rare cellular stall after a modem reset** (once in four full runs; see
  README "Known limitations").

## v1.0.0 (2026-11-12)

First release. Shield SIL boots a real OpenWrt or Ubuntu image on an emulated
Kform Shield, wires it to a simulated LAN, wired ISP and cellular carrier, and
lets `pytest` tests break the hardware and the network from the outside.

### Highlights

- **One command.** `./sil` runs everything in a Docker container on Linux or
  Windows (WSL2): `./sil up`, `./sil ssh`, `./sil test`, `./sil button`.
- **Selectable images.** `openwrt-24.10.3` (default), `openwrt-25.12.3` and
  `ubuntu-26.04`, built from official upstream sources, plus `openwrt-23.05.6`
  as a baseline. Add your own through the image catalog.
- **Emulated i.MX 8M Plus.** The `-imx8mp` images run TF-A, U-Boot and the
  SoC's own kernel drivers (`i2c-imx`, `gpio-leds`, `gpio-keys`, `imx2-wdt`,
  `sdhci-esdhc-imx`, FEC) on upstream QEMU v10.2.1 with the SIL's patches.
- **Held to Shield's compute.** 4x Cortex-A53, 4 GB RAM, 32 GB eMMC, with a
  per-core speed cap from the A53 datasheet Dhrystone figure.
- **Shield's driver interfaces.** TPS25751 PD controller and BQ25792 charger
  on I2C bus 1, the Sierra EM7595 over USB driven by ModemManager on `wwan0`,
  front-panel LEDs and button, named GPIO lines, a USB-C network gadget on
  `usb0`, and a Wi-Fi AP on a simulated radio.
- **Real boot and update path.** Shield's eMMC layout, upstream U-Boot, A/B
  slots with a manual switch, `sysupgrade` and a hardware watchdog.
- **Network lab.** Wires that can be cut, delayed, dropped or rate-limited,
  cellular signal that shapes the link, and mwan3 failover on OpenWrt.
  `./sil up --internet` gives the emulated Shield your real internet.
- **Light CI.** GitHub CI runs lint, shell syntax, the image catalog, unit
  tests and a collect-only pass over the system tests. Full runs happen on a
  developer machine.

### Validation

Full system suites, every image rebuilt from official sources, no failures:

| Image | Passed | Skipped | Failed |
| --- | :---: | :---: | :---: |
| `openwrt-24.10.3` | 47 | 3 | 0 |
| `openwrt-25.12.3` | 47 | 3 | 0 |
| `ubuntu-26.04` | 34 | 16 | 0 |
| `openwrt-24.10.3-imx8mp` | 47 | 2 | 0 |
| `openwrt-25.12.3-imx8mp` | 47 | 2 | 0 |
| `ubuntu-26.04-imx8mp` | 34 | 16 | 0 |

Per-test results are in [docs/validation-status.md](docs/validation-status.md).

### Known issues

- **Not validated on hardware.** No result has been compared with a real
  Shield. Battery, power, thermal and CPU speed values are placeholders
  ([docs/assumptions.md](docs/assumptions.md)).
- **Rare cellular miss after a reset.** Seen once, on a 4-core cloud VM: the guest's
  first `simple-connect` after a board reset returned
  `MobileEquipment.Unknown`, netifd did not retry, and `wanb` stayed down for
  the rest of the run. Root cause open.
- **Modem re-attach miss.** After a board reset the guest's USB/IP helper
  sometimes misses the modem coming back (about twice per full 25.12.3 run).
  A 10 s re-check recovers it. Root cause open.
- **mwan3 stale hotplug.** mwan3 2.12 can leave `wan` out of the
  `wan_wanb` policy after a quick WAN unplug and replug. The harness detects
  this, restarts mwan3 and records a warning. Not yet reported upstream.
- **Slow full runs.** One image's full suite takes about 1 to 1.5 hours under
  emulation without KVM. Work to shorten it is not finished.
- **`openwrt-23.05.6`** keeps the older plain-disk setup and has not had a
  full run since the eMMC and driver-interface work.
