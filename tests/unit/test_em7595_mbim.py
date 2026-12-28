"""The EM7595 over USB/IP in its MBIM composition, as on a Shield v1.5.

The host side below does what the kernel's ``cdc_mbim`` (cdc_ncm_bind_common,
cdc_ncm_init) and libmbim do: read the descriptors, GET_NTB_PARAMETERS, toggle
the data interface's alternate setting, then OPEN the MBIM function and send
commands with SEND_ENCAPSULATED_COMMAND, reading answers after each
RESPONSE_AVAILABLE notification. Data goes in NTB16 blocks.

``data/em7595-mbim-descriptors.hex`` is the modem's descriptor set as read
from a Shield v1.5 (sysfs ``descriptors``; no serial number in it).
"""

import struct
import time
from ipaddress import IPv4Address
from pathlib import Path

import pytest
from usbip_client import Attached

from shield_sil.peripherals import Board
from shield_sil.profile import Profile
from shield_sil.usbip import mbim
from shield_sil.usbip.datapath import PacketQueue
from shield_sil.usbip.mbim import InfoBuffer, InfoReader, build_ntb16, parse_ntb16
from shield_sil.usbip.shield import shield_server

EP_NOTIFY, EP_DATA_IN, EP_DATA_OUT = 7, 0x0E, 0x0F
CTRL, DATA = 12, 13
PACKET = bytes.fromhex("4500001c0000400040010000646401326464010108000000000000000000")
UNIT_DESCRIPTORS = Path(__file__).parent / "data" / "em7595-mbim-descriptors.hex"


def boot(board, seconds=30):
    for _ in range(seconds):
        with board.lock:
            board.step(1.0)


@pytest.fixture
def board():
    b = Board(Profile.load())
    assert b.modem.control == "mbim"  # Shield v1.5's composition is the default
    boot(b)
    return b


@pytest.fixture
def data_path():
    return PacketQueue()


@pytest.fixture
def dev(board, data_path):
    with shield_server(board, data=data_path) as s:
        d = Attached(s.port, "1-1")
        assert d.control(0x00, 9, 1)[0] == 0  # SET_CONFIGURATION 1
        yield d
        d.close()


def descriptors(raw):
    """[(type, bytes)] for a configuration descriptor set."""
    out, i = [], 0
    while i < len(raw):
        out.append((raw[i + 1], raw[i : i + raw[i]]))
        i += raw[i]
    return out


def shape(raw):
    """What the host drivers bind on: interfaces, class descriptors, endpoints.

    Leaves out what differs between SuperSpeed (the unit) and high speed
    (USB/IP): SuperSpeed companions, packet sizes, bMaxPower.
    """
    out = []
    for dtype, d in descriptors(raw):
        if dtype == 0x04:  # interface: number, alt, endpoints, class triplet
            out.append(("itf", d[2], d[3], d[4], d[5], d[6], d[7]))
        elif dtype == 0x05:  # endpoint: address, attributes
            out.append(("ep", d[2], d[3]))
        elif dtype in (0x0B, 0x24):  # IAD, CDC functional descriptors
            out.append((dtype, d.hex()))
    return out


def test_descriptors_match_the_unit(dev):
    unit = bytes.fromhex(UNIT_DESCRIPTORS.read_text().replace("\n", ""))
    unit_dev, unit_cfg = unit[:18], unit[18:]
    _status, ours_dev = dev.control(0x80, 6, 0x0100, 0, 18)
    # idVendor, idProduct, bcdDevice; class EF/02/01 (IAD composite)
    assert ours_dev[8:14] == unit_dev[8:14]
    assert ours_dev[4:7] == unit_dev[4:7] == b"\xef\x02\x01"
    _status, ours_cfg = dev.control(0x80, 6, 0x0200, 0, 1024)
    assert ours_cfg[4] == unit_cfg[4] == 6  # bNumInterfaces
    assert ours_cfg[7] == unit_cfg[7] == 0xA0  # bmAttributes: remote wakeup
    assert shape(ours_cfg) == shape(unit_cfg)


def test_strings_name_the_mbim_product(dev):
    _status, d = dev.control(0x80, 6, 0x0100, 0, 18)
    _status, s = dev.control(0x80, 6, 0x0300 | d[15], 0x0409, 255)
    assert s[2:].decode("utf-16-le") == "Sierra Wireless EM7595 Mobile Broadband Adapter"


