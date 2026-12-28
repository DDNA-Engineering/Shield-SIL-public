"""The EM7595's MBIM services beyond Basic Connect, as a Shield v1.5's module lists them.

Device Services on the unit lists 19 services (mbim.UNIT_SERVICES). ModemManager
1.22 sends commands from these ones, so they are answered here:

* Microsoft Basic Connect Extensions: the MBIMEx version exchange (the unit
  answers MBIM 1.00 / MBIMEx 3.00), system and device capabilities, SIM slot
  mappings and slot status, LTE attach configuration and status, PCO, cell
  information, location, modem configuration, provisioned contexts v2 and
  device reset.
* ATDS signal and location, SMS (an empty PDU store), UICC low-level access
  (application list, file status, read binary: ModemManager reads EF_GID1 and
  EF_GID2) and SAR configuration.

Values marked "unit" were read from a Shield v1.5 (modem firmware
SWIX12C_02.02.03.00). The
rest follow the model (SIM, signal, registration) or are SIL choices, marked
as such. Cell identities are synthetic: the unit's serving cell is not copied.

Layouts follow libmbim 1.30 (data/mbim-service-ms-basic-connect-extensions*.json,
mbim-service-atds.json, mbim-service-sms.json, mbim-service-ms-uicc-low-level-access.json,
mbim-service-ms-sar.json).
"""

from __future__ import annotations

import struct

from ..peripherals.modem import Modem, QmiError
from .mbim import (
    CELLULAR_CLASS_GSM,
    CTRL_CAPS_REG_MANUAL,
    DATA_CLASS_HSDPA,
    DATA_CLASS_HSUPA,
    DATA_CLASS_LTE,
    DATA_CLASS_UMTS,
    DEVICE_TYPE_EMBEDDED,
    IP_TYPE_IPV4,
    IP_TYPE_IPV4V6,
    IP_TYPE_IPV6,
    MBIMEX_NONE,
    MBIMEX_V3,
    SET,
    SIM_CLASS_REMOVABLE,
    SMS_CAPS_PDU_RECEIVE_SEND,
    STATUS_CONTEXT_NOT_ACTIVATED,
    STATUS_FAILURE,
    STATUS_INVALID_PARAMETERS,
    STATUS_NONE,
    STATUS_SIM_NOT_INSERTED,
    UNIT_MBIM_VERSION,
    UNIT_MBIMEX_VERSION,
    UUID_ATDS,
    UUID_CONTEXT_INTERNET,
    UUID_MS_BASIC_CONNECT_EXT,
    UUID_MS_SAR,
    UUID_MS_UICC_LOW_LEVEL,
    UUID_SMS,
    VOICE_CLASS_NO_VOICE,
    InfoBuffer,
    InfoReader,
    MbimFirmware,
    Result,
    _query_only,
    _Unsupported,
    register,
)

# MS Basic Connect Extensions CIDs (libmbim mbim-cid.h)
EXT_PROVISIONED_CONTEXTS, EXT_LTE_ATTACH_CONFIGURATION, EXT_LTE_ATTACH_INFO = 1, 3, 4
EXT_SYS_CAPS, EXT_DEVICE_CAPS, EXT_DEVICE_SLOT_MAPPINGS, EXT_SLOT_INFO_STATUS = 5, 6, 7, 8
EXT_PCO, EXT_DEVICE_RESET, EXT_BASE_STATIONS_INFO, EXT_LOCATION_INFO_STATUS = 9, 10, 11, 12
EXT_VERSION, EXT_MODEM_CONFIGURATION = 15, 16
ATDS_SIGNAL, ATDS_LOCATION = 1, 2
SMS_CONFIGURATION, SMS_READ, SMS_SEND, SMS_DELETE, SMS_MESSAGE_STORE_STATUS = 1, 2, 3, 4, 5
UICC_APPLICATION_LIST, UICC_FILE_STATUS, UICC_READ_BINARY = 7, 8, 9
SAR_CONFIG = 1

