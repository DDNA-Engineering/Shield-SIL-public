"""The EM7595's MBIM function: control messages on cdc-wdm0 and NTB16 data on wwan0.

A real Shield v1.5 drives its EM7595 over MBIM (``cdc_mbim`` on interfaces
12/13, ModemManager through ``mbim-proxy``). This module is
the firmware side of that link:

* Control: MBIM 1.0 messages (OPEN, CLOSE, COMMAND, INDICATE_STATUS) carried
  in CDC SEND_ENCAPSULATED_COMMAND / GET_ENCAPSULATED_RESPONSE. Message and
  field layouts follow libmbim 1.30 (data/mbim-service-*.json and the struct
  builder in mbim-message.c), the version OpenWrt 24.10 ships.
* Services: Device Services lists the 19 services and command sets read from
  a Shield v1.5's EM7595 (SWIX12C_02.02.03.00), so ModemManager takes the
  same paths it takes on the unit. Answered: Basic Connect, the QMI-over-MBIM
  service (QMUX frames to the same ``QmiFirmware`` the QMI composition uses),
  and in mbim_ext.py the Microsoft extensions (MBIMEx version exchange, SIM
  slots, LTE attach, cell info, modem configuration), ATDS, SMS, UICC
  low-level access, SAR and firmware ID, as much as ModemManager 1.22 uses
  (src/mm-broadband-modem-mbim.c, mm-bearer-mbim.c, mm-sim-mbim.c).
* MBIMEx: the unit answers the version exchange with MBIM 1.00 / MBIMEx 3.00.
  ModemManager opens with MBIMEx v3, so after the exchange Basic Connect uses
  the v2 (Register State, Signal State) and v3 (Subscriber Ready Status,
  Packet Service, Connect, IP Packet Filters) layouts. Before it, and for a
  host that asks for less, the MBIM 1.0 layouts.
* Data: NCM Transfer Blocks (NTH16 + one NDP16 per block, ``IPS<session>``
  signature, raw IP datagrams), as ``cdc_mbim`` sends and expects them.

Listed commands this model does not implement (the ones ModemManager never
sends: phonebook, STK, auth, QDU, voice, the vendor services) are answered with
the status ``NoDeviceSupport``.
State comes from the ``Modem`` model on the board, read under the board lock.
"""

from __future__ import annotations

import struct
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv4Network

from ..peripherals.modem import Modem, ModemState
from .qmi import QmiFirmware

# Message types (MBIM 1.0 section 9; libmbim mbim-message.h)
OPEN, CLOSE, COMMAND, HOST_ERROR = 0x1, 0x2, 0x3, 0x4
OPEN_DONE, CLOSE_DONE, COMMAND_DONE = 0x80000001, 0x80000002, 0x80000003
FUNCTION_ERROR, INDICATE_STATUS = 0x80000004, 0x80000007

# Protocol errors (FUNCTION_ERROR) and status codes (COMMAND_DONE)
PROTOCOL_ERROR_FRAGMENT_OUT_OF_SEQUENCE = 2
PROTOCOL_ERROR_LENGTH_MISMATCH = 3
PROTOCOL_ERROR_NOT_OPENED = 5
PROTOCOL_ERROR_UNKNOWN = 6
STATUS_NONE = 0
STATUS_FAILURE = 2
STATUS_SIM_NOT_INSERTED = 3
STATUS_NOT_REGISTERED = 7
STATUS_NO_DEVICE_SUPPORT = 9
STATUS_PACKET_SERVICE_DETACHED = 12
STATUS_MAX_ACTIVATED_CONTEXTS = 13
STATUS_CONTEXT_NOT_ACTIVATED = 16
STATUS_RADIO_POWER_OFF = 20
STATUS_INVALID_PARAMETERS = 21

QUERY, SET = 0, 1


def _uuid(hexstr: str) -> bytes:
    return bytes.fromhex(hexstr.replace("-", ""))


UUID_BASIC_CONNECT = _uuid("a289cc33-bcbb-8b4f-b6b0-133ec2aae6df")
UUID_QMI = _uuid("d1a30bc2-f97a-6e43-bf65-c7e24fb0f0d3")
UUID_CONTEXT_INTERNET = _uuid("7e5e2a7e-4e6f-7272-736b-656e7e5e2a7e")
UUID_CONTEXT_NONE = _uuid("b43f758c-a560-4b46-b35e-c5869641fb54")
UUID_SMS = _uuid("533fbeeb-14fe-4467-9f90-33a223e56c3f")
UUID_USSD = _uuid("e550a0c8-5e82-479e-82f7-10abf4c3351f")
UUID_PHONEBOOK = _uuid("4bf38476-1e6a-41db-b1d8-bed289c25bdb")
UUID_STK = _uuid("d8f20131-fcb5-4e17-8602-d6ed3816164c")
UUID_AUTH = _uuid("1d2b5ff7-0aa1-48b2-aa52-50f15767174e")
UUID_MS_HOST_SHUTDOWN = _uuid("883b7c26-985f-43fa-9804-27d7fb80959c")
UUID_MS_FIRMWARE_ID = _uuid("e9f7dea2-feaf-4009-93ce-90a3694103b6")
UUID_ATDS = _uuid("5967bdcc-7fd2-49a2-9f5c-b2e70e527db3")
UUID_QDU = _uuid("6427015f-579d-48f5-8c54-f43ed1e76f83")
UUID_MS_UICC_LOW_LEVEL = _uuid("c2f6588e-f037-4bc9-8665-f4d44bd09367")
UUID_MS_BASIC_CONNECT_EXT = _uuid("3d01dcc5-fef5-4d05-0d3a-bef7058e9aaf")
UUID_MS_SAR = _uuid("68223d04-9f6c-4e0f-822d-28441fb72340")
UUID_MS_VOICE_EXT = _uuid("8d8b9eba-37be-449b-8f1e-61cb034a702e")
UUID_GOOGLE = _uuid("3e1e92cf-c53d-4f14-85d0-a86ad9e12245")