def test_ncm_setup_like_cdc_ncm_init(dev):
    status, p = dev.control(0xA1, 0x80, 0, CTRL, 28)  # GET_NTB_PARAMETERS
    assert status == 0 and len(p) == 28
    w_len, formats, in_max = struct.unpack_from("<HHI", p)
    assert (w_len, formats & 1) == (28, 1) and in_max >= 2048
    assert dev.control(0x21, 0x86, 0, CTRL, data=struct.pack("<I", 8192))[0] == 0
    # Data endpoints exist only in alternate setting 1.
    assert dev.wait(dev.submit(EP_DATA_OUT, False, data=b"x"))[0] != 0
    assert dev.control(0x01, 0x0B, 1, DATA)[0] == 0  # SET_INTERFACE 13 alt 1
    assert dev.control(0x81, 0x0A, 0, DATA, 1) == (0, b"\x01")
    assert dev.control(0x01, 0x0B, 2, DATA)[0] != 0  # no alt 2


class Mbim:
    """A minimal libmbim: OPEN, COMMAND, notifications."""

    def __init__(self, dev):
        self.dev = dev
        self.txn = 0
        self.notify = dev.submit(EP_NOTIFY, True, 64)
        self.indications = []

    def _send(self, msg_type, body):
        self.txn += 1
        msg = struct.pack("<III", msg_type, 12 + len(body), self.txn) + body
        assert self.dev.control(0x21, 0, 0, CTRL, data=msg)[0] == 0
        return self.txn

    def _read(self, timeout=5.0):
        status, note = self.dev.wait(self.notify, timeout)
        assert status == 0 and note == bytes([0xA1, 0x01, 0, 0, CTRL, 0, 0, 0])
        self.notify = self.dev.submit(EP_NOTIFY, True, 64)
        status, msg = self.dev.control(0xA1, 1, 0, CTRL, 4096)
        assert status == 0 and msg
        return msg

    def _wait_for(self, msg_type, txn):
        parts = []
        while True:
            msg = self._read()
            t, length, tid = struct.unpack_from("<III", msg)
            assert length == len(msg)
            if t == mbim.INDICATE_STATUS:
                self.indications.append(msg)
                continue
            if (t, tid) == (msg_type, txn):
                if t != mbim.COMMAND_DONE:
                    return msg
                total, current = struct.unpack_from("<II", msg, 12)
                assert current == len(parts)
                parts.append(msg[20:])
                if len(parts) == total:
                    return b"".join(parts)

    def open(self):
        txn = self._send(mbim.OPEN, struct.pack("<I", 4096))
        assert struct.unpack_from("<I", self._wait_for(mbim.OPEN_DONE, txn), 12)[0] == 0

    def command(self, service, cid, ctype=mbim.QUERY, info=b""):
        body = struct.pack("<II", 1, 0) + service + struct.pack("<III", cid, ctype, len(info)) + info
        payload = self._wait_for(mbim.COMMAND_DONE, self._send(mbim.COMMAND, body))
        assert payload[:16] == service
        rcid, status, n = struct.unpack_from("<III", payload, 16)
        assert rcid == cid
        return status, payload[28 : 28 + n]

    def basic(self, cid, ctype=mbim.QUERY, info=b""):
        return self.command(mbim.UUID_BASIC_CONNECT, cid, ctype, info)

    def indication(self, cid, timeout=5.0, service=mbim.UUID_BASIC_CONNECT):
        deadline = time.monotonic() + timeout
        while True:
            for msg in self.indications:
                if msg[20:36] == service and struct.unpack_from("<I", msg, 36)[0] == cid:
                    self.indications.remove(msg)
                    n = struct.unpack_from("<I", msg, 40)[0]
                    return msg[44 : 44 + n]
            assert time.monotonic() < deadline, f"no indication for CID {cid}"
            msg = self._read(max(0.1, deadline - time.monotonic()))
            assert struct.unpack_from("<I", msg)[0] == mbim.INDICATE_STATUS
            self.indications.append(msg)


def connect_info(ip_type=mbim.IP_TYPE_IPV4V6, session=0, apn="internet"):
    return (InfoBuffer().u32(session).u32(mbim.ACTIVATION_COMMAND_ACTIVATE).string(apn).string("")
            .string("").u32(0).u32(0).u32(ip_type).raw(mbim.UUID_CONTEXT_INTERNET).build())