# Enum values (libmbim mbim-enums.h)
CTRL_CAPS_ESIM, CTRL_CAPS_SIM_HOT_SWAP_CAPABLE = 1 << 5, 1 << 7
SLOT_STATE_OFF, SLOT_STATE_EMPTY, SLOT_STATE_ACTIVE, SLOT_STATE_ACTIVE_ESIM = 2, 3, 5, 7
LTE_ATTACH_DETACHED, LTE_ATTACH_ATTACHED = 0, 1
CONTEXT_STATE_ENABLED = 1
ROAMING_ALLOW_ALL = 6
MEDIA_CELLULAR_ONLY = 0
SOURCE_MODEM = 3
MODEM_CONFIGURATION_COMPLETED = 2
SMS_STORAGE_INITIALIZED = 1
SMS_FORMAT_PDU = 0
SMS_FLAG_ALL, SMS_FLAG_INDEX, SMS_FLAG_NEW, SMS_FLAG_OLD = 0, 1, 2, 3
SMS_STATUS_NEW, SMS_STATUS_OLD = 0, 1
SMS_STATUS_FLAG_NONE = 0
UICC_APP_USIM = 4
UICC_FILE_ACCESS_SHAREABLE, UICC_FILE_WORKING_EF, UICC_FILE_TRANSPARENT = 2, 1, 1
PIN_TYPE_UNKNOWN, PIN_TYPE_PIN1, PIN_TYPE_ADM = 0, 2, 19  # libmbim MbimPinType

# Unit: sys caps (1 executor, 2 slots, concurrency 1, modem id 0); device caps v3
# control caps; modem configuration name.
SYS_EXECUTORS, SYS_SLOTS, SYS_CONCURRENCY, SYS_MODEM_ID = 1, 2, 1, 0
EXT_CTRL_CAPS = CTRL_CAPS_REG_MANUAL | CTRL_CAPS_ESIM | CTRL_CAPS_SIM_HOT_SWAP_CAPABLE
MODEM_CONFIGURATION_NAME = "ROW_Generic_3GPP"
DATA_CLASSES = DATA_CLASS_UMTS | DATA_CLASS_HSDPA | DATA_CLASS_HSUPA | DATA_CLASS_LTE

# Signal values the model does not carry, from the unit's ATDS reading (RSSI
# 29 dB above RSRP, RSRQ -12 dB, RS-SNR 8 dB). RSRP itself follows the model.
RSSI_ABOVE_RSRP_DB, RSRQ_DB, RSSNR_DB = 29, -12, 8
UNKNOWN32 = 0xFFFFFFFF
ATDS_UNKNOWN = 255  # RSCP / Ec/No: not on LTE

# SIL choices (synthetic, not the unit's cell): serving cell and tracking area.
CELL_ID, EARFCN, PCI, TAC = 0x00A1B201, 5110, 1, 1
# SIL choices (not read): SMS store size, USIM application id (the 3GPP RID and
# USIM PIX prefix only), SAR defaults (device-controlled, backoff off).
SMS_MAX_MESSAGES = 255
USIM_AID = bytes.fromhex("a0000000871002")
UICC_LOW_LEVEL_VERSION = 1
EF_GID1, EF_GID2 = bytes.fromhex("7fff6f3e"), bytes.fromhex("7fff6f3f")
SW_OK, SW_FILE_NOT_FOUND, SW_WRONG_OFFSET = (0x90, 0x00), (0x6A, 0x82), (0x6B, 0x00)


def _registered(fw: MbimFirmware, m: Modem) -> bool:
    return fw._registered(m)


# --------------------------------------------------------------- encoders
def _card_present(m: Modem, modem_slot: int) -> bool:
    holder = m._holder_for(modem_slot, m.sim_select_gpio)
    sim = m.sims.get(holder)
    return bool(sim and sim.present)


def _slot_state(m: Modem, index: int) -> int:
    """MS Slot Info Status for 0-based ``index`` (the module's UIM1 / UIM2)."""
    if not _card_present(m, index + 1):
        return SLOT_STATE_EMPTY
    if index + 1 != m.nv_slot:
        return SLOT_STATE_OFF
    if index == 0 and m.sim_select_gpio:
        return SLOT_STATE_ACTIVE_ESIM
    return SLOT_STATE_ACTIVE


def slot_info(m: Modem, index: int) -> bytes:
    return InfoBuffer().u32(index).u32(_slot_state(m, index)).build()


def _qmi_ip_type(fw: MbimFirmware) -> int:
    pdp = fw.qmi.profile1.get(0x11, b"\0")[0]
    return {0: IP_TYPE_IPV4, 2: IP_TYPE_IPV6, 3: IP_TYPE_IPV4V6}.get(pdp, IP_TYPE_IPV4)