# Device Services as read from a Shield v1.5's EM7595 (mbimcli
# --query-device-services; SWIX12C_02.02.03.00), in the unit's order. Three
# services libmbim does not know are vendor ones. Every entry has DSS payload 0
# and max DSS instances 0, and the function reports max DSS sessions 0.
UNIT_SERVICES: list[tuple[bytes, list[int]]] = [
    (UUID_BASIC_CONNECT, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 15, 16, 19, 20, 21, 22, 23]),
    (UUID_SMS, [1, 2, 3, 4, 5]),
    (UUID_USSD, [1]),
    (UUID_PHONEBOOK, [1, 2, 3, 4]),
    (UUID_STK, [1, 2, 3]),
    (UUID_AUTH, [1, 3]),
    (UUID_QMI, [1]),
    (UUID_MS_HOST_SHUTDOWN, [1, 2]),
    (_uuid("2d0c12c9-0e6a-495a-915c-8d174fe5d63c"), [1, 2, 3, 4, 7]),
    (UUID_MS_FIRMWARE_ID, [1]),
    (UUID_ATDS, [1, 2, 3, 4, 9, 10]),
    (UUID_QDU, [1, 2, 3]),
    (UUID_MS_UICC_LOW_LEVEL, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]),
    (UUID_MS_BASIC_CONNECT_EXT, [1, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14, 15, 16]),
    (UUID_MS_SAR, [1, 2]),
    (UUID_MS_VOICE_EXT, [10]),
    (_uuid("cfd497ea-f0ae-4f71-9aca-14266eaef198"), [1, 2, 3, 4, 5, 6, 7]),
    (_uuid("fbc51292-74bb-484a-abb3-5bf133f70b50"), [1]),
    (UUID_GOOGLE, [1]),
]

# MBIMEx versions as 0xMMmm (libmbim mbim-device.c): what the unit reports.
MBIMEX_NONE, MBIMEX_V2, MBIMEX_V3 = 0x0100, 0x0200, 0x0300
UNIT_MBIM_VERSION, UNIT_MBIMEX_VERSION = 0x0100, MBIMEX_V3

# Basic Connect CIDs
CID_DEVICE_CAPS, CID_SUBSCRIBER_READY_STATUS, CID_RADIO_STATE = 1, 2, 3
CID_PIN, CID_PIN_LIST, CID_HOME_PROVIDER, CID_PREFERRED_PROVIDERS = 4, 5, 6, 7
CID_VISIBLE_PROVIDERS, CID_REGISTER_STATE, CID_PACKET_SERVICE = 8, 9, 10
CID_SIGNAL_STATE, CID_CONNECT, CID_PROVISIONED_CONTEXTS = 11, 12, 13
CID_IP_CONFIGURATION, CID_DEVICE_SERVICES = 15, 16
CID_DEVICE_SERVICE_SUBSCRIBE_LIST, CID_PACKET_STATISTICS = 19, 20
CID_NETWORK_IDLE_HINT, CID_EMERGENCY_MODE, CID_IP_PACKET_FILTERS = 21, 22, 23
CID_QMI_MSG = 1

# Enum values (libmbim mbim-enums.h)
DEVICE_TYPE_EMBEDDED = 1
CELLULAR_CLASS_GSM = 1
VOICE_CLASS_NO_VOICE = 1
SIM_CLASS_REMOVABLE = 2
DATA_CLASS_UMTS, DATA_CLASS_HSDPA, DATA_CLASS_HSUPA, DATA_CLASS_LTE = 1 << 2, 1 << 3, 1 << 4, 1 << 5
SMS_CAPS_PDU_RECEIVE_SEND = 0x3
CTRL_CAPS_REG_MANUAL = 1
READY_INITIALIZED, READY_SIM_NOT_INSERTED = 1, 2
READY_FLAG_SIM_REMOVABLE = 1 << 2  # the unit reports only this flag
ACCESS_MEDIA_UNKNOWN = 0
FREQUENCY_RANGE_UNKNOWN = 0
# Preferred data classes in Register State v2. Read from the unit, but the line
# was cut after "gprs, edge, umts, hsdpa, hsupa, lte, 1xrtt, 1xevdo, 1": GSM to
# LTE plus every CDMA class is assumed for the rest (no 5G bits were shown).
PREFERRED_DATA_CLASSES = 0x3F | (0x7F << 16)
# TLV types (libmbim mbim-tlv.h)
TLV_WCHAR_STR, TLV_UINT16_TBL = 10, 11
PIN_STATE_UNLOCKED = 0
PIN_TYPE_PIN1 = 2
PIN_MODE_NOT_SUPPORTED, PIN_MODE_DISABLED = 0, 2
PIN_FORMAT_NUMERIC = 1
PROVIDER_STATE_HOME, PROVIDER_STATE_VISIBLE, PROVIDER_STATE_REGISTERED = 1, 1 << 3, 1 << 4
REGISTER_STATE_DEREGISTERED, REGISTER_STATE_SEARCHING, REGISTER_STATE_HOME = 1, 2, 3
REGISTER_MODE_AUTOMATIC = 1
REGISTRATION_FLAG_PACKET_SERVICE_AUTOMATIC_ATTACH = 2
PACKET_SERVICE_ATTACHED, PACKET_SERVICE_DETACHED = 2, 4
PACKET_SERVICE_ACTION_ATTACH, PACKET_SERVICE_ACTION_DETACH = 0, 1
ACTIVATION_COMMAND_DEACTIVATE, ACTIVATION_COMMAND_ACTIVATE = 0, 1
ACTIVATION_STATE_ACTIVATED, ACTIVATION_STATE_DEACTIVATED = 1, 3
IP_TYPE_DEFAULT, IP_TYPE_IPV4, IP_TYPE_IPV6, IP_TYPE_IPV4V6, IP_TYPE_IPV4_AND_IPV6 = 0, 1, 2, 3, 4
NW_ERROR_NONE = 0
NW_ERROR_UNKNOWN_PDP_ADDRESS_OR_TYPE = 28
IP_CONFIG_ADDRESS_GATEWAY_DNS_MTU = 0xF
RSSI_UNKNOWN, ERROR_RATE_UNKNOWN = 99, 99