def test_commands_before_open_are_refused(dev):
    m = Mbim(dev)
    body = struct.pack("<II", 1, 0) + mbim.UUID_BASIC_CONNECT + struct.pack("<III", 1, 0, 0)
    txn = m._send(mbim.COMMAND, body)
    msg = m._wait_for(mbim.FUNCTION_ERROR, txn)
    assert struct.unpack_from("<I", msg, 12)[0] == mbim.PROTOCOL_ERROR_NOT_OPENED


def test_modemmanager_probe_sequence(board, dev):
    m = Mbim(dev)
    m.open()
    status, info = m.basic(mbim.CID_DEVICE_CAPS)
    r = InfoReader(info)
    assert status == 0 and [r.u32() for _ in range(8)][0] == mbim.DEVICE_TYPE_EMBEDDED
    assert (r.string(), r.string(), r.string(), r.string()) == (
        "", board.modem.imei, "SWIX12C_02.02.03.00", "EM7595")
    status, info = m.basic(mbim.CID_DEVICE_SERVICES)
    r = InfoReader(info)
    count, _max_dss = r.u32(), r.u32()
    services = set()
    for _ in range(count):
        off, _n = r.u32(), r.u32()
        services.add(info[off : off + 16])
    assert services == {s for s, _cids in mbim.UNIT_SERVICES} and count == 19  # as the unit lists
    status, info = m.basic(mbim.CID_SUBSCRIBER_READY_STATUS)
    r = InfoReader(info)
    sim = board.modem.active_sim
    assert (r.u32(), r.string(), r.string()) == (mbim.READY_INITIALIZED, sim.imsi, sim.iccid)
    status, info = m.basic(mbim.CID_REGISTER_STATE)
    r = InfoReader(info)
    assert [r.u32() for _ in range(5)][1] == mbim.REGISTER_STATE_HOME
    assert (r.string(), r.string()) == (sim.mcc_mnc, "SIL-Carrier")
    status, info = m.basic(mbim.CID_PACKET_SERVICE)
    assert struct.unpack_from("<I", info, 4)[0] == mbim.PACKET_SERVICE_ATTACHED
    # Commands the unit lacks say so the way ModemManager expects (Registration
    # Parameters, MS Basic Connect Extensions CID 14, as on the unit).
    assert m.command(mbim.UUID_MS_BASIC_CONNECT_EXT, 14)[0] == mbim.STATUS_NO_DEVICE_SUPPORT


def test_qmi_over_mbim_reaches_the_qmi_firmware(board, dev):
    from shield_sil.usbip.qmi import CTL, UIM, QmiMessage

    m = Mbim(dev)
    m.open()

    def qmi(service, client, msg_id, tlvs=None):
        frame = QmiMessage(service, client, 0, 1, msg_id, tlvs or {}).encode(from_device=False)
        status, info = m.command(mbim.UUID_QMI, mbim.CID_QMI_MSG, mbim.SET, frame)
        assert status == 0
        return QmiMessage.parse(info)

    alloc = qmi(CTL, 0, 0x0022, {0x01: bytes([UIM])})
    uim = alloc.tlvs[0x01][1]
    slots = qmi(UIM, uim, 0x0047)
    assert struct.unpack("<HH", slots.tlvs[0x02]) == (0, 0)