def _attach_apn(fw: MbimFirmware) -> str:
    return fw.qmi.profile1.get(0x14, b"").decode(errors="replace")


def lte_attach_info(fw: MbimFirmware, m: Modem) -> bytes:
    """What the network attached with: the module's profile 1, as the QMI side stores it."""
    attached = _registered(fw, m) and not fw.detached
    b = InfoBuffer().u32(LTE_ATTACH_ATTACHED if attached else LTE_ATTACH_DETACHED)
    if fw.mbimex >= MBIMEX_V3:
        b.u32(0)  # network error
    if not attached:
        return b.u32(0).string("").string("").string("").u32(0).u32(0).build()
    return b.u32(_qmi_ip_type(fw)).string(_attach_apn(fw)).string("").string("").u32(0).u32(0).build()


def watched_ext(fw: MbimFirmware):
    """Extension state reported by notification (see MbimFirmware._watched)."""
    return [(UUID_MS_BASIC_CONNECT_EXT, EXT_SLOT_INFO_STATUS, i, lambda m, i=i: slot_info(m, i))
            for i in range(SYS_SLOTS)] + [
        (UUID_MS_BASIC_CONNECT_EXT, EXT_LTE_ATTACH_INFO, 0, lambda m: lte_attach_info(fw, m))]


def _rsrp_dbm(m: Modem) -> int:
    return round(m.active_sim.signal_dbm)


def _on_lte(fw: MbimFirmware, m: Modem) -> bool:
    return _registered(fw, m) and m.cfun == 1


# --------------------------------------------------------------- MS Basic Connect Extensions
def version(fw: MbimFirmware, ctype: int, buf: bytes) -> Result:
    _query_only(ctype)
    _host_mbim, host_ext = struct.unpack_from("<HH", buf)
    fw.mbimex = max(MBIMEX_NONE, min(host_ext, UNIT_MBIMEX_VERSION))
    fw._last.clear()  # layouts changed: start again without notifying
    return STATUS_NONE, struct.pack("<HH", UNIT_MBIM_VERSION, UNIT_MBIMEX_VERSION)


def sys_caps(fw, ctype, _buf):
    _query_only(ctype)
    return STATUS_NONE, InfoBuffer().u32(SYS_EXECUTORS).u32(SYS_SLOTS).u32(SYS_CONCURRENCY).u64(SYS_MODEM_ID).build()


def ext_device_caps(fw, ctype, _buf):
    _query_only(ctype)
    m = fw.modem
    b = (InfoBuffer().u32(DEVICE_TYPE_EMBEDDED).u32(CELLULAR_CLASS_GSM).u32(VOICE_CLASS_NO_VOICE)
         .u32(SIM_CLASS_REMOVABLE).u32(DATA_CLASSES).u32(SMS_CAPS_PDU_RECEIVE_SEND).u32(EXT_CTRL_CAPS))
    if fw.mbimex >= MBIMEX_V3:
        # Unit: no data subclass, executor 0, and no band classes reported.
        b.u64(0).u32(fw.max_sessions).u32(0).u32(0).tlv_u16_array([]).tlv_u16_array([])
        b.tlv_string("").tlv_string(m.imei).tlv_string(m.firmware).tlv_string("EM7595")
        return STATUS_NONE, b.build()
    b.u32(fw.max_sessions).string("").string(m.imei).string(m.firmware).string("EM7595").u32(0)
    return STATUS_NONE, b.build()


def device_slot_mappings(fw, ctype, buf):
    m = fw.modem
    if ctype == SET:
        r = InfoReader(buf)
        count = r.u32()
        if count != SYS_EXECUTORS:
            return STATUS_INVALID_PARAMETERS, b""
        (slot,) = struct.unpack("<I", r.ref_bytes())
        if slot >= SYS_SLOTS:
            return STATUS_INVALID_PARAMETERS, b""
        if slot + 1 != m.nv_slot:
            try:
                m.qmi_switch_slot(slot + 1)  # the module restarts on the new slot
            except QmiError:
                return STATUS_FAILURE, b""
    return STATUS_NONE, InfoBuffer().u32(1).ref_struct_array([struct.pack("<I", m.nv_slot - 1)]).build()


