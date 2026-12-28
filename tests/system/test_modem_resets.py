"""Opt-in soak: power-cycle the modem many times and require cellular back each time.

Each system test's teardown resets the modem once, so a full run gives about 50
re-enumerations. A rare failure to recover (ModemManager drops the modem while
netifd's modemmanager proto is setting it up, and the proto blocks restarts) needs
more than that to show. Set SIL_MODEM_RESETS=<n> to run n resets in a row; the
first one that does not recover times out and writes the diagnostics, including
the whole guest log, to the run directory.

    SIL_MODEM_RESETS=100 ./sil test openwrt-24.10.3 tests/system/test_modem_resets.py
"""

import os

import pytest
from conftest import _wait_uplinks

RESETS = int(os.environ.get("SIL_MODEM_RESETS", "0") or 0)


@pytest.mark.skipif(RESETS <= 0, reason="soak test: set SIL_MODEM_RESETS=<n> to run it")
def test_cellular_recovers_after_every_modem_reset(shield):
    if shield.cellular_mode != "modem":
        pytest.skip("cellular is the stand-in NIC, not the EM7595 model")
    for i in range(1, RESETS + 1):
        shield.reset_environment()
        _wait_uplinks(shield, f"uplinks after modem reset {i} of {RESETS}")