def test_connect_ip_configuration_and_ntb_data(board, dev, data_path):
    m = Mbim(dev)
    m.open()
    status, info = m.basic(mbim.CID_CONNECT, mbim.SET, connect_info())
    r = InfoReader(info)
    assert status == 0
    assert (r.u32(), r.u32(), r.u32(), r.u32()) == (0, mbim.ACTIVATION_STATE_ACTIVATED, 0,
                                                    mbim.IP_TYPE_IPV4)
    status, info = m.basic(mbim.CID_IP_CONFIGURATION, mbim.QUERY, struct.pack("<I", 0) + bytes(56))
    assert status == 0
    v4_flags, n_addr, addr_off = struct.unpack_from("<I4xII", info, 4)
    assert v4_flags == 0xF and n_addr == 1
    prefix, addr = struct.unpack_from("<I4s", info, addr_off)
    assert (prefix, str(IPv4Address(addr))) == (24, "100.64.1.50")

    # Data flows only once the data interface is in alt 1.
    dev.control(0x01, 0x0B, 0, DATA)
    dev.control(0x01, 0x0B, 1, DATA)
    assert dev.wait(dev.submit(EP_DATA_OUT, False, data=build_ntb16(1, 0, [PACKET, PACKET[::-1]])))[0] == 0
    assert data_path.sent.get(timeout=2) == PACKET
    assert data_path.sent.get(timeout=2) == PACKET[::-1]
    urb = dev.submit(EP_DATA_IN, True, 16384)
    data_path.inject(PACKET)
    status, block = dev.wait(urb, 2)
    assert status == 0 and parse_ntb16(block) == [(0, PACKET)]

    # Losing service tears the session down and says so.
    with board.lock:
        board.modem.set_service(False)
        board.step(1.0)
    r = InfoReader(m.indication(mbim.CID_CONNECT))
    assert (r.u32(), r.u32()) == (0, mbim.ACTIVATION_STATE_DEACTIVATED)
    dev.wait(dev.submit(EP_DATA_OUT, False, data=build_ntb16(2, 0, [PACKET])))
    time.sleep(0.1)
    assert data_path.sent.empty()


def test_ipv6_only_pdn_is_rejected(dev):
    m = Mbim(dev)
    m.open()
    status, info = m.basic(mbim.CID_CONNECT, mbim.SET, connect_info(mbim.IP_TYPE_IPV6))
    assert status == mbim.STATUS_FAILURE
    assert struct.unpack_from("<I", info, 32)[0] == mbim.NW_ERROR_UNKNOWN_PDP_ADDRESS_OR_TYPE


def test_no_sim_and_radio_off(board, dev):
    m = Mbim(dev)
    m.open()
    assert m.basic(mbim.CID_RADIO_STATE, mbim.SET, struct.pack("<I", 0)) == (
        0, struct.pack("<II", 1, 0))
    assert board.modem.cfun == 4
    assert m.basic(mbim.CID_CONNECT, mbim.SET, connect_info())[0] == mbim.STATUS_RADIO_POWER_OFF
    with board.lock:
        board.modem.remove_sim(board.modem.active_slot)
        board.step(1.0)
    status, info = m.basic(mbim.CID_SUBSCRIBER_READY_STATUS)
    assert struct.unpack_from("<I", info)[0] == mbim.READY_SIM_NOT_INSERTED
    assert m.basic(mbim.CID_PIN)[0] == mbim.STATUS_SIM_NOT_INSERTED


def test_wedged_firmware_never_answers(board, dev):
    m = Mbim(dev)
    m.open()
    with board.lock:
        board.modem.wedge()
    m._send(mbim.COMMAND, struct.pack("<II", 1, 0) + mbim.UUID_BASIC_CONNECT + struct.pack("<III", 1, 0, 0))
    with pytest.raises(TimeoutError):
        dev.wait(m.notify, 1.0)


def test_large_responses_are_fragmented():
    import threading

    from shield_sil.usbip.qmi import QmiFirmware

    lock = threading.RLock()
    fw = mbim.MbimFirmware(lambda: None, lock, QmiFirmware(lambda: None, lock))
    fw.host_max = 64
    frames = fw._fragmented(mbim.COMMAND_DONE, 7, bytes(range(200)))
    assert all(len(f) <= 64 for f in frames) and len(frames) == 5
    assert b"".join(f[20:] for f in frames) == bytes(range(200))
    assert [struct.unpack_from("<II", f, 12) for f in frames] == [(5, i) for i in range(5)]


def test_ntb16_round_trip_and_bad_blocks():
    block = build_ntb16(5, 0, [b"a" * 3, b"b" * 7])
    assert parse_ntb16(block) == [(0, b"aaa"), (0, b"b" * 7)]
    sig, hlen, seq, blen, ndp = struct.unpack_from("<IHHHH", block)
    assert (sig, hlen, seq, blen, ndp % 4) == (0x484D434E, 12, 5, len(block), 0)
    assert parse_ntb16(b"junk" * 10) == []
    assert parse_ntb16(block[:20]) == []


# --------------------------------------------------------------- MBIMEx 3.0 and the other services
EXT = mbim.UUID_MS_BASIC_CONNECT_EXT