def slot_info_status(fw, ctype, buf):
    _query_only(ctype)
    index = InfoReader(buf).u32()
    if index >= SYS_SLOTS:
        return STATUS_INVALID_PARAMETERS, b""
    info = slot_info(fw.modem, index)
    fw.remember(UUID_MS_BASIC_CONNECT_EXT, EXT_SLOT_INFO_STATUS, info, index)
    return STATUS_NONE, info


def _lte_attach_configuration(fw: MbimFirmware) -> bytes:
    """Home, partner and non-partner entries (MBIMEx 1.0 10.5.x); all from profile 1."""
    ip_type, apn = _qmi_ip_type(fw), _attach_apn(fw)
    elements = [InfoBuffer().u32(ip_type).u32(roaming).u32(SOURCE_MODEM).string(apn).string("").string("")
                .u32(0).u32(0).build() for roaming in (0, 1, 2)]
    return InfoBuffer().u32(len(elements)).ref_struct_array(elements).build()


def lte_attach_configuration(fw, ctype, buf):
    if ctype == SET:
        r = InfoReader(buf)
        operation, count = r.u32(), r.u32()
        if operation == 0 and count:
            e = InfoReader(r.ref_bytes())  # the home entry is what the module uses
            ip_type, _roaming, _source = e.u32(), e.u32(), e.u32()
            apn = e.string()
            pdp = {IP_TYPE_IPV4: 0, IP_TYPE_IPV6: 2, IP_TYPE_IPV4V6: 3}.get(ip_type, 0)
            fw.qmi.profile1.update({0x11: bytes([pdp]), 0x14: apn.encode()})
        elif operation not in (0, 1):
            return STATUS_INVALID_PARAMETERS, b""
    return STATUS_NONE, _lte_attach_configuration(fw)


def ext_lte_attach_info(fw, ctype, _buf):
    _query_only(ctype)
    info = lte_attach_info(fw, fw.modem)
    fw.remember(UUID_MS_BASIC_CONNECT_EXT, EXT_LTE_ATTACH_INFO, info)
    return STATUS_NONE, info


def pco(fw, ctype, buf):
    _query_only(ctype)
    sid = InfoReader(buf).u32() if len(buf) >= 4 else 0
    if sid not in fw.sessions:
        return STATUS_CONTEXT_NOT_ACTIVATED, b""  # unit, with no session up
    # The simulated network sends no PCO: an empty value (SIL choice).
    return STATUS_NONE, InfoBuffer().u32(sid).u32(0).u32(0).build()


def device_reset(fw, ctype, _buf):
    if ctype != SET:
        raise _Unsupported
    fw.modem.reset()
    return STATUS_NONE, b""


def _serving_lte(fw: MbimFirmware, m: Modem) -> bytes:
    rsrp = _rsrp_dbm(m)
    return (InfoBuffer().string(m.active_sim.mcc_mnc).u32(CELL_ID).u32(EARFCN).u32(PCI).u32(TAC)
            .u32(rsrp).u32(RSRQ_DB).u32(UNKNOWN32).build())


def _neighbour_lte(m: Modem) -> bytes:
    # The unit lists one neighbour carrying only the serving cell's PCI and
    # levels; the SIL reports the same shape.
    return (InfoBuffer().string("").u32(UNKNOWN32).u32(UNKNOWN32).u32(PCI).u32(UNKNOWN32)
            .u32(_rsrp_dbm(m)).u32(RSRQ_DB).build())


def base_stations_info(fw, ctype, _buf):
    _query_only(ctype)
    m = fw.modem
    lte = _on_lte(fw, m)
    b = InfoBuffer().u32(DATA_CLASS_LTE if lte else 0)
    if fw.mbimex >= MBIMEX_V3:
        b.u32(0)  # system subtype
    b.ms_struct(b"").ms_struct(b"").ms_struct(b"")  # GSM, UMTS, TD-SCDMA serving
    b.ms_struct(_serving_lte(fw, m) if lte else b"")
    b.ms_struct_array([]).ms_struct_array([]).ms_struct_array([])  # GSM, UMTS, TD-SCDMA neighbours
    b.ms_struct_array([_neighbour_lte(m)] if lte else [])
    b.ms_struct_array([])  # CDMA
    if fw.mbimex >= MBIMEX_V3:
        b.ms_struct_array([]).ms_struct_array([])  # NR serving, NR neighbours
    return STATUS_NONE, b.build()


