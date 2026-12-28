# Assumptions and open items

Everything here is a placeholder or a known difference from the real Shield.
Each item names what would close it.

## Software under test

* **Upstream OpenWrt is the target.** Shield runs upstream OpenWrt, so the SIL
  boots upstream OpenWrt 24.10.3 (default), 25.12.3 or 23.05.6, or Ubuntu 26.04
  arm64, built from official sources with Shield's defaults. The default
  images run the generic `armsr` (or Ubuntu arm64) kernel on QEMU `virt`; the
  `-imx8mp` images run the i.MX 8M Plus kernel with the SIL's own device tree
  ([imx8mp.md](imx8mp.md)).
* **Upstream packages only.** The images carry upstream packages (`mwan3`,
  ModemManager and the rest of `image/openwrt/shield-packages.list`). Shield's
  own scripts and packages are not included.
  *Close by:* the package list Shield units ship with.

## Hardware interfaces

* **Driver interfaces on stand-in buses.** The guest sees Shield's interfaces
  (I2C bus 1, LEDs, named GPIOs, the EM7595, `usb0`, `BTN_0`;
  [guest-interfaces.md](guest-interfaces.md)). On QEMU `virt` they are carried
  by USB/IP, `gpio-sim` and `uleds` instead of SoC controllers; the `-imx8mp`
  images use the SoC's own I2C, GPIO and watchdog drivers. The hardware bus in
  [hardware-bus.md](hardware-bus.md) is the SIL's own side channel.
  *Close by:* comparing register and sysfs dumps with a Shield unit.
* **GPIO directions.** Closed: Shield's device tree exports `shield:wifi:wake`
  as an output at 1 and the cell lines as outputs; the SIL follows it. Shield's
  current tree drives the Wi-Fi enable pin with `rfkill-gpio`, while its
  documentation names `shield:wifi:enabled`; the SIL keeps that name.
* **Cellular data path.** The EM7595 carries raw IP on wwan0: the MBIM data
  interface's NTB16 blocks (or, in the QMI composition, interface 8's raw-IP
  bulk endpoints) are joined to a TUN in the cellular ISP's namespace
  (100.64.1.1/24). The bearer is fixed at 100.64.1.50/24, gateway and DNS
  100.64.1.1. Packets flow only with a session connected (MBIM Connect, or WDS
  Start Network in raw-IP mode) and the modem in service. On OpenWrt 24.10.3 and 25.12.3 this is the only cellular
  path: ModemManager connects `wanb` on wwan0 (APN `internet`, IPv4). Delay,
  jitter and loss by signal strength (`sil.cell_link_for`, placeholders) are
  applied to the wwan0 packets. QMAP multiplexing and IPv6 bearers are not
  modelled. Images without Shield's driver interfaces (`network.cellular =
  "nic"`) still use the stand-in NIC `eth2`.
  *Close by:* drive-test link figures from the target carriers.
* **QMI coverage.** Only the requests ModemManager 1.22 sends are answered;
  others get `InvalidQmiCommand`. Service versions reported by CTL are
  chosen, not read from a unit.
  *Close by:* a `qmicli --get-service-version-info` capture from a Shield.
* **MBIM services.** The SIL's EM7595 lists the same 19 services and command
  lists as a Shield v1.5 and answers MBIMEx 1.00/3.00 to the version exchange,
  as the unit does. It answers the commands ModemManager
  1.22 sends; the rest of the listed ones get `NoDeviceSupport`. Not read from
  a unit, so chosen:
  - the tail of the Preferred Data Classes list (mbimcli's line was cut after
    "1xrtt, 1xevdo, 1"; the SIL reports all GSM and CDMA classes);
  - SAR (device mode, back-off off), the SMS store (empty, 255 entries), the
    USIM application id (`A0000000871002`, no PIX tail) and GID1/GID2 (none,
    so `6A82`);
  - cell identities: a synthetic serving cell (cell id `00A1B201`, PCI 1, TAC
    1), not the unit's; the one LTE neighbour has the unit's odd shape (only
    the serving PCI and levels);
  - ATDS RSSI is RSRP + 29 dB, RSRQ -12 dB and RS-SNR 8 dB, from one reading.
    The unit's Basic Connect RSSI (6) does not follow from its ATDS RSSI
    (-77 dBm); the SIL's Basic Connect RSSI still follows the model;
  - NTB parameters (NTB16 only, 16 KiB blocks), PIN1 disabled with 3 attempts,
    IPv4-only PDNs (an IPv4v6 request gets IPv4).
  The unit's SIM sits in modem slot 2 with slot 1 empty; the SIL's default SIM
  is in slot 1 (nano1), so Slot Info Status and slot mappings report slot 0.
  *Close by:* `mbimcli -p --ms-query-sar-config`, `--query-signal-state` next to
  `--atds-query-signal`, and the untruncated `--query-registration-state`, from
  a Shield.
* **eMMC size.** A real Shield's user area is 29.1 GiB (30535680 KiB); the SIL's
  is 32 GiB, because QEMU's `emmc` device needs a power-of-two size.
  *Close by:* a QEMU patch for other sizes.
* **EM7595 timings and AT text.** Boot/re-enumeration takes 20 s and
  registration 8 s (placeholders). `ATI`, `AT!GSTATUS?` and the
  `+CSQ` mapping follow the Sierra AT reference layout, not captures from a
  Shield unit. Whether a `sim-select` GPIO change makes the module re-enumerate
  or only re-register is not documented; the model re-registers.
  *Close by:* a console log of a SIM switch and `AT!GSTATUS?` from a unit.

## Model parameters marked TBD in config/shield-v1.5.toml

| Item | Placeholder | Close by |
| --- | --- | --- |
| CPU speed reference | 5336 DMIPS per core at the default 1.8 GHz, 4743 at 1.6 GHz (published A53 per-MHz figure at a clock read on a unit); shell-loop times measured on units (12.99 s at 1.8 GHz, 14.45 s at 1.6 GHz) | Dhrystone run on a unit (docs/calibration.md) |
| Battery capacity | 3000 mAh | battery part number |
| Thermal constants | 6.5 °C/W, 120 s | thermocouple log of an idle and loaded unit |
| Battery internal resistance | 80 mΩ | pulse-load measurement on a Shield pack |
| Battery open-circuit voltage curve | generic 1S Li-ion (`battery.py`) | full discharge log from a Shield pack |
| Charge voltage | 4.20 V | measured float voltage on a unit |
| Brownout cell voltage | 3.30 V | discharge-to-shutdown log from a unit |
| Idle power, without and with cellular | 3.0 W / 4.0 W | input power log from an idle unit |
| Regulator efficiency | 85 % | input vs battery power at a known load |
| Cellular link quality vs RSRP | table in `sil.py` | drive-test data |

## Not modelled

Shield has no fan, no battery thermistor and no fuel gauge, so the SIL has none.
Software estimates battery charge from the voltage the BQ25792 reports.
