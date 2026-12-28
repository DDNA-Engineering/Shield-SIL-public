"""The EM7595 as a USB device, backed by the board's Modem model.

Normal mode (``1199:c081``) has two compositions, chosen by ``Modem.control``.
Both start with the serial ports the upstream drivers expect (qcserial
QCSERIAL_SWI layout):

* interface 0: DM/DIAG  -> ttyUSB0 (silent here)
* interface 2: NMEA     -> ttyUSB1 (silent here)
* interface 3: AT       -> ttyUSB2, answered by ``Modem.at``

MBIM (``control = "mbim"``), as read from a Shield v1.5's EM7595 (firmware
SWIX12C_02.02.03.00): device class EF/02/01, product
"Sierra Wireless EM7595 Mobile Broadband Adapter", bcdDevice 05.04, then

* interface 4: "GPS", vendor class with one interrupt endpoint (no driver)
* IAD + interface 12: MBIM control (02/0e/00) -> cdc-wdm0, ``MbimFirmware``
* interface 13: MBIM data (0a/00/02), alt 0 idle, alt 1 bulk -> wwan0 (NTB16)

The unit runs at SuperSpeed; USB/IP presents a high-speed device, so the
descriptors here are the USB 2 equivalent (512-byte bulk packets, no
SuperSpeed companion descriptors), with the same interfaces, classes,
functional descriptors and endpoint addresses.

QMI (``control = "qmi"``): interface 8, QMI/net -> cdc-wdm0 + wwan0 (qmi_wwan
``QMI_QUIRK_SET_DTR(0x1199, 0xc081, 8)``), answered by ``QmiFirmware``.

Fastboot mode (``1199:c082``): one vendor interface (ff/42/03) and nothing
else, so no driver binds, as on a unit stuck after an interrupted update.

The device is on the bus whenever ``Modem.usb_id`` is set; every completed
boot is a new enumeration, which closes the USB/IP connection so the guest
sees an unplug and re-attaches.
"""

from __future__ import annotations

import re
import struct
import threading

from ..peripherals import Board
from ..peripherals.modem import ModemGone, ModemTimeout
from .datapath import PacketQueue, TunDataPath
from .device import EP_BULK, EP_INTERRUPT, Endpoint, Interface, Setup, Stall, UsbDevice
from .mbim import MbimFirmware, build_ntb16, parse_ntb16
from .qmi import QmiFirmware

EP_AT_IN, EP_AT_OUT = 0x84, 0x03
EP_QMI_NOTIFY, EP_QMI_IN, EP_QMI_OUT = 0x87, 0x86, 0x04
QMI_INTERFACE = 8
EP_MBIM_NOTIFY, EP_MBIM_IN, EP_MBIM_OUT = 0x87, 0x8E, 0x0F
MBIM_INTERFACE, MBIM_DATA_INTERFACE = 12, 13

# CDC NCM requests on the MBIM control interface (cdc_ncm_init, cdc_ncm_update_rxtx_max)
NCM_GET_NTB_PARAMETERS = 0x80
NCM_SET_NTB_INPUT_SIZE = 0x86
NCM_GET_NTB_INPUT_SIZE = 0x85
NCM_RESET_FUNCTION = 0x05
# NTB parameters (NCM 1.0 table 6-3). Not read from the unit; values a Qualcomm
# MBIM function of this class reports: NTB16 only, 16 KiB blocks, 4-byte
# alignment.
NTB_IN_MAX = 16384
NTB_OUT_MAX = 16384
NTB_PARAMETERS = struct.pack("<HHIHHHHIHHHH", 28, 0x0001, NTB_IN_MAX, 4, 0, 4, 0,
                             NTB_OUT_MAX, 4, 0, 4, 32)

CDC_SEND_ENCAPSULATED_COMMAND = 0x00
CDC_GET_ENCAPSULATED_RESPONSE = 0x01
CDC_SET_LINE_CODING = 0x20
CDC_SET_CONTROL_LINE_STATE = 0x22

def _response_available(interface: int) -> bytes:
    return bytes([0xA1, 0x01, 0, 0, interface, 0, 0, 0])