def location_info_status(fw, ctype, _buf):
    _query_only(ctype)
    lte = _on_lte(fw, fw.modem)
    return STATUS_NONE, InfoBuffer().u32(UNKNOWN32).u32(TAC if lte else UNKNOWN32).u32(CELL_ID if lte else UNKNOWN32).build()


def modem_configuration(fw, ctype, _buf):
    _query_only(ctype)
    if fw.mbimex < MBIMEX_V3:
        raise _Unsupported  # an MBIMEx 3.0 command
    return STATUS_NONE, InfoBuffer().u32(MODEM_CONFIGURATION_COMPLETED).tlv_string(MODEM_CONFIGURATION_NAME).build()


def _contexts_v2(fw: MbimFirmware) -> bytes:
    elements = [InfoBuffer().u32(c["id"]).raw(c["type"]).u32(_qmi_ip_type(fw)).u32(CONTEXT_STATE_ENABLED)
                .u32(ROAMING_ALLOW_ALL).u32(MEDIA_CELLULAR_ONLY).u32(SOURCE_MODEM).string(c["apn"])
                .string(c["user"]).string(c["password"]).u32(c["compression"]).u32(c["auth"]).build()
                for c in fw.contexts]
    return InfoBuffer().u32(len(elements)).ref_struct_array(elements).build()


def ext_provisioned_contexts(fw, ctype, buf):
    if ctype == SET:
        r = InfoReader(buf)
        operation, ctx = r.u32(), r.uuid()
        _ip_type, _state, _roaming, _media, _source = r.u32(), r.u32(), r.u32(), r.u32(), r.u32()
        apn, user, password = r.string(), r.string(), r.string()
        compression, auth = r.u32(), r.u32()
        if operation == 1:  # delete
            fw.contexts = [c for c in fw.contexts if c["type"] != ctx]
        elif operation == 2:  # restore factory
            fw.contexts = [{"id": 1, "type": UUID_CONTEXT_INTERNET, "apn": "internet", "user": "",
                            "password": "", "compression": 0, "auth": 0}]
        elif operation == 0:
            old = next((c for c in fw.contexts if c["type"] == ctx), None)
            cid = old["id"] if old else max((c["id"] for c in fw.contexts), default=0) + 1
            entry = {"id": cid, "type": ctx, "apn": apn, "user": user, "password": password,
                     "compression": compression, "auth": auth}
            fw.contexts = sorted([c for c in fw.contexts if c["id"] != cid] + [entry], key=lambda c: c["id"])
        else:
            return STATUS_INVALID_PARAMETERS, b""
    return STATUS_NONE, _contexts_v2(fw)


# --------------------------------------------------------------- ATDS
def atds_signal(fw, ctype, _buf):
    _query_only(ctype)
    m = fw.modem
    if not _on_lte(fw, m):
        return STATUS_NONE, InfoBuffer().u32(99).u32(99).u32(ATDS_UNKNOWN).u32(ATDS_UNKNOWN).u32(ATDS_UNKNOWN) \
            .u32(ATDS_UNKNOWN).u32(ATDS_UNKNOWN).build()
    rsrp = _rsrp_dbm(m)
    rssi = max(0, min(31, round((rsrp + RSSI_ABOVE_RSRP_DB + 113) / 2)))
    rsrq = max(0, min(34, round((RSRQ_DB + 19.5) * 2)))
    rsrp_coded = max(0, min(97, rsrp + 140))
    snr = max(0, min(35, RSSNR_DB + 5))
    return STATUS_NONE, (InfoBuffer().u32(rssi).u32(99).u32(ATDS_UNKNOWN).u32(ATDS_UNKNOWN)
                         .u32(rsrq).u32(rsrp_coded).u32(snr).build())


def atds_location(fw, ctype, _buf):
    _query_only(ctype)
    lte = _on_lte(fw, fw.modem)
    return STATUS_NONE, InfoBuffer().u32(UNKNOWN32).u32(TAC if lte else UNKNOWN32).u32(CELL_ID if lte else UNKNOWN32).build()


# --------------------------------------------------------------- SMS
def _sms_ready(fw: MbimFirmware) -> None:
    if not fw.modem.active_sim.present:
        raise _SimMissing


class _SimMissing(Exception):
    pass


def _sim_guard(fn):
    def wrapped(fw, ctype, buf):
        try:
            return fn(fw, ctype, buf)
        except _SimMissing:
            return STATUS_SIM_NOT_INSERTED, b""
    return wrapped