def mbimex_v3(m):
    """What ModemManager 1.22 does after OPEN: MBIMEx version exchange (MS ext CID 15)."""
    assert m.command(EXT, 15, info=struct.pack("<HH", 0x0100, 0x0300)) == (0, struct.pack("<HH", 0x0100, 0x0300))


def test_version_exchange_switches_to_v3_layouts(board, dev):
    m = Mbim(dev)
    m.open()
    v1_register = m.basic(mbim.CID_REGISTER_STATE)[1]
    v1_packet = m.basic(mbim.CID_PACKET_SERVICE)[1]
    assert m.command(EXT, 16)[0] == mbim.STATUS_NO_DEVICE_SUPPORT  # MBIMEx 3.0 only
    mbimex_v3(m)
    status, info = m.basic(mbim.CID_SUBSCRIBER_READY_STATUS)
    r = InfoReader(info)
    sim = board.modem.active_sim
    assert (r.u32(), r.u32(), r.string(), r.string(), r.u32(), r.u32()) == (
        mbim.READY_INITIALIZED, mbim.READY_FLAG_SIM_REMOVABLE, sim.imsi, sim.iccid, 0, 0)
    register = m.basic(mbim.CID_REGISTER_STATE)[1]
    assert len(register) == len(v1_register) + 4
    r = InfoReader(register)
    [r.u32() for _ in range(5)], [r.string() for _ in range(3)], r.u32()
    assert r.u32() == mbim.PREFERRED_DATA_CLASSES
    status, packet = m.basic(mbim.CID_PACKET_SERVICE)
    assert len(packet) == len(v1_packet) + 4 + 4 + 8  # frequency range, subclass, TAI
    assert struct.unpack_from("<QQ", packet, 12) == (mbim.UPLINK_BPS, mbim.DOWNLINK_BPS)
    assert m.command(EXT, 16) == (0, InfoBuffer().u32(2).tlv_string("ROW_Generic_3GPP").build())


def test_system_and_device_caps_like_the_unit(board, dev):
    m = Mbim(dev)
    m.open()
    assert m.command(EXT, 5) == (0, struct.pack("<IIIQ", 1, 2, 1, 0))
    mbimex_v3(m)
    status, info = m.command(EXT, 6)
    r = InfoReader(info)
    fixed = [r.u32() for _ in range(7)]
    assert fixed[6] == mbim.CTRL_CAPS_REG_MANUAL | 1 << 5 | 1 << 7  # reg-manual, esim, hot swap
    assert struct.unpack("<QIII", bytes(r.u32() for _ in range(0)) + info[28:48]) == (0, 8, 0, 0)
    r.pos = 48  # data subclass, max sessions, executor, WCDMA band class
    assert r.tlv() == (mbim.TLV_UINT16_TBL, b"") and r.tlv() == (mbim.TLV_UINT16_TBL, b"")
    assert [r.tlv_string() for _ in range(4)] == ["", board.modem.imei, "SWIX12C_02.02.03.00", "EM7595"]


def subscribe(m, service, cids):
    element = InfoBuffer().raw(service).u32(len(cids))
    for c in cids:
        element.u32(c)
    info = InfoBuffer().u32(1).ref_struct_array([element.build()]).build()
    assert m.basic(mbim.CID_DEVICE_SERVICE_SUBSCRIBE_LIST, mbim.SET, info)[0] == 0


def test_slot_status_and_mappings(board, dev):
    m = Mbim(dev)
    m.open()
    subscribe(m, EXT, [4, 8])
    time.sleep(1.0)  # one poll records the slot state
    assert m.command(EXT, 7) == (0, InfoBuffer().u32(1).ref_struct_array([struct.pack("<I", 0)]).build())
    assert m.command(EXT, 8, info=struct.pack("<I", 0)) == (0, struct.pack("<II", 0, 5))  # active
    assert m.command(EXT, 8, info=struct.pack("<I", 1)) == (0, struct.pack("<II", 1, 3))  # empty
    assert m.command(EXT, 8, info=struct.pack("<I", 2))[0] == mbim.STATUS_INVALID_PARAMETERS
    bad = InfoBuffer().u32(1).ref_struct_array([struct.pack("<I", 5)]).build()
    assert m.command(EXT, 7, mbim.SET, bad)[0] == mbim.STATUS_INVALID_PARAMETERS
    with board.lock:
        board.modem.remove_sim(board.modem.active_slot)
        board.step(1.0)
    assert m.indication(8, service=EXT)[:8] == struct.pack("<II", 0, 3)