_QMI = [
    Interface(0, 0xFF, 0xFF, 0xFF, [Endpoint(0x81, EP_BULK), Endpoint(0x01, EP_BULK)]),
    Interface(2, 0xFF, 0xFF, 0xFF, [Endpoint(0x83, EP_INTERRUPT, 10, 9),
                                    Endpoint(0x82, EP_BULK), Endpoint(0x02, EP_BULK)]),
    Interface(3, 0xFF, 0xFF, 0xFF, [Endpoint(0x85, EP_INTERRUPT, 10, 9),
                                    Endpoint(EP_AT_IN, EP_BULK), Endpoint(EP_AT_OUT, EP_BULK)]),
    Interface(QMI_INTERFACE, 0xFF, 0xFF, 0xFF, [Endpoint(EP_QMI_NOTIFY, EP_INTERRUPT, 8, 9),
                                                Endpoint(EP_QMI_IN, EP_BULK),
                                                Endpoint(EP_QMI_OUT, EP_BULK)]),
]

def _cs(subtype: int, body: bytes) -> bytes:
    """A CDC class-specific interface descriptor (CS_INTERFACE)."""
    return bytes([3 + len(body), 0x24, subtype]) + body


_SERIAL = [
    Interface(0, 0xFF, 0xFF, 0x30, [Endpoint(0x01, EP_BULK), Endpoint(0x81, EP_BULK)]),
    Interface(2, 0xFF, 0xFF, 0x60, [Endpoint(0x83, EP_INTERRUPT, 10, 9),
                                    Endpoint(0x82, EP_BULK), Endpoint(0x02, EP_BULK)],
              extra=_cs(0x00, b"\x10\x01") + _cs(0x01, b"\x00\x00") + _cs(0x02, b"\x02")
              + _cs(0x06, b"\x00\x00")),
    Interface(3, 0xFF, 0xFF, 0x40, [Endpoint(0x85, EP_INTERRUPT, 10, 9),
                                    Endpoint(EP_AT_IN, EP_BULK), Endpoint(EP_AT_OUT, EP_BULK)],
              extra=_cs(0x00, b"\x10\x01") + _cs(0x01, b"\x00\x00") + _cs(0x02, b"\x02")
              + _cs(0x06, b"\x00\x00")),
]
# MBIM functional descriptor: bcdMBIMVersion 1.00, wMaxControlMessage 4096,
# bNumberFilters 32, bMaxFilterSize 128, wMaxSegmentSize 2048,
# bmNetworkCapabilities 0x20 (SET_NTB_INPUT_SIZE). Extended: version 1.00,
# 64 outstanding commands, wMTU 1500. As read from the unit.
_MBIM_DESC = _cs(0x1B, struct.pack("<HHBBHB", 0x0100, 4096, 32, 128, 2048, 0x20))
_MBIM_EXT_DESC = _cs(0x1C, struct.pack("<HBH", 0x0100, 64, 1500))
_MBIM = _SERIAL + [
    Interface(4, 0xFF, 0xFF, 0xFF, [Endpoint(0x86, EP_INTERRUPT, 64, 9)], name="GPS"),
    Interface(MBIM_INTERFACE, 0x02, 0x0E, 0x00, [Endpoint(EP_MBIM_NOTIFY, EP_INTERRUPT, 64, 9)],
              extra=_cs(0x00, b"\x10\x01") + _cs(0x06, bytes([MBIM_INTERFACE, MBIM_DATA_INTERFACE]))
              + _MBIM_DESC + _MBIM_EXT_DESC,
              prefix=bytes([8, 0x0B, MBIM_INTERFACE, 2, 0x02, 0x0E, 0x00, 0x00])),
    Interface(MBIM_DATA_INTERFACE, 0x0A, 0x00, 0x02, []),
    Interface(MBIM_DATA_INTERFACE, 0x0A, 0x00, 0x02,
              [Endpoint(EP_MBIM_IN, EP_BULK), Endpoint(EP_MBIM_OUT, EP_BULK)], alt=1),
]

_FASTBOOT = [Interface(0, 0xFF, 0x42, 0x03, [Endpoint(0x81, EP_BULK), Endpoint(0x01, EP_BULK)],
                       name="fastboot")]

_ECHO = re.compile(r"^AT(?:[ZQV][01]?|&F0?)*E([01])")