@_sim_guard
def sms_configuration(fw, ctype, buf):
    _sms_ready(fw)
    if ctype == SET and InfoReader(buf).u32() != SMS_FORMAT_PDU:
        return STATUS_INVALID_PARAMETERS, b""  # GSM module: PDU only
    return STATUS_NONE, (InfoBuffer().u32(SMS_STORAGE_INITIALIZED).u32(SMS_FORMAT_PDU).u32(SMS_MAX_MESSAGES)
                         .u32(0).string("").build())


@_sim_guard
def sms_read(fw, ctype, buf):
    _query_only(ctype)
    _sms_ready(fw)
    r = InfoReader(buf)
    fmt, flag, index = r.u32(), r.u32(), r.u32()
    if fmt != SMS_FORMAT_PDU:
        return STATUS_INVALID_PARAMETERS, b""
    picked = []
    for i, (status, pdu) in sorted(fw.sms_messages.items()):
        if (flag == SMS_FLAG_ALL or (flag == SMS_FLAG_INDEX and i == index)
                or (flag == SMS_FLAG_NEW and status == SMS_STATUS_NEW)
                or (flag == SMS_FLAG_OLD and status == SMS_STATUS_OLD)):
            picked.append(InfoBuffer().u32(i).u32(status).bytes_ref(pdu).build())
    if flag == SMS_FLAG_INDEX and not picked:
        return STATUS_INVALID_PARAMETERS, b""
    return STATUS_NONE, InfoBuffer().u32(SMS_FORMAT_PDU).u32(len(picked)).ref_struct_array(picked).build()


@_sim_guard
def sms_send(fw, ctype, _buf):
    if ctype != SET:
        raise _Unsupported
    _sms_ready(fw)
    m = fw.modem
    if not _registered(fw, m):
        return STATUS_FAILURE, b""
    ref = fw.sms_next_reference
    fw.sms_next_reference = (ref % 255) + 1
    return STATUS_NONE, InfoBuffer().u32(ref).build()


@_sim_guard
def sms_delete(fw, ctype, buf):
    if ctype != SET:
        raise _Unsupported
    _sms_ready(fw)
    r = InfoReader(buf)
    flag, index = r.u32(), r.u32()
    if flag == SMS_FLAG_INDEX:
        fw.sms_messages.pop(index, None)
    elif flag == SMS_FLAG_ALL:
        fw.sms_messages.clear()
    else:
        fw.sms_messages = {i: v for i, v in fw.sms_messages.items()
                           if not ((flag == SMS_FLAG_NEW and v[0] == SMS_STATUS_NEW)
                                   or (flag == SMS_FLAG_OLD and v[0] == SMS_STATUS_OLD))}
    return STATUS_NONE, b""


@_sim_guard
def sms_message_store_status(fw, ctype, _buf):
    _query_only(ctype)
    _sms_ready(fw)
    return STATUS_NONE, InfoBuffer().u32(SMS_STATUS_FLAG_NONE).u32(UNKNOWN32).build()


# --------------------------------------------------------------- UICC low-level access
def _uicc_app(fw: MbimFirmware) -> bytes:
    # The name is UTF-8 in this service; one PIN key reference (PIN1, key ref 01).
    return (InfoBuffer().u32(UICC_APP_USIM).bytes_ref(USIM_AID).bytes_ref(b"USIM").u32(1)
            .bytes_ref(bytes([0x01])).build())


@_sim_guard
def uicc_application_list(fw, ctype, _buf):
    _query_only(ctype)
    _sms_ready(fw)
    apps = [_uicc_app(fw)]
    size = sum(len(a) for a in apps)
    return STATUS_NONE, InfoBuffer().u32(UICC_LOW_LEVEL_VERSION).u32(len(apps)).u32(0).u32(size) \
        .ref_struct_array(apps).build()


def _uicc_file(fw: MbimFirmware, path: bytes) -> bytes | None:
    sim = fw.modem.active_sim
    return {EF_GID1: sim.gid1, EF_GID2: sim.gid2}.get(path)