def test_lte_attach_base_stations_and_atds(board, dev):
    m = Mbim(dev)
    m.open()
    mbimex_v3(m)
    status, info = m.command(EXT, 4)
    r = InfoReader(info)
    assert (r.u32(), r.u32(), r.u32(), r.string()) == (1, 0, mbim.IP_TYPE_IPV4, "internet")
    status, info = m.command(EXT, 11)
    r = InfoReader(info)
    assert (r.u32(), r.u32()) == (mbim.DATA_CLASS_LTE, 0)
    for _ in range(3):
        assert r.ref_bytes() == b""
    serving = InfoReader(r.ref_bytes())
    assert serving.string() == board.modem.active_sim.mcc_mnc
    rsrp = round(board.modem.active_sim.signal_dbm)
    status, info = m.command(mbim.UUID_ATDS, 1)
    rssi, _ber, rscp, ecno, rsrq, rsrp_coded, snr = struct.unpack("<7I", info)
    assert (rscp, ecno, rsrq, rsrp_coded, snr) == (255, 255, 15, rsrp + 140, 13)
    assert rssi == round((rsrp + 29 + 113) / 2)
    assert m.command(EXT, 9, info=struct.pack("<I", 0))[0] == mbim.STATUS_CONTEXT_NOT_ACTIVATED


def test_ipv6_only_pdn_is_rejected_in_v3_layout(dev):
    m = Mbim(dev)
    m.open()
    mbimex_v3(m)
    info = (InfoBuffer().u32(0).u32(mbim.ACTIVATION_COMMAND_ACTIVATE).u32(0).u32(0).u32(mbim.IP_TYPE_IPV6)
            .raw(mbim.UUID_CONTEXT_INTERNET).u32(0).tlv_string("internet").tlv_string("").tlv_string("").build())
    status, info = m.basic(mbim.CID_CONNECT, mbim.SET, info)
    assert status == mbim.STATUS_FAILURE
    assert struct.unpack_from("<II", info, 32) == (mbim.NW_ERROR_UNKNOWN_PDP_ADDRESS_OR_TYPE, 0)
    assert InfoReader(info[40:]).tlv_string() == "internet"


def test_uicc_gid_files_sms_and_unhandled_services(board, dev):
    board.modem.active_sim.gid1 = bytes.fromhex("ff01")
    m = Mbim(dev)
    m.open()
    aid = bytes.fromhex("a0000000871002")
    query = InfoBuffer().u32(1).bytes_ref(aid).bytes_ref(bytes.fromhex("7fff6f3e")).u32(0).u32(0).build()
    assert m.command(mbim.UUID_MS_UICC_LOW_LEVEL, 9, info=query) == (
        0, InfoBuffer().u32(1).u32(0x90).u32(0).bytes_ref(bytes.fromhex("ff01")).build())
    query = InfoBuffer().u32(1).bytes_ref(aid).bytes_ref(bytes.fromhex("7fff6f3f")).u32(0).u32(0).build()
    assert struct.unpack_from("<III", m.command(mbim.UUID_MS_UICC_LOW_LEVEL, 9, info=query)[1]) == (1, 0x6A, 0x82)
    assert m.command(mbim.UUID_SMS, 2, info=struct.pack("<III", 0, 0, 0)) == (0, struct.pack("<II", 0, 0))
    first = m.command(mbim.UUID_SMS, 3, mbim.SET, b"")[1]
    second = m.command(mbim.UUID_SMS, 3, mbim.SET, b"")[1]
    assert struct.unpack("<I", second)[0] == struct.unpack("<I", first)[0] + 1
    assert m.command(mbim.UUID_USSD, 1, mbim.SET, b"")[0] == mbim.STATUS_NO_DEVICE_SUPPORT
    assert m.command(EXT, 14)[0] == mbim.STATUS_NO_DEVICE_SUPPORT


def test_tlv_round_trip():
    info = InfoBuffer().u32(7).tlv_string("abc").tlv_u16_array([1, 2, 3]).u32(9).build()
    r = InfoReader(info)
    assert r.u32() == 7 and r.tlv_string() == "abc"
    assert r.tlv() == (mbim.TLV_UINT16_TBL, struct.pack("<3H", 1, 2, 3)) and r.u32() == 9