# Notifications sent before the host sets a subscribe list (MBIM 1.0 10.5.29:
# a function reports every Basic Connect notification until told otherwise).
_DEFAULT_EVENTS = {
    UUID_BASIC_CONNECT: {CID_SUBSCRIBER_READY_STATUS, CID_RADIO_STATE, CID_REGISTER_STATE,
                         CID_PACKET_SERVICE, CID_SIGNAL_STATE, CID_CONNECT,
                         CID_PROVISIONED_CONTEXTS, CID_IP_CONFIGURATION},
}

# Uplink and downlink rates reported in Packet Service, as the unit reported
# them on LTE.
UPLINK_BPS, DOWNLINK_BPS = 100_000_000, 600_000_000


# ---------------------------------------------------------------- encoding
class InfoBuffer:
    """An MBIM information buffer: fixed part plus a variable part.

    Offsets written by ``string``/``ref`` are relative to the start of this
    buffer, as MBIM requires for both a message's information buffer and a
    nested structure (libmbim ``_mbim_struct_builder_complete``).
    """

    def __init__(self) -> None:
        self.fixed = bytearray()
        self.var = bytearray()
        self._fixups: list[int] = []

    def u32(self, v: int) -> InfoBuffer:
        self.fixed += struct.pack("<I", v & 0xFFFFFFFF)
        return self

    def u64(self, v: int) -> InfoBuffer:
        self.fixed += struct.pack("<Q", v)
        return self

    def raw(self, b: bytes) -> InfoBuffer:
        self.fixed += b
        return self

    def _offset(self, data: bytes, length_field: bool, pad: bool = True) -> None:
        if not data:
            self.fixed += struct.pack("<I", 0)
        else:
            self._fixups.append(len(self.fixed))
            self.fixed += struct.pack("<I", len(self.var))
            self.var += data
            if pad and len(data) % 4:
                self.var += b"\0" * (4 - len(data) % 4)
        if length_field:
            self.fixed += struct.pack("<I", len(data))

    def string(self, s: str) -> InfoBuffer:
        self._offset(s.encode("utf-16-le"), length_field=True)
        return self

    def ref(self, data: bytes) -> InfoBuffer:
        """Offset only (ref-ipv4, ipv4-array, struct-array): the count is another field."""
        self._offset(data, length_field=False)
        return self

    def bytes_ref(self, data: bytes) -> InfoBuffer:
        """Raw bytes as an (offset, length) pair (ref-byte-array without a size field)."""
        self._offset(data, length_field=True)
        return self

    def tlv(self, tlv_type: int, data: bytes) -> InfoBuffer:
        """An inline TLV (MBIMEx v3): type, reserved, padding length, data length, data."""
        pad = (-len(data)) % 4
        self.fixed += struct.pack("<HBBI", tlv_type, 0, pad, len(data)) + data + b"\0" * pad
        return self

    def tlv_string(self, s: str) -> InfoBuffer:
        return self.tlv(TLV_WCHAR_STR, s.encode("utf-16-le"))

    def tlv_u16_array(self, values: list[int]) -> InfoBuffer:
        return self.tlv(TLV_UINT16_TBL, b"".join(struct.pack("<H", v) for v in values))

    def ms_struct(self, data: bytes) -> InfoBuffer:
        """An (offset, size) pair to one structure; empty data is (0, 0)."""
        self._offset(data, length_field=True)
        return self

    def ms_struct_array(self, elements: list[bytes]) -> InfoBuffer:
        """An (offset, size) pair to a count followed by the elements back to back.

        libmbim reads the elements one after another, so each element must be
        fixed-size (no strings), or carry its strings in its own tail.
        """
        if not elements:
            return self.ms_struct(b"")
        return self.ms_struct(struct.pack("<I", len(elements)) + b"".join(elements))

    def ref_struct_array(self, elements: list[bytes]) -> InfoBuffer:
        """One (offset, length) pair per element; the count is another field."""
        for e in elements:
            self._offset(e, length_field=True)
        return self

    def build(self) -> bytes:
        out = bytearray(self.fixed)
        base = len(self.fixed)
        for pos in self._fixups:
            (off,) = struct.unpack_from("<I", out, pos)
            struct.pack_into("<I", out, pos, off + base)
        return bytes(out + self.var)