class Em7595Usb(UsbDevice):
    vendor_id = 0x1199
    manufacturer = "Sierra Wireless, Incorporated"

    def __init__(self, board: Board, data: TunDataPath | PacketQueue | None = None,
                 indication_period_s: float = 0.5) -> None:
        super().__init__()
        self.board = board
        self.data = data
        self.data_in_packets = 0
        self.data_dropped = 0
        self.data_in_octets = 0
        self.data_out_octets = 0
        if data is not None:
            data.set_receiver(self._downlink)
        self.serial = "SIL" + board.modem.imei
        self.qmi, self.mbim = self._new_firmware()
        self._responses: list[bytes] = []
        self._at_buf = b""
        self._echo = True
        self.at_log: list[tuple[str, str]] = []
        self.data_out_packets = 0
        self._ntb_seq = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._indications, args=(indication_period_s,),
                                        name="em7595-ind", daemon=True)
        self._thread.start()

    # --- identity follows the model ---------------------------------------
    @property
    def fastboot(self) -> bool:
        return self.board.modem.fastboot

    @property
    def mbim_mode(self) -> bool:
        return self.board.modem.control == "mbim"

    @property
    def product_id(self) -> int:  # type: ignore[override]
        return 0xC082 if self.fastboot else 0xC081

    @property
    def product(self) -> str:  # type: ignore[override]
        if self.fastboot:
            return "Android"
        return "Sierra Wireless EM7595 Mobile Broadband Adapter" if self.mbim_mode else "Sierra Wireless EM7595"

    @property
    def bcd_device(self) -> int:  # type: ignore[override]
        return 0x0504 if self.mbim_mode and not self.fastboot else 0x0006

    @property
    def device_class(self) -> int:  # type: ignore[override]
        return 0xEF if self.mbim_mode and not self.fastboot else 0

    @property
    def device_subclass(self) -> int:  # type: ignore[override]
        return 0x02 if self.mbim_mode and not self.fastboot else 0

    @property
    def device_protocol(self) -> int:  # type: ignore[override]
        return 0x01 if self.mbim_mode and not self.fastboot else 0

    @property
    def config_attributes(self) -> int:  # type: ignore[override]
        return 0xA0 if self.mbim_mode else 0x80  # remote wakeup, as on the unit

    @property
    def interfaces(self) -> list[Interface]:  # type: ignore[override]
        if self.fastboot:
            return _FASTBOOT
        return _MBIM if self.mbim_mode else _QMI

    @interfaces.setter
    def interfaces(self, _value) -> None:
        pass  # fixed by the mode

    @property
    def control_interface(self) -> int:
        return MBIM_INTERFACE if self.mbim_mode else QMI_INTERFACE

    def present(self) -> bool:
        with self.board.lock:
            return self.board.modem.usb_id is not None

    def generation(self) -> int:
        with self.board.lock:
            m = self.board.modem
            return m.enumerations * 2 + (1 if m.fastboot else 0)

    def _new_firmware(self) -> tuple[QmiFirmware, MbimFirmware]:
        qmi = QmiFirmware(lambda: self.board.modem, self.board.lock)
        mbim = MbimFirmware(lambda: self.board.modem, self.board.lock, qmi, stats=self._stats)
        return qmi, mbim

    def _stats(self) -> tuple[int, int, int, int]:
        return self.data_in_octets, self.data_in_packets, self.data_out_octets, self.data_out_packets

    def disconnect(self) -> None:
        super().disconnect()
        with self.lock:
            self._responses.clear()
            self._at_buf = b""
            self._echo = True
            # Neither QMI clients nor an MBIM session survive an unplug.
            self.qmi, self.mbim = self._new_firmware()

    def close(self) -> None:
        self._stop.set()
        if self.data is not None:
            self.data.set_receiver(None)
            self.data.close()

    # --- endpoint 0 class requests -----------------------------------------
    def class_request(self, setup: Setup, data: bytes) -> bytes:
        if self.fastboot or setup.kind != 1:
            raise Stall
        if setup.request in (CDC_SET_CONTROL_LINE_STATE, CDC_SET_LINE_CODING) and not setup.is_in:
            return b""
        if (setup.index & 0xFF) != self.control_interface:
            raise Stall
        if setup.request == CDC_SEND_ENCAPSULATED_COMMAND and not setup.is_in:
            if self._wedged():
                return b""  # accepted by the USB core, never answered
            fw = self.mbim if self.mbim_mode else self.qmi
            for frame in fw.handle(data):
                self._queue_response(frame)
            return b""
        if setup.request == CDC_GET_ENCAPSULATED_RESPONSE and setup.is_in:
            return self._responses.pop(0) if self._responses else b""
        if self.mbim_mode:
            return self._ncm_request(setup, data)
        raise Stall

    def _ncm_request(self, setup: Setup, data: bytes) -> bytes:
        if setup.request == NCM_GET_NTB_PARAMETERS and setup.is_in:
            return NTB_PARAMETERS
        if setup.request == NCM_GET_NTB_INPUT_SIZE and setup.is_in:
            return struct.pack("<I", NTB_IN_MAX)
        if setup.request == NCM_SET_NTB_INPUT_SIZE and not setup.is_in:
            if len(data) < 4 or not 2048 <= struct.unpack_from("<I", data)[0] <= NTB_IN_MAX:
                raise Stall
            return b""
        if setup.request == NCM_RESET_FUNCTION and not setup.is_in:
            return b""
        raise Stall

    def _queue_response(self, frame: bytes) -> None:
        with self.lock:
            self._responses.append(frame)
            ep = EP_MBIM_NOTIFY if self.mbim_mode else EP_QMI_NOTIFY
            self.send_in(ep, _response_available(self.control_interface))

    def _wedged(self) -> bool:
        with self.board.lock:
            return self.board.modem.wedged

    # --- bulk endpoints ----------------------------------------------------
    def out_transfer(self, ep: int, data: bytes) -> None:
        if self.fastboot:
            return
        if ep == EP_AT_OUT:
            self._at_bytes(data)
        elif ep == EP_QMI_OUT and not self.mbim_mode:
            self._uplink(0, data)
        elif ep == EP_MBIM_OUT and self.mbim_mode:
            for session, packet in parse_ntb16(data):
                self._uplink(session, packet)

    def _at_bytes(self, data: bytes) -> None:
        self._at_buf += data
        while b"\r" in self._at_buf:
            raw, self._at_buf = self._at_buf.split(b"\r", 1)
            line = raw.decode(errors="replace").strip("\n ")
            if not line:
                continue
            with self.board.lock:
                try:
                    reply = self.board.modem.at(line)
                except (ModemTimeout, ModemGone):
                    continue  # a wedged or departing module stays silent
            self.at_log.append((line, reply))
            out = (line + "\r") if self._echo else ""
            m = _ECHO.match(line.upper())
            if m and reply == "OK":
                self._echo = m.group(1) == "1"
            self.send_in(EP_AT_IN, (out + "\r\n" + reply + "\r\n").encode())

    # --- wwan0 data (raw IP) -------------------------------------------------
    def _carrying(self, session: int = 0) -> bool:
        """Packets flow with a data session up while the modem has data.

        QMI: raw-IP link layer and a WDS call. MBIM: the session is connected
        and the data interface is in its active alternate setting.
        """
        with self.board.lock:
            m = self.board.modem
            if m.wedged or not m.data_up:
                return False
            if self.mbim_mode:
                return (self.alt_settings.get(MBIM_DATA_INTERFACE, 0) == 1
                        and self.mbim.carrying(session))
            return self.qmi.link_layer == 2 and bool(self.qmi.calls)

    def _uplink(self, session: int, packet: bytes) -> None:
        self.data_out_packets += 1
        self.data_out_octets += len(packet)
        if self.data is not None and packet and self._carrying(session):
            self.data.send(packet)
        else:
            self.data_dropped += 1

    def _downlink(self, packet: bytes) -> None:
        if not self.configuration or self.fastboot:
            self.data_dropped += 1
            return
        if self.mbim_mode:
            with self.board.lock:
                session = self.mbim.data_session()
            if session is None or not self._carrying(session):
                self.data_dropped += 1
                return
            self._ntb_seq += 1
            self.data_in_packets += 1
            self.data_in_octets += len(packet)
            self.send_in(EP_MBIM_IN, build_ntb16(self._ntb_seq, session, [packet]))
            return
        if self._carrying():
            self.data_in_packets += 1
            self.data_in_octets += len(packet)
            self.send_in(EP_QMI_IN, packet)
        else:
            self.data_dropped += 1

    # --- indications ---------------------------------------------------------
    def _indications(self, period: float) -> None:
        while not self._stop.wait(period):
            if not self.configuration or self.fastboot or self._wedged():
                continue
            fw = self.mbim if self.mbim_mode else self.qmi
            for frame in fw.poll_indications():
                self._queue_response(frame)