@_sim_guard
def uicc_file_status(fw, ctype, buf):
    _query_only(ctype)
    _sms_ready(fw)
    r = InfoReader(buf)
    r.u32()
    _aid, path = r.ref_bytes(), r.ref_bytes()
    data = _uicc_file(fw, path)
    b = InfoBuffer().u32(UICC_LOW_LEVEL_VERSION)
    if data is None:
        return STATUS_NONE, b.u32(SW_FILE_NOT_FOUND[0]).u32(SW_FILE_NOT_FOUND[1]).u32(0).u32(0).u32(0) \
            .u32(0).u32(0).u32(0).u32(0).u32(0).u32(0).build()
    return STATUS_NONE, (b.u32(SW_OK[0]).u32(SW_OK[1]).u32(UICC_FILE_ACCESS_SHAREABLE).u32(UICC_FILE_WORKING_EF)
                         .u32(UICC_FILE_TRANSPARENT).u32(1).u32(len(data)).u32(PIN_TYPE_PIN1).u32(PIN_TYPE_ADM)
                         .u32(PIN_TYPE_ADM).u32(PIN_TYPE_ADM).build())


@_sim_guard
def uicc_read_binary(fw, ctype, buf):
    _query_only(ctype)
    _sms_ready(fw)
    r = InfoReader(buf)
    r.u32()
    _aid, path = r.ref_bytes(), r.ref_bytes()
    offset, size = r.u32(), r.u32()
    data = _uicc_file(fw, path)
    b = InfoBuffer().u32(UICC_LOW_LEVEL_VERSION)
    if data is None:
        return STATUS_NONE, b.u32(SW_FILE_NOT_FOUND[0]).u32(SW_FILE_NOT_FOUND[1]).bytes_ref(b"").build()
    if offset > len(data):
        return STATUS_NONE, b.u32(SW_WRONG_OFFSET[0]).u32(SW_WRONG_OFFSET[1]).bytes_ref(b"").build()
    chunk = data[offset : offset + size] if size else data[offset:]
    return STATUS_NONE, b.u32(SW_OK[0]).u32(SW_OK[1]).bytes_ref(chunk).build()


# --------------------------------------------------------------- SAR
def sar_config(fw, ctype, buf):
    if ctype == SET:
        r = InfoReader(buf)
        mode, backoff, count = r.u32(), r.u32(), r.u32()
        states = []
        for _ in range(count):
            e = InfoReader(r.ref_bytes())
            states.append((e.u32(), e.u32()))
        if mode not in (0, 1) or backoff not in (0, 1):
            return STATUS_INVALID_PARAMETERS, b""
        fw.sar = {"mode": mode, "backoff": backoff, "states": states or fw.sar["states"]}
    elements = [struct.pack("<II", a, i) for a, i in fw.sar["states"]]
    # Wi-Fi is a separate module on Shield (MAYA-W260): not integrated.
    return STATUS_NONE, (InfoBuffer().u32(fw.sar["mode"]).u32(fw.sar["backoff"]).u32(1)
                         .u32(len(elements)).ref_struct_array(elements).build())


register(UUID_MS_BASIC_CONNECT_EXT, {
    EXT_PROVISIONED_CONTEXTS: ext_provisioned_contexts,
    EXT_LTE_ATTACH_CONFIGURATION: lte_attach_configuration,
    EXT_LTE_ATTACH_INFO: ext_lte_attach_info,
    EXT_SYS_CAPS: sys_caps,
    EXT_DEVICE_CAPS: ext_device_caps,
    EXT_DEVICE_SLOT_MAPPINGS: device_slot_mappings,
    EXT_SLOT_INFO_STATUS: slot_info_status,
    EXT_PCO: pco,
    EXT_DEVICE_RESET: device_reset,
    EXT_BASE_STATIONS_INFO: base_stations_info,
    EXT_LOCATION_INFO_STATUS: location_info_status,
    EXT_VERSION: version,
    EXT_MODEM_CONFIGURATION: modem_configuration,
})
register(UUID_ATDS, {ATDS_SIGNAL: atds_signal, ATDS_LOCATION: atds_location})
register(UUID_SMS, {
    SMS_CONFIGURATION: sms_configuration,
    SMS_READ: sms_read,
    SMS_SEND: sms_send,
    SMS_DELETE: sms_delete,
    SMS_MESSAGE_STORE_STATUS: sms_message_store_status,
})
register(UUID_MS_UICC_LOW_LEVEL, {
    UICC_APPLICATION_LIST: uicc_application_list,
    UICC_FILE_STATUS: uicc_file_status,
    UICC_READ_BINARY: uicc_read_binary,
})
register(UUID_MS_SAR, {SAR_CONFIG: sar_config})