class InfoReader:
    """Reads fields from an information buffer the way libmbim lays them out."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def u32(self) -> int:
        (v,) = struct.unpack_from("<I", self.data, self.pos)
        self.pos += 4
        return v

    def uuid(self) -> bytes:
        v = self.data[self.pos : self.pos + 16]
        if len(v) != 16:
            raise struct.error("short uuid")
        self.pos += 16
        return v

    def string(self) -> str:
        return self.ref_bytes().decode("utf-16-le", errors="replace")

    def ref_bytes(self) -> bytes:
        """An (offset, length) pair: string or ref-byte-array."""
        off, n = self.u32(), self.u32()
        if not n:
            return b""
        if off + n > len(self.data):
            raise struct.error("field outside buffer")
        return self.data[off : off + n]

    def ref_sized(self, n: int) -> bytes:
        """An offset whose length is another field (ref-byte-array with a size field)."""
        off = self.u32()
        if not n:
            return b""
        if off + n > len(self.data):
            raise struct.error("field outside buffer")
        return self.data[off : off + n]

    def tlv(self) -> tuple[int, bytes]:
        if self.pos + 8 > len(self.data):
            raise struct.error("short TLV")
        tlv_type, _reserved, pad, n = struct.unpack_from("<HBBI", self.data, self.pos)
        start = self.pos + 8
        if start + n > len(self.data):
            raise struct.error("TLV outside buffer")
        self.pos = start + n + pad
        return tlv_type, self.data[start : start + n]

    def tlv_string(self) -> str:
        tlv_type, data = self.tlv()
        if tlv_type != TLV_WCHAR_STR:
            raise struct.error(f"TLV type {tlv_type}, expected a string")
        return data.decode("utf-16-le", errors="replace")


def message(msg_type: int, txn: int, body: bytes) -> bytes:
    return struct.pack("<III", msg_type, 12 + len(body), txn) + body


def _provider(sim, registered: bool, rssi: int) -> bytes:
    state = PROVIDER_STATE_HOME | PROVIDER_STATE_VISIBLE | (PROVIDER_STATE_REGISTERED if registered else 0)
    return (InfoBuffer().string(sim.mcc_mnc).u32(state).string(sim.carrier)
            .u32(CELLULAR_CLASS_GSM).u32(rssi).u32(ERROR_RATE_UNKNOWN).build())


# ---------------------------------------------------------------- NTB16
NTH16_SIGNATURE = 0x484D434E  # "NCMH"
NDP16_IPS = 0x00535049  # "IPS" + session id in the top byte


def parse_ntb16(block: bytes) -> list[tuple[int, bytes]]:
    """Datagrams in an NTB16 from the host: [(session id, raw IP packet)]."""
    out: list[tuple[int, bytes]] = []
    if len(block) < 12:
        return out
    sig, hlen, _seq, blen, ndp = struct.unpack_from("<IHHHH", block)
    if sig != NTH16_SIGNATURE or hlen != 12 or blen > len(block):
        return out
    seen = set()
    while ndp and ndp not in seen and ndp + 8 <= blen:
        seen.add(ndp)
        nsig, nlen, nxt = struct.unpack_from("<IHH", block, ndp)
        if (nsig & 0x00FFFFFF) == NDP16_IPS and nlen >= 16:
            session = nsig >> 24
            for i in range(ndp + 8, ndp + nlen - 3, 4):
                idx, ln = struct.unpack_from("<HH", block, i)
                if idx == 0 or ln == 0:
                    break
                if idx + ln <= blen:
                    out.append((session, block[idx : idx + ln]))
        ndp = nxt
    return out


def build_ntb16(seq: int, session: int, packets: list[bytes]) -> bytes:
    """One NTB16 holding ``packets``: NTH16, NDP16 (4-aligned), then the datagrams."""
    ndp_off = 12
    ndp_len = 8 + 4 * (len(packets) + 1)
    pos = ndp_off + ndp_len
    entries, payload = [], b""
    for p in packets:
        pad = (-pos) % 4
        payload += b"\0" * pad
        pos += pad
        entries.append((pos, len(p)))
        payload += p
        pos += len(p)
    ndp = struct.pack("<IHH", NDP16_IPS | (session << 24), ndp_len, 0)
    ndp += b"".join(struct.pack("<HH", i, n) for i, n in entries) + b"\0\0\0\0"
    head = struct.pack("<IHHHH", NTH16_SIGNATURE, 12, seq & 0xFFFF, pos, ndp_off)
    return head + ndp + payload


# ---------------------------------------------------------------- the firmware
@dataclass
class _Session:
    ip_type: int
    apn: str


@dataclass
class _Fragments:
    txn: int
    total: int
    parts: list[bytes] = field(default_factory=list)


class MbimFirmware:
    """Answers MBIM control messages from the host and produces notifications.

    ``modem`` returns the board's Modem; ``lock`` is the board lock. ``qmi``
    answers QMI-over-MBIM frames. ``bearer`` holds the IPv4 settings handed out
    when a session connects; ``stats`` returns (in_octets, in_packets,
    out_octets, out_packets) for Packet Statistics.
    """

    max_control_transfer = 4096  # wMaxControlMessage in the MBIM functional descriptor
    max_sessions = 8

    def __init__(self, modem: Callable[[], Modem], lock: threading.RLock, qmi: QmiFirmware,
                 bearer: dict[str, str] | None = None,
                 stats: Callable[[], tuple[int, int, int, int]] | None = None) -> None:
        self._modem = modem
        self._lock = lock
        self.qmi = qmi
        self.bearer = bearer or qmi.bearer
        self._stats = stats or (lambda: (0, 0, 0, 0))
        self.opened = False
        self.host_max = self.max_control_transfer
        self.events: dict[bytes, set[int]] = {k: set(v) for k, v in _DEFAULT_EVENTS.items()}
        self.sessions: dict[int, _Session] = {}
        self.detached = False  # Packet Service detach from the host
        self.contexts = [{"id": 1, "type": UUID_CONTEXT_INTERNET, "apn": "internet",
                          "user": "", "password": "", "compression": 0, "auth": 0}]
        self.signal_interval = 0
        self.requests: list[tuple[bytes, int, int]] = []  # (service, cid, type) log
        self._frag: _Fragments | None = None
        self._last: dict[tuple[bytes, int, int], bytes] = {}
        self.mbimex = MBIMEX_NONE  # negotiated by the MS Basic Connect Extensions version exchange
        self.network_idle_hint = 0
        self.packet_filters: dict[int, list[tuple[bytes, bytes]]] = {}
        self.sms_messages: dict[int, tuple[int, bytes]] = {}  # index -> (status, PDU)
        self.sms_next_reference = 1
        self.sar = {"mode": 0, "backoff": 0, "states": [(0xFFFFFFFF, 0)]}

    # --- entry points ---------------------------------------------------
    def handle(self, raw: bytes) -> list[bytes]:
        """One message from the host (one SEND_ENCAPSULATED_COMMAND)."""
        if len(raw) < 12:
            return []
        msg_type, length, txn = struct.unpack_from("<III", raw)
        if length != len(raw):
            return [self._function_error(txn, PROTOCOL_ERROR_LENGTH_MISMATCH)]
        with self._lock:
            if msg_type == OPEN:
                (self.host_max,) = struct.unpack_from("<I", raw, 12) if len(raw) >= 16 else (4096,)
                self._reset()
                self.opened = True
                return [message(OPEN_DONE, txn, struct.pack("<I", STATUS_NONE))]
            if msg_type == CLOSE:
                self._reset()
                return [message(CLOSE_DONE, txn, struct.pack("<I", STATUS_NONE))]
            if msg_type == HOST_ERROR:
                return []
            if not self.opened:
                return [self._function_error(txn, PROTOCOL_ERROR_NOT_OPENED)]
            if msg_type != COMMAND or len(raw) < 48:
                return [self._function_error(txn, PROTOCOL_ERROR_UNKNOWN)]
            return self._command_fragment(txn, raw)

    def poll_indications(self) -> list[bytes]:
        """INDICATE_STATUS messages for state that changed since the last poll."""
        out: list[bytes] = []
        with self._lock:
            if not self.opened:
                return out
            m = self._modem()
            if not m.data_up or self.detached:
                for sid in list(self.sessions):
                    del self.sessions[sid]
                    self._notify(out, UUID_BASIC_CONNECT, CID_CONNECT, self._connect_info(sid))
            for service, cid, tag, fn in self._watched():
                info = fn(m)
                key = (service, cid, tag)
                if self._last.get(key) != info:
                    if key in self._last:
                        self._notify(out, service, cid, info)
                    self._last[key] = info
        for frame in self.qmi.poll_indications():
            # QMI has its own per-client registrations; these are not filtered
            # by the MBIM subscribe list.
            out += self._indicate(UUID_QMI, CID_QMI_MSG, frame)
        return out

    def _watched(self) -> list[tuple[bytes, int, int, Callable[[Modem], bytes]]]:
        """State reported by notification when it changes: (service, cid, tag, encoder).

        ``tag`` tells apart notifications of one command about different
        things (Slot Info Status for each slot).
        """
        from .mbim_ext import watched_ext

        return [(UUID_BASIC_CONNECT, CID_SUBSCRIBER_READY_STATUS, 0, self._ready_status),
                (UUID_BASIC_CONNECT, CID_RADIO_STATE, 0, self._radio_state),
                (UUID_BASIC_CONNECT, CID_REGISTER_STATE, 0, self._register_state),
                (UUID_BASIC_CONNECT, CID_PACKET_SERVICE, 0, self._packet_service),
                (UUID_BASIC_CONNECT, CID_SIGNAL_STATE, 0, self._signal_state),
                *watched_ext(self)]

    def remember(self, service: bytes, cid: int, info: bytes, tag: int = 0) -> None:
        """A response already told the host this state: no notification for it."""
        self._last[(service, cid, tag)] = info

    def carrying(self, session: int) -> bool:
        """Data flows on ``session`` while it is connected and the modem has data."""
        m = self._modem()
        return session in self.sessions and m.data_up and not m.wedged and not self.detached

    def data_session(self) -> int | None:
        """The session downlink packets belong to (the first connected one)."""
        return min(self.sessions) if self.sessions else None

    # --- framing ----------------------------------------------------------
    def _reset(self) -> None:
        self.opened = False
        self.sessions.clear()
        self.detached = False
        self.events = {k: set(v) for k, v in _DEFAULT_EVENTS.items()}
        self._frag = None
        self._last.clear()
        self.mbimex = MBIMEX_NONE
        self.network_idle_hint = 0
        self.packet_filters.clear()

    def _function_error(self, txn: int, code: int) -> bytes:
        return message(FUNCTION_ERROR, txn, struct.pack("<I", code))

    def _command_fragment(self, txn: int, raw: bytes) -> list[bytes]:
        total, current = struct.unpack_from("<II", raw, 12)
        body = raw[20:]
        if total <= 1:
            self._frag = None
            return self._command(txn, body)
        if current == 0:
            self._frag = _Fragments(txn, total, [body])
        elif self._frag is None or self._frag.txn != txn or current != len(self._frag.parts):
            self._frag = None
            return [self._function_error(txn, PROTOCOL_ERROR_FRAGMENT_OUT_OF_SEQUENCE)]
        else:
            self._frag.parts.append(body)
        if len(self._frag.parts) < total:
            return []
        whole = b"".join(self._frag.parts)
        self._frag = None
        return self._command(txn, whole)

    def _command(self, txn: int, body: bytes) -> list[bytes]:
        service = body[:16]
        cid, ctype, n = struct.unpack_from("<III", body, 16)
        buf = body[28 : 28 + n]
        self.requests.append((service, cid, ctype))
        handler = _HANDLERS.get((service, cid))
        status, info = STATUS_NO_DEVICE_SUPPORT, b""
        if handler is not None:
            try:
                status, info = handler(self, ctype, buf)
            except (struct.error, UnicodeDecodeError, IndexError):
                status, info = STATUS_INVALID_PARAMETERS, b""
        payload = service + struct.pack("<III", cid, status, len(info)) + info
        return self._fragmented(COMMAND_DONE, txn, payload)

    def _fragmented(self, msg_type: int, txn: int, payload: bytes) -> list[bytes]:
        room = max(64, min(self.host_max, self.max_control_transfer)) - 20
        chunks = [payload[i : i + room] for i in range(0, len(payload), room)] or [b""]
        return [message(msg_type, txn, struct.pack("<II", len(chunks), i) + c)
                for i, c in enumerate(chunks)]

    def _indicate(self, service: bytes, cid: int, info: bytes) -> list[bytes]:
        payload = service + struct.pack("<II", cid, len(info)) + info
        return self._fragmented(INDICATE_STATUS, 0, payload)

    def _notify(self, out: list[bytes], service: bytes, cid: int, info: bytes) -> None:
        if cid in self.events.get(service, set()):
            out += self._indicate(service, cid, info)

    # --- state -> information buffers -------------------------------------
    @property
    def modem(self) -> Modem:
        return self._modem()

    @staticmethod
    def _registered(m: Modem) -> bool:
        return m.state in (ModemState.REGISTERED, ModemState.CONNECTED)

    def _rssi(self, m: Modem) -> int:
        sim = m.active_sim
        if not sim.present or not self._registered(m):
            return RSSI_UNKNOWN
        # MBIM RSSI: 0 = -113 dBm or less, 31 = -51 dBm or more, 2 dB steps.
        # From RSRP like the AT port's +CSQ: bars, not RF accuracy.
        return max(0, min(31, round((sim.signal_dbm + 140) / 2)))

    def _ready_status(self, m: Modem) -> bytes:
        sim = m.active_sim
        b = InfoBuffer().u32(READY_INITIALIZED if sim.present else READY_SIM_NOT_INSERTED)
        if self.mbimex >= MBIMEX_V3:
            b.u32(READY_FLAG_SIM_REMOVABLE)
        if not sim.present:
            return b.string("").string("").u32(0).u32(0).build()
        numbers = [sim.msisdn] if sim.msisdn else []
        b.string(sim.imsi).string(sim.iccid).u32(0).u32(len(numbers))
        return b.ref_struct_array([n.encode("utf-16-le") for n in numbers]).build()

    def _radio_state(self, m: Modem) -> bytes:
        return InfoBuffer().u32(1).u32(1 if m.cfun == 1 else 0).build()

    def _register_state(self, m: Modem) -> bytes:
        sim = m.active_sim
        if self._registered(m):
            state, classes, pid, name = REGISTER_STATE_HOME, DATA_CLASS_LTE, sim.mcc_mnc, sim.carrier
        else:
            searching = m.state is ModemState.SEARCHING and m.cfun == 1 and sim.present
            state = REGISTER_STATE_SEARCHING if searching else REGISTER_STATE_DEREGISTERED
            classes, pid, name = 0, "", ""
        b = (InfoBuffer().u32(NW_ERROR_NONE).u32(state).u32(REGISTER_MODE_AUTOMATIC)
             .u32(classes).u32(CELLULAR_CLASS_GSM).string(pid).string(name).string("")
             .u32(REGISTRATION_FLAG_PACKET_SERVICE_AUTOMATIC_ATTACH))
        if self.mbimex >= MBIMEX_V2:
            b.u32(PREFERRED_DATA_CLASSES)
        return b.build()

    def _packet_service(self, m: Modem) -> bytes:
        attached = self._registered(m) and not self.detached
        b = InfoBuffer().u32(NW_ERROR_NONE)
        if attached:
            b.u32(PACKET_SERVICE_ATTACHED).u32(DATA_CLASS_LTE).u64(UPLINK_BPS).u64(DOWNLINK_BPS)
        else:
            b.u32(PACKET_SERVICE_DETACHED).u32(0).u64(0).u64(0)
        if self.mbimex >= MBIMEX_V2:
            b.u32(FREQUENCY_RANGE_UNKNOWN)
        if self.mbimex >= MBIMEX_V3:
            # Data subclass, then the TAI: the unit reports 000/000 and TAC 0 here.
            b.u32(0).raw(struct.pack("<HHI", 0, 0, 0))
        return b.build()

    def _signal_state(self, m: Modem) -> bytes:
        b = (InfoBuffer().u32(self._rssi(m)).u32(ERROR_RATE_UNKNOWN).u32(self.signal_interval)
             .u32(0).u32(0xFFFFFFFF))
        if self.mbimex >= MBIMEX_V2:
            b.ms_struct_array([])  # RSRP/SNR: the unit reports none
        return b.build()

    def _connect_info(self, sid: int, ip_type: int | None = None, nw_error: int = NW_ERROR_NONE,
                      state: int | None = None, apn: str | None = None) -> bytes:
        s = self.sessions.get(sid)
        if state is None:
            state = ACTIVATION_STATE_ACTIVATED if s else ACTIVATION_STATE_DEACTIVATED
        if ip_type is None:
            ip_type = s.ip_type if s else IP_TYPE_DEFAULT
        ctx = UUID_CONTEXT_INTERNET if s or nw_error else UUID_CONTEXT_NONE
        b = InfoBuffer().u32(sid).u32(state).u32(0).u32(ip_type).raw(ctx).u32(nw_error)
        if self.mbimex >= MBIMEX_V3:
            b.u32(ACCESS_MEDIA_UNKNOWN).tlv_string(apn if apn is not None else s.apn if s else "")
        return b.build()

    def _contexts_info(self) -> bytes:
        elements = [InfoBuffer().u32(c["id"]).raw(c["type"]).string(c["apn"]).string(c["user"])
                    .string(c["password"]).u32(c["compression"]).u32(c["auth"]).build()
                    for c in self.contexts]
        return InfoBuffer().u32(len(elements)).ref_struct_array(elements).build()


# ---------------------------------------------------------------- handlers
Result = tuple[int, bytes]


def _query_only(ctype: int) -> None:
    if ctype != QUERY:
        raise _Unsupported


class _Unsupported(Exception):
    pass


def device_caps(fw: MbimFirmware, ctype: int, _buf: bytes) -> Result:
    _query_only(ctype)
    m = fw.modem
    data = DATA_CLASS_UMTS | DATA_CLASS_HSDPA | DATA_CLASS_HSUPA | DATA_CLASS_LTE
    info = (InfoBuffer().u32(DEVICE_TYPE_EMBEDDED).u32(CELLULAR_CLASS_GSM).u32(VOICE_CLASS_NO_VOICE)
            .u32(SIM_CLASS_REMOVABLE).u32(data).u32(SMS_CAPS_PDU_RECEIVE_SEND).u32(CTRL_CAPS_REG_MANUAL)
            .u32(fw.max_sessions).string("").string(m.imei).string(m.firmware).string("EM7595")
            .build())
    return STATUS_NONE, info


def subscriber_ready_status(fw, ctype, _buf):
    _query_only(ctype)
    return STATUS_NONE, fw._ready_status(fw.modem)


def radio_state(fw, ctype, buf):
    m = fw.modem
    if ctype == SET:
        on = InfoReader(buf).u32()
        if on not in (0, 1):
            return STATUS_INVALID_PARAMETERS, b""
        m.at("AT+CFUN=1" if on else "AT+CFUN=4")
    info = fw._radio_state(m)
    fw.remember(UUID_BASIC_CONNECT, CID_RADIO_STATE, info)
    return STATUS_NONE, info


def pin(fw, ctype, _buf):
    if not fw.modem.active_sim.present:
        return STATUS_SIM_NOT_INSERTED, b""
    if ctype == SET:
        # PIN1 is disabled on Shield's SIMs: enabling, entering or changing it
        # is not something the SIL models.
        return STATUS_FAILURE, b""
    return STATUS_NONE, InfoBuffer().u32(PIN_TYPE_PIN1).u32(PIN_STATE_UNLOCKED).u32(3).build()


def pin_list(fw, ctype, _buf):
    _query_only(ctype)
    if not fw.modem.active_sim.present:
        return STATUS_SIM_NOT_INSERTED, b""
    b = InfoBuffer().u32(PIN_MODE_DISABLED).u32(PIN_FORMAT_NUMERIC).u32(4).u32(8)
    for _ in range(9):
        b.u32(PIN_MODE_NOT_SUPPORTED).u32(0).u32(0).u32(0)
    return STATUS_NONE, b.build()


def home_provider(fw, ctype, _buf):
    _query_only(ctype)
    m = fw.modem
    if not m.active_sim.present:
        return STATUS_SIM_NOT_INSERTED, b""
    return STATUS_NONE, _provider(m.active_sim, fw._registered(m), fw._rssi(m))


def visible_providers(fw, ctype, _buf):
    _query_only(ctype)
    m = fw.modem
    sim = m.active_sim
    if m.cfun != 1:
        return STATUS_RADIO_POWER_OFF, b""
    if not sim.present or not sim.service or sim.signal_dbm <= -120.0:
        return STATUS_NONE, InfoBuffer().u32(0).build()
    elem = _provider(sim, fw._registered(m), fw._rssi(m))
    return STATUS_NONE, InfoBuffer().u32(1).ref_struct_array([elem]).build()


def register_state(fw, ctype, buf):
    m = fw.modem
    if ctype == SET:
        r = InfoReader(buf)
        provider, action = r.string(), r.u32()
        if action == 1 and provider and provider != m.active_sim.mcc_mnc:
            return STATUS_FAILURE, b""  # only the SIM's own network is on air
    info = fw._register_state(m)
    fw.remember(UUID_BASIC_CONNECT, CID_REGISTER_STATE, info)
    return STATUS_NONE, info


def packet_service(fw, ctype, buf):
    m = fw.modem
    if ctype == SET:
        action = InfoReader(buf).u32()
        if action == PACKET_SERVICE_ACTION_DETACH:
            fw.detached = True
            fw.sessions.clear()
        elif action == PACKET_SERVICE_ACTION_ATTACH:
            if m.cfun != 1:
                return STATUS_RADIO_POWER_OFF, b""
            if not fw._registered(m):
                return STATUS_NOT_REGISTERED, b""
            fw.detached = False
        else:
            return STATUS_INVALID_PARAMETERS, b""
    info = fw._packet_service(m)
    fw.remember(UUID_BASIC_CONNECT, CID_PACKET_SERVICE, info)
    return STATUS_NONE, info


def signal_state(fw, ctype, buf):
    if ctype == SET:
        fw.signal_interval = InfoReader(buf).u32()
    info = fw._signal_state(fw.modem)
    fw.remember(UUID_BASIC_CONNECT, CID_SIGNAL_STATE, info)
    return STATUS_NONE, info


def _connect_request(fw: MbimFirmware, r: InfoReader) -> tuple[int, str, int]:
    """(activation command, APN, IP type) from a Connect set, in the negotiated layout."""
    command = r.u32()
    if fw.mbimex >= MBIMEX_V3:
        _compression, _auth, ip_type = r.u32(), r.u32(), r.u32()
        r.uuid()  # context type
        r.u32()  # media preference
        apn = r.tlv_string()
        return command, apn, ip_type
    apn, _user, _password = r.string(), r.string(), r.string()
    _compression, _auth, ip_type = r.u32(), r.u32(), r.u32()
    return command, apn, ip_type


def connect(fw, ctype, buf):
    r = InfoReader(buf)
    sid = r.u32()
    if ctype == QUERY:
        return STATUS_NONE, fw._connect_info(sid)
    command, apn, ip_type = _connect_request(fw, r)
    m = fw.modem
    if command == ACTIVATION_COMMAND_DEACTIVATE:
        if sid not in fw.sessions:
            return STATUS_CONTEXT_NOT_ACTIVATED, fw._connect_info(sid)
        del fw.sessions[sid]
        return STATUS_NONE, fw._connect_info(sid)
    if command != ACTIVATION_COMMAND_ACTIVATE or sid >= fw.max_sessions:
        return STATUS_INVALID_PARAMETERS, b""
    if m.cfun != 1:
        return STATUS_RADIO_POWER_OFF, b""
    if not fw._registered(m):
        return STATUS_NOT_REGISTERED, b""
    if fw.detached or not m.data_up:
        return STATUS_PACKET_SERVICE_DETACHED, b""
    if sid in fw.sessions:
        return STATUS_NONE, fw._connect_info(sid)
    if fw.sessions:
        return STATUS_MAX_ACTIVATED_CONTEXTS, b""  # one PDN, as the net lab has one
    if ip_type == IP_TYPE_IPV6:
        # The simulated network hands out IPv4 only (IPv6
        # bearers are not modelled), so an IPv6-only PDN is rejected as a
        # network would reject an unsupported PDP type.
        return STATUS_FAILURE, fw._connect_info(sid, IP_TYPE_IPV6, NW_ERROR_UNKNOWN_PDP_ADDRESS_OR_TYPE,
                                                 ACTIVATION_STATE_DEACTIVATED, apn)
    # Default, IPv4, IPv4v6 and IPv4-and-IPv6 requests all get an IPv4-only PDN.
    fw.sessions[sid] = _Session(IP_TYPE_IPV4, apn)
    return STATUS_NONE, fw._connect_info(sid)


def provisioned_contexts(fw, ctype, buf):
    if ctype == SET:
        r = InfoReader(buf)
        cid, ctx = r.u32(), r.uuid()
        apn, user, password = r.string(), r.string(), r.string()
        compression, auth = r.u32(), r.u32()
        entry = {"id": cid, "type": ctx, "apn": apn, "user": user, "password": password,
                 "compression": compression, "auth": auth}
        fw.contexts = [c for c in fw.contexts if c["id"] != cid] + [entry]
        fw.contexts.sort(key=lambda c: c["id"])
    return STATUS_NONE, fw._contexts_info()


def ip_configuration(fw, ctype, buf):
    _query_only(ctype)
    sid = InfoReader(buf).u32()
    if sid not in fw.sessions:
        return STATUS_CONTEXT_NOT_ACTIVATED, b""
    b = fw.bearer
    prefix = IPv4Network(f"0.0.0.0/{b['netmask']}").prefixlen
    dns = list(dict.fromkeys(d for d in (b.get("dns1"), b.get("dns2")) if d))
    addr = struct.pack("<I", prefix) + IPv4Address(b["address"]).packed
    info = (InfoBuffer().u32(sid).u32(IP_CONFIG_ADDRESS_GATEWAY_DNS_MTU).u32(0)
            .u32(1).ref(addr)                                  # IPv4 addresses
            .u32(0).ref(b"")                                   # IPv6 addresses
            .ref(IPv4Address(b["gateway"]).packed).ref(b"")    # gateways
            .u32(len(dns)).ref(b"".join(IPv4Address(d).packed for d in dns))
            .u32(0).ref(b"")                                   # IPv6 DNS
            .u32(int(b.get("mtu", 1500))).u32(0)
            .build())
    return STATUS_NONE, info


def device_services(fw, ctype, _buf):
    _query_only(ctype)
    elements = []
    for service, cids in UNIT_SERVICES:
        e = InfoBuffer().raw(service).u32(0).u32(0).u32(len(cids))
        for c in cids:
            e.u32(c)
        elements.append(e.build())
    return STATUS_NONE, InfoBuffer().u32(len(elements)).u32(0).ref_struct_array(elements).build()


def subscribe_list(fw, ctype, buf):
    if ctype != SET:
        raise _Unsupported
    r = InfoReader(buf)
    count = r.u32()
    events: dict[bytes, set[int]] = {}
    for _ in range(count):
        off, n = r.u32(), r.u32()
        e = InfoReader(buf[off : off + n])
        service, ncids = e.uuid(), e.u32()
        events[service] = {e.u32() for _ in range(ncids)}
    fw.events = events
    elements = []
    for service, cids in events.items():
        b = InfoBuffer().raw(service).u32(len(cids))
        for c in sorted(cids):
            b.u32(c)
        elements.append(b.build())
    return STATUS_NONE, InfoBuffer().u32(len(elements)).ref_struct_array(elements).build()


def preferred_providers(fw, ctype, _buf):
    """The SIM's preferred list: the home network only (the SIL's SIMs carry no PLMN list)."""
    _query_only(ctype)
    m = fw.modem
    if not m.active_sim.present:
        return STATUS_SIM_NOT_INSERTED, b""
    elem = _provider(m.active_sim, fw._registered(m), RSSI_UNKNOWN)
    return STATUS_NONE, InfoBuffer().u32(1).ref_struct_array([elem]).build()


def network_idle_hint(fw, ctype, buf):
    if ctype == SET:
        fw.network_idle_hint = InfoReader(buf).u32() & 1
    return STATUS_NONE, InfoBuffer().u32(fw.network_idle_hint).build()


def emergency_mode(fw, ctype, _buf):
    _query_only(ctype)
    return STATUS_NONE, InfoBuffer().u32(0).build()  # no emergency calls on a data module


def ip_packet_filters(fw, ctype, buf):
    """Stored per session and echoed back; the data path does not filter."""
    r = InfoReader(buf)
    sid = r.u32()
    v3 = fw.mbimex >= MBIMEX_V3
    if ctype == SET:
        count = r.u32()
        filters = []
        for _ in range(count):
            e = InfoReader(r.ref_bytes())
            size = e.u32()
            filters.append((e.ref_sized(size), e.ref_sized(size)))
        fw.packet_filters[sid] = filters
    elif sid not in fw.sessions:
        return STATUS_CONTEXT_NOT_ACTIVATED, b""
    filters = fw.packet_filters.get(sid, [])
    elements = []
    for i, (filt, mask) in enumerate(filters):
        e = InfoBuffer().u32(len(filt)).ref(filt).ref(mask)
        if v3:
            e.u32(i + 1)  # filter id
        elements.append(e.build())
    return STATUS_NONE, InfoBuffer().u32(sid).u32(len(elements)).ref_struct_array(elements).build()


def packet_statistics(fw, ctype, _buf):
    _query_only(ctype)
    in_octets, in_packets, out_octets, out_packets = fw._stats()
    return STATUS_NONE, (InfoBuffer().u32(0).u32(0).u64(in_octets).u64(in_packets)
                         .u64(out_octets).u64(out_packets).u32(0).u32(0).build())


def qmi_msg(fw, ctype, buf):
    if ctype != SET:
        raise _Unsupported
    frames = fw.qmi.handle(buf)
    if not frames:
        return STATUS_FAILURE, b""
    return STATUS_NONE, frames[0]


def _guard(fn):
    def wrapped(fw, ctype, buf):
        try:
            return fn(fw, ctype, buf)
        except _Unsupported:
            return STATUS_NO_DEVICE_SUPPORT, b""
    return wrapped


_HANDLERS: dict[tuple[bytes, int], Callable[[MbimFirmware, int, bytes], Result]] = {
    (UUID_BASIC_CONNECT, cid): _guard(fn) for cid, fn in {
        CID_DEVICE_CAPS: device_caps,
        CID_SUBSCRIBER_READY_STATUS: subscriber_ready_status,
        CID_RADIO_STATE: radio_state,
        CID_PIN: pin,
        CID_PIN_LIST: pin_list,
        CID_HOME_PROVIDER: home_provider,
        CID_VISIBLE_PROVIDERS: visible_providers,
        CID_REGISTER_STATE: register_state,
        CID_PACKET_SERVICE: packet_service,
        CID_SIGNAL_STATE: signal_state,
        CID_CONNECT: connect,
        CID_PROVISIONED_CONTEXTS: provisioned_contexts,
        CID_IP_CONFIGURATION: ip_configuration,
        CID_DEVICE_SERVICES: device_services,
        CID_DEVICE_SERVICE_SUBSCRIBE_LIST: subscribe_list,
        CID_PACKET_STATISTICS: packet_statistics,
        CID_PREFERRED_PROVIDERS: preferred_providers,
        CID_NETWORK_IDLE_HINT: network_idle_hint,
        CID_EMERGENCY_MODE: emergency_mode,
        CID_IP_PACKET_FILTERS: ip_packet_filters,
    }.items()
}
_HANDLERS[(UUID_QMI, CID_QMI_MSG)] = _guard(qmi_msg)


def register(service: bytes, handlers: dict[int, Callable[[MbimFirmware, int, bytes], Result]]) -> None:
    for cid, fn in handlers.items():
        _HANDLERS[(service, cid)] = _guard(fn)


from . import mbim_ext  # noqa: E402,F401  registers the extension services


def uuid_str(b: bytes) -> str:
    return str(uuid.UUID(bytes=b))
