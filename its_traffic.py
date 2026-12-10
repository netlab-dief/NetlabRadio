#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""IEEE 802.11p traffic generator: virtual ITS stations, EDCA model, replay.

Standard library + NumPy. Frames are built here (802.11 QoS Data in OCB mode,
LLC/SNAP, GeoNetworking single-hop broadcast, BTP-B, CAM in UPER); the OFDM
waveform is produced by ieee80211p_native.encode, the existing PHY.

Four quantities are kept strictly apart:
  generated   frames produced by a station's traffic process;
  scheduled   frames given a transmission start by the EDCA simulator
              (simulated collisions included);
  transmitted bursts accepted by UHD and confirmed with BURST_ACK
              (hardware mode only);
  measured    RF occupancy from energy detection on received IQ samples.

All virtual stations share one simulated collision domain with ideal carrier
sensing. One SDR cannot reproduce independent radios: see TRAFFIC_GENERATOR.md.
No Decentralized Congestion Control (DCC) mechanism is implemented.
"""
from __future__ import annotations

import collections
import csv
import dataclasses
import heapq
import io
import json
import math
import random
import struct
import tempfile
import threading
import time
import zlib
from pathlib import Path

import numpy as np

# 802.11 OFDM PHY with 10 MHz channel spacing (802.11p): 8 us symbols.
SAMPLE_RATE = 10e6
SLOT_NS = 13_000
SIFS_NS = 32_000
# Approximate window in which two starts cannot sense each other (aCCATime).
CCA_WINDOW_NS = 8_000
DBPS = (24, 36, 48, 72, 96, 144, 192, 216)
MBPS = tuple(d / 8 for d in DBPS)
ENCODING_LABELS = ('BPSK 1/2', 'BPSK 3/4', 'QPSK 1/2', 'QPSK 3/4',
                   '16QAM 1/2', '16QAM 3/4', '64QAM 2/3', '64QAM 3/4')


def airtime_ns(psdu_len, encoding):
    """PPDU duration: 32 us preamble, 8 us SIGNAL, 8 us per DATA symbol."""
    return 40_000 + 8_000 * math.ceil((22 + 8 * psdu_len) / DBPS[encoding])


# EIFS - DIFS = SIFS + ACK duration at the lowest rate (802.11 EIFS definition).
EIFS_EXTRA_NS = SIFS_NS + airtime_ns(14, 0)
# dot11OCBActivated EDCA defaults: AIFSN, CWmin, CWmax (aCWmin 15, aCWmax 1023).
EDCA = {'AC_VO': (2, 3, 7), 'AC_VI': (3, 7, 15), 'AC_BE': (6, 15, 1023), 'AC_BK': (9, 15, 1023)}
AC_UP = {'AC_BK': 1, 'AC_BE': 0, 'AC_VI': 5, 'AC_VO': 6}
AC_TC = {'AC_VO': 0, 'AC_VI': 1, 'AC_BE': 2, 'AC_BK': 3}
STATION_TYPES = {0: 'unknown', 1: 'pedestrian', 2: 'cyclist', 3: 'moped', 4: 'motorcycle',
                 5: 'passengerCar', 6: 'bus', 7: 'lightTruck', 8: 'heavyTruck', 9: 'trailer',
                 10: 'specialVehicles', 11: 'tram', 15: 'roadSideUnit'}
MESSAGES = ('cam', 'generic', 'pcap')
MODELS = ('periodic', 'jitter', 'poisson', 'etsi_cam', 'trace')
BROADCAST = b'\xff' * 6
LLC_SNAP_GN = b'\xaa\xaa\x03\x00\x00\x00\x89\x47'
BTP_PORT_CAM = 2001
# Arbitrary non-ETSI destination port for opaque test payloads (BTP port 0 = automatic).
BTP_PORT_GENERIC = 65000
GN_BTP_OVERHEAD = len(LLC_SNAP_GN) + 4 + 8 + 28 + 4
MAX_GENERIC_PAYLOAD = 1500 - GN_BTP_OVERHEAD
ITS_EPOCH_UNIX = 1072915200  # 2004-01-01T00:00:00Z
LEAP_SECONDS_SINCE_2004 = 5
# EN 302 637-2 CAM generation constants; T_GenCamDcc is fixed at T_GenCamMin (no DCC).
T_GEN_CAM_MIN_NS = 100_000_000
T_GEN_CAM_MAX_NS = 1_000_000_000
N_GEN_CAM = 3
LF_INTERVAL_NS = 500_000_000
BIN_NS = 100_000_000
HW_ACK = 'ISOLATED-ATTENUATED-LAB'
HW_DURATION_CAP_S = 600.

DEFAULT_GROUP = {'name': 'gruppo', 'count': 1, 'message': 'cam', 'model': 'etsi_cam',
                 'rate_hz': 10., 'jitter': 0.1, 'size_min': 200, 'size_max': 200,
                 'encoding': 2, 'ac': 'AC_BE', 'station_type': 5, 'speed_mps': 13.9,
                 'btp_port': 0, 'trace_source': 'all', 'mac': ''}
DEFAULT_CONFIG = {
    'seed': 1, 'duration_s': 60., 'queue_limit': 32, 'eifs_after_collision': True,
    'mac_prefix': '02:11:00', 'station_id_base': 1000,
    'origin_lat': 45.0, 'origin_lon': 10.0, 'cam_check_ms': 100,
    'workload': {'kind': 'static', 'target': 'rate', 'steps': [[0., 1.]],
                 'start': .2, 'end': 1., 'ramp_s': 60.},
    'trace_speed': 1., 'trace_loop': True,
    'synthetic_noise_dbfs': -70., 'synthetic_level_spread_db': 10.,
    'hw_collision_policy': 'skip', 'hw_max_late_ms': 50.,
    'log_limit': 200000,
    'groups': [dict(DEFAULT_GROUP, name='veicoli', count=10),
               dict(DEFAULT_GROUP, name='RSU', count=1, model='periodic', rate_hz=1.,
                    station_type=15, speed_mps=0.)],
}


def its_ms(unix_s):
    """TimestampIts: milliseconds since 2004-01-01 including leap seconds."""
    return int(round((unix_s - ITS_EPOCH_UNIX + LEAP_SECONDS_SINCE_2004) * 1000))


def format_mac(mac):
    return ':'.join(f'{b:02x}' for b in mac)


def parse_mac_text(text):
    raw = bytes.fromhex(str(text).replace(':', '').replace('-', ''))
    if len(raw) != 6:
        raise ValueError(f'MAC non valido: {text}')
    return raw


# ---------------------------------------------------------------- encoders --

class BitWriter:
    """Unaligned PER (UPER) bit accumulator for constrained, non-extended values."""
    __slots__ = ('value', 'size')

    def __init__(self):
        self.value = 0
        self.size = 0

    def put(self, value, width):
        if width:
            if not 0 <= value < (1 << width):
                raise ValueError(f'{value} non rappresentabile in {width} bit')
            self.value = (self.value << width) | value
            self.size += width

    def integer(self, value, low, high):
        if not low <= value <= high:
            raise ValueError(f'{value} fuori da {low}..{high}')
        self.put(value - low, (high - low).bit_length())

    def octets(self):
        pad = -self.size % 8
        return (self.value << pad).to_bytes((self.size + pad) // 8, 'big')


def clamp(value, low, high):
    return max(low, min(high, int(round(value))))


def encode_cam(station_id, generation_delta_ms, station_type, lat_1e7, lon_1e7,
               heading_01deg=3601, speed_cms=16383, accel_01=161, curvature=1023,
               yaw_001=32767, altitude_cm=800001, length_01m=46, width_01m=18,
               low_frequency=None):
    """CAM (ItsPduHeader protocolVersion 2): EN 302 637-2 v1.4.1, CDD TS 102 894-2 v1.3.1.

    Only mandatory containers plus an optional low-frequency container; no
    special-vehicle container and no security envelope. ``low_frequency`` is
    a list of path points (dlat, dlon, dalt, delta_time_10ms or None).
    """
    w = BitWriter()
    w.integer(2, 0, 255)                      # protocolVersion
    w.integer(2, 0, 255)                      # messageID: cam
    w.integer(station_id, 0, 4294967295)
    w.integer(generation_delta_ms % 65536, 0, 65535)
    w.put(0, 1)                               # CamParameters extension bit
    w.put(low_frequency is not None, 1)       # lowFrequencyContainer present
    w.put(0, 1)                               # specialVehicleContainer absent
    w.put(0, 1)                               # BasicContainer extension bit
    w.integer(station_type, 0, 255)
    w.integer(lat_1e7, -900000000, 900000001)
    w.integer(lon_1e7, -1800000000, 1800000001)
    w.integer(400, 0, 4095)                   # semiMajorConfidence, cm
    w.integer(300, 0, 4095)                   # semiMinorConfidence, cm
    w.integer(heading_01deg if heading_01deg <= 3600 else 3601, 0, 3601)
    w.integer(altitude_cm, -100000, 800001)
    w.integer(15, 0, 15)                      # altitudeConfidence unavailable
    w.put(0, 1)                               # HighFrequencyContainer extension bit
    if station_type == 15:
        w.put(1, 1)                           # rsuContainerHighFrequency
        w.put(0, 1)                           # extension bit
        w.put(0, 1)                           # protectedCommunicationZonesRSU absent
    else:
        w.put(0, 1)                           # basicVehicleContainerHighFrequency
        w.put(0, 7)                           # seven OPTIONAL fields absent
        w.integer(heading_01deg, 0, 3601)
        w.integer(10, 1, 127)                 # headingConfidence 1 degree
        w.integer(speed_cms, 0, 16383)
        w.integer(5, 1, 127)                  # speedConfidence 5 cm/s
        w.integer(0, 0, 2)                    # driveDirection forward
        w.integer(length_01m, 1, 1023)
        w.integer(0, 0, 4)                    # noTrailerPresent
        w.integer(width_01m, 1, 62)
        w.integer(accel_01, -160, 161)
        w.integer(102, 0, 102)                # accelerationConfidence unavailable
        w.integer(curvature, -1023, 1023)
        w.integer(7, 0, 7)                    # curvatureConfidence unavailable
        w.put(0, 1)
        w.integer(0, 0, 2)                    # curvatureCalculationMode yawRateUsed
        w.integer(yaw_001, -32766, 32767)
        w.integer(8, 0, 8)                    # yawRateConfidence unavailable (not extensible)
    if low_frequency is not None:
        w.put(0, 1)                           # LowFrequencyContainer extension bit
        w.integer(0, 0, 15)                   # vehicleRole default
        w.put(0b00010000, 8)                  # exteriorLights: daytimeRunningLights
        w.integer(len(low_frequency), 0, 40)
        for dlat, dlon, dalt, dtime in low_frequency:
            w.put(dtime is not None, 1)
            w.integer(dlat, -131071, 131072)
            w.integer(dlon, -131071, 131072)
            w.integer(dalt, -12700, 12800)
            if dtime is not None:
                w.put(0, 1)                   # PathDeltaTime extension bit
                w.integer(dtime, 1, 65535)
    return w.octets()


def geonet_shb(mac, station_type, tst_ms, lat_1e7, lon_1e7, speed_cms, heading_01deg,
               traffic_class, payload_length, mobile=True):
    """GeoNetworking (EN 302 636-4-1, version 1) Basic + Common + SHB headers.

    The four SHB media-dependent octets are left zero: no DCC information.
    """
    basic = struct.pack('>BBBB', 0x11, 0, 0x50, 1)  # version 1, NH common, LT 1 s, RHL 1
    common = struct.pack('>BBBBHBB', 2 << 4, 5 << 4, traffic_class & 0x3f,
                         0x80 if mobile else 0, payload_length, 1, 0)
    address = ((station_type & 0x1f) << 58) | int.from_bytes(mac, 'big')
    speed = max(-16384, min(16383, int(speed_cms))) & 0x7fff
    lpv = struct.pack('>QIiiHH', address, tst_ms & 0xffffffff, lat_1e7, lon_1e7,
                      0x8000 | speed, heading_01deg % 3600)
    return basic + common + lpv + b'\x00' * 4


def its_msdu(mac, station_type, tst_ms, lat_1e7, lon_1e7, speed_cms, heading_01deg,
             ac, port, payload):
    btp = struct.pack('>HH', port, 0) + payload
    return LLC_SNAP_GN + geonet_shb(mac, station_type, tst_ms, lat_1e7, lon_1e7, speed_cms,
                                    heading_01deg, AC_TC[ac], len(btp),
                                    mobile=station_type != 15) + btp


def qos_data_mpdu(src, sequence, user_priority, msdu, dst=BROADCAST, bssid=BROADCAST):
    """802.11 QoS Data frame outside a BSS (OCB: wildcard BSSID), with FCS."""
    frame = (struct.pack('<HH', 0x0088, 0) + dst + src + bssid +
             struct.pack('<HH', (sequence & 4095) << 4, user_priority & 7) + msdu)
    if len(frame) + 4 > 4095:
        raise ValueError('PSDU oltre 4095 byte')
    return frame + struct.pack('<I', zlib.crc32(frame))


# ------------------------------------------------------------ PCAP traces --

@dataclasses.dataclass
class TraceFrame:
    time_s: float
    source: bytes
    msdu: bytes


def _mpdu_payload(mpdu, has_fcs):
    """Return (source, msdu) for an unprotected 802.11 data MPDU."""
    if len(mpdu) < 24:
        raise ValueError('MPDU corto')
    fc = int.from_bytes(mpdu[:2], 'little')
    if (fc >> 2) & 3 != 2:
        raise ValueError('non DATA')
    subtype = (fc >> 4) & 15
    if subtype & 4:
        raise ValueError('DATA senza payload')
    if fc & 0x4000:
        raise ValueError('protetto')
    if has_fcs is None:
        has_fcs = len(mpdu) >= 28 and struct.pack('<I', zlib.crc32(mpdu[:-4])) == mpdu[-4:]
    header = 24 + (6 if fc & 0x300 == 0x300 else 0)
    if subtype & 8:
        header += 2 + (4 if fc & 0x8000 else 0)
    end = len(mpdu) - (4 if has_fcs else 0)
    if end <= header:
        raise ValueError('payload vuoto')
    return mpdu[10:16], mpdu[header:end]


def _radiotap(packet):
    if len(packet) < 8:
        raise ValueError('Radiotap corto')
    length = int.from_bytes(packet[2:4], 'little')
    words = [int.from_bytes(packet[4:8], 'little')]
    offset = 8
    while words[-1] & 0x80000000:
        words.append(int.from_bytes(packet[offset:offset + 4], 'little'))
        offset += 4
    fcs = None
    present = words[0]
    if present & 2:
        if present & 1:
            offset = (offset + 7) & ~7
            offset += 8
        fcs = bool(packet[offset] & 0x10)
    return packet[length:], fcs


def _decode_packet(linktype, packet):
    if linktype == 127:
        mpdu, fcs = _radiotap(packet)
        return _mpdu_payload(mpdu, fcs)
    if linktype == 105:
        return _mpdu_payload(packet, None)
    if linktype == 1:
        if len(packet) < 14:
            raise ValueError('Ethernet corto')
        ethertype, start = int.from_bytes(packet[12:14], 'big'), 14
        if ethertype == 0x8100:
            ethertype, start = int.from_bytes(packet[16:18], 'big'), 18
        if ethertype != 0x8947:
            raise ValueError('Ethernet non GeoNetworking')
        return packet[6:12], LLC_SNAP_GN + packet[start:]
    raise ValueError(f'linktype {linktype} non supportato')


def _pcap_records(data):
    magic = data[:4]
    if magic in (b'\xd4\xc3\xb2\xa1', b'\x4d\x3c\xb2\xa1'):
        endian = '<'
    elif magic in (b'\xa1\xb2\xc3\xd4', b'\xa1\xb2\x3c\x4d'):
        endian = '>'
    else:
        raise ValueError('Formato PCAP non riconosciuto')
    scale = 1e-9 if magic in (b'\x4d\x3c\xb2\xa1', b'\xa1\xb2\x3c\x4d') else 1e-6
    linktype = struct.unpack(endian + 'I', data[20:24])[0] & 0x0fffffff
    offset = 24
    while offset + 16 <= len(data):
        sec, frac, incl, _ = struct.unpack(endian + 'IIII', data[offset:offset + 16])
        offset += 16
        if offset + incl > len(data):
            break
        yield linktype, sec + frac * scale, data[offset:offset + incl]
        offset += incl


def _pcapng_records(data):
    offset, endian, interfaces = 0, '<', []
    while offset + 12 <= len(data):
        if data[offset:offset + 4] == b'\x0a\x0d\x0d\x0a':
            endian = '<' if data[offset + 8:offset + 12] == b'\x4d\x3c\x2b\x1a' else '>'
            interfaces = []
        kind, length = struct.unpack(endian + 'II', data[offset:offset + 8])
        if length < 12 or offset + length > len(data):
            break
        body = data[offset + 8:offset + length - 4]
        if kind == 1:
            linktype = struct.unpack(endian + 'H', body[:2])[0]
            resolution, position = 1e-6, 8
            while position + 4 <= len(body):
                code, size = struct.unpack(endian + 'HH', body[position:position + 4])
                if code == 0:
                    break
                if code == 9 and size >= 1:
                    value = body[position + 4]
                    resolution = 2.0 ** -(value & 0x7f) if value & 0x80 else 10.0 ** -value
                position += 4 + (size + 3) // 4 * 4
            interfaces.append((linktype, resolution))
        elif kind == 6 and len(body) >= 20:
            iface, high, low, captured, _ = struct.unpack(endian + 'IIIII', body[:20])
            if iface < len(interfaces):
                linktype, resolution = interfaces[iface]
                yield linktype, ((high << 32) | low) * resolution, body[20:20 + captured]
        offset += length


def read_trace(data, limit=200000):
    """Parse a PCAP/pcapng capture into replayable MSDUs (data frames only)."""
    if data[:4] == b'\x0a\x0d\x0d\x0a':
        records = _pcapng_records(data)
    else:
        records = _pcap_records(data)
    frames, skipped, linktypes = [], collections.Counter(), collections.Counter()
    for linktype, timestamp, packet in records:
        linktypes[linktype] += 1
        try:
            source, msdu = _decode_packet(linktype, packet)
        except (ValueError, IndexError, struct.error) as exc:
            skipped[str(exc)] += 1
            continue
        if len(msdu) > 2304:
            skipped['MSDU oltre 2304 byte'] += 1
            continue
        frames.append(TraceFrame(timestamp, bytes(source), bytes(msdu)))
        if len(frames) >= limit:
            skipped['limite frame raggiunto'] += 1
            break
    if not frames:
        raise ValueError('Nessun frame DATA 802.11 / GeoNetworking riproducibile nel file')
    frames.sort(key=lambda f: f.time_s)
    return frames, {'linktypes': {str(k): v for k, v in linktypes.items()},
                    'skipped': dict(skipped)}


class Trace:
    def __init__(self, data, name='trace.pcap'):
        self.frames, details = read_trace(data)
        self.name = name
        start = self.frames[0].time_s
        self.duration_s = self.frames[-1].time_s - start
        sources = collections.Counter(format_mac(f.source) for f in self.frames)
        self.summary = {'name': name, 'frames': len(self.frames),
                        'duration_s': round(self.duration_s, 6),
                        'sources': dict(sources.most_common(512)),
                        'mean_msdu_bytes': round(sum(len(f.msdu) for f in self.frames) / len(self.frames), 1),
                        **details}

    def select(self, source):
        if source in ('', 'all'):
            return self.frames
        mac = parse_mac_text(source)
        return [f for f in self.frames if f.source == mac]


# ---------------------------------------------------------- configuration --

def _number(value, name, low, high, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f'{name}: valore numerico richiesto')
    if not low <= value <= high:
        raise ValueError(f'{name} fuori intervallo {low}..{high}')
    if integer:
        if int(value) != value:
            raise ValueError(f'{name} deve essere intero')
        return int(value)
    return float(value)


def validate_config(config, trace=None):
    """Return a complete, validated copy of a traffic configuration."""
    if not isinstance(config, dict):
        raise ValueError('Configurazione: oggetto JSON atteso')
    unknown = set(config) - set(DEFAULT_CONFIG)
    if unknown:
        raise ValueError('Campi sconosciuti: ' + ', '.join(sorted(unknown)))
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    merged.update(json.loads(json.dumps(config)))
    out = {}
    out['seed'] = _number(merged['seed'], 'seed', 0, 2**32 - 1, True)
    out['duration_s'] = _number(merged['duration_s'], 'durata', .1, 3600)
    out['queue_limit'] = _number(merged['queue_limit'], 'coda max', 1, 1024, True)
    out['log_limit'] = _number(merged['log_limit'], 'log_limit', 0, 2000000, True)
    out['station_id_base'] = _number(merged['station_id_base'], 'station ID base', 0, 2**32 - 1, True)
    out['origin_lat'] = _number(merged['origin_lat'], 'latitudine', -89, 89)
    out['origin_lon'] = _number(merged['origin_lon'], 'longitudine', -179, 179)
    out['cam_check_ms'] = _number(merged['cam_check_ms'], 'T_CheckCamGen', 10, 100, True)
    out['trace_speed'] = _number(merged['trace_speed'], 'velocità trace', .01, 100)
    out['synthetic_noise_dbfs'] = _number(merged['synthetic_noise_dbfs'], 'rumore sintetico', -120, -20)
    out['synthetic_level_spread_db'] = _number(merged['synthetic_level_spread_db'], 'dispersione livelli', 0, 60)
    out['hw_max_late_ms'] = _number(merged['hw_max_late_ms'], 'ritardo massimo HW', 1, 1000)
    for name in ('eifs_after_collision', 'trace_loop'):
        if not isinstance(merged[name], bool):
            raise ValueError(f'{name} deve essere booleano')
        out[name] = merged[name]
    if merged['hw_collision_policy'] not in ('skip', 'serialize'):
        raise ValueError('hw_collision_policy: skip oppure serialize')
    out['hw_collision_policy'] = merged['hw_collision_policy']
    try:
        prefix = bytes.fromhex(str(merged['mac_prefix']).replace(':', '').replace('-', ''))
    except ValueError:
        prefix = b''
    if len(prefix) != 3 or prefix[0] & 1 or not prefix[0] & 2:
        raise ValueError('Prefisso MAC: 3 byte, unicast e locally administered (es. 02:11:00)')
    out['mac_prefix'] = format_mac(prefix)
    workload = merged['workload']
    if not isinstance(workload, dict) or set(workload) - set(DEFAULT_CONFIG['workload']):
        raise ValueError('workload non valido')
    workload = dict(DEFAULT_CONFIG['workload'], **workload)
    if workload['kind'] not in ('static', 'step', 'ramp'):
        raise ValueError('workload: static, step oppure ramp')
    if workload['target'] not in ('rate', 'stations'):
        raise ValueError('workload target: rate oppure stations')
    top = 10. if workload['target'] == 'rate' else 1.
    steps = workload['steps']
    if not isinstance(steps, list) or not 1 <= len(steps) <= 100:
        raise ValueError('workload a gradini: 1..100 gradini')
    clean_steps = []
    for step in steps:
        if not isinstance(step, (list, tuple)) or len(step) != 2:
            raise ValueError('Gradino: [tempo_s, livello]')
        t = _number(step[0], 'tempo gradino', 0, 3600)
        if clean_steps and t <= clean_steps[-1][0]:
            raise ValueError('Gradini con tempi strettamente crescenti')
        clean_steps.append([t, _number(step[1], 'livello gradino', 0, top)])
    out['workload'] = {'kind': workload['kind'], 'target': workload['target'], 'steps': clean_steps,
                       'start': _number(workload['start'], 'livello iniziale rampa', 0, top),
                       'end': _number(workload['end'], 'livello finale rampa', 0, top),
                       'ramp_s': _number(workload['ramp_s'], 'durata rampa', .1, 3600)}
    groups = merged['groups']
    if not isinstance(groups, list) or not 1 <= len(groups) <= 32:
        raise ValueError('Da 1 a 32 gruppi di stazioni')
    out['groups'] = []
    total = 0
    fixed_macs = set()
    for number, group in enumerate(groups, 1):
        if not isinstance(group, dict) or set(group) - set(DEFAULT_GROUP):
            raise ValueError(f'Gruppo {number}: campi non validi')
        g = dict(DEFAULT_GROUP, **group)
        label = f'Gruppo {number}'
        clean = {'name': str(g['name'])[:40] or f'gruppo{number}',
                 'count': _number(g['count'], f'{label} stazioni', 1, 512, True),
                 'rate_hz': _number(g['rate_hz'], f'{label} frequenza', .01, 100),
                 'jitter': _number(g['jitter'], f'{label} jitter', 0, .99),
                 'size_min': _number(g['size_min'], f'{label} dimensione min', 0, MAX_GENERIC_PAYLOAD, True),
                 'size_max': _number(g['size_max'], f'{label} dimensione max', 0, MAX_GENERIC_PAYLOAD, True),
                 'encoding': _number(g['encoding'], f'{label} PHY', 0, 7, True),
                 'station_type': _number(g['station_type'], f'{label} tipo stazione', 0, 15, True),
                 'speed_mps': _number(g['speed_mps'], f'{label} velocità', 0, 70),
                 'btp_port': _number(g['btp_port'], f'{label} porta BTP', 0, 65535, True)}
        if clean['size_min'] > clean['size_max']:
            raise ValueError(f'{label}: dimensione min > max')
        if clean['station_type'] not in STATION_TYPES:
            raise ValueError(f'{label}: tipo stazione non definito nel CDD')
        if g['message'] not in MESSAGES:
            raise ValueError(f'{label}: messaggio cam, generic o pcap')
        if g['model'] not in MODELS:
            raise ValueError(f'{label}: modello non valido')
        if g['ac'] not in EDCA:
            raise ValueError(f'{label}: access category non valida')
        if g['model'] == 'etsi_cam' and g['message'] != 'cam':
            raise ValueError(f'{label}: il modello etsi_cam richiede messaggi CAM')
        if g['model'] == 'trace' and g['message'] != 'pcap':
            raise ValueError(f'{label}: il modello trace richiede messaggi pcap')
        clean.update(message=g['message'], model=g['model'], ac=g['ac'])
        source = str(g['trace_source'] or 'all').strip().lower()
        if source != 'all':
            source = format_mac(parse_mac_text(source))
        clean['trace_source'] = source
        mac = str(g['mac'] or '').strip()
        if mac:
            raw = parse_mac_text(mac)
            if raw[0] & 1:
                raise ValueError(f'{label}: MAC sorgente multicast')
            if clean['count'] != 1:
                raise ValueError(f'{label}: MAC fisso solo con una stazione')
            if raw in fixed_macs:
                raise ValueError(f'{label}: MAC duplicato')
            fixed_macs.add(raw)
            mac = format_mac(raw)
        clean['mac'] = mac
        if g['message'] == 'pcap':
            if trace is None:
                raise ValueError(f'{label}: caricare prima un file PCAP')
            if not trace.select(source):
                raise ValueError(f'{label}: nessun frame del trace con sorgente {source}')
        total += clean['count']
        out['groups'].append(clean)
    if total > 512:
        raise ValueError('Massimo 512 stazioni virtuali')
    if out['station_id_base'] + total - 1 > 2**32 - 1:
        raise ValueError('Station ID oltre 4294967295')
    derived = {prefix + i.to_bytes(3, 'big') for i in range(total)}
    if derived & fixed_macs:
        raise ValueError('Un MAC fisso coincide con un MAC derivato dal prefisso')
    return out


class Workload:
    def __init__(self, spec, stations):
        self.spec = spec
        self.stations = stations

    def level(self, t_ns):
        spec, t = self.spec, t_ns / 1e9
        if spec['kind'] == 'static':
            return 1.
        if spec['kind'] == 'step':
            value = spec['steps'][0][1]
            for start, level in spec['steps']:
                if t >= start:
                    value = level
            return value
        return spec['start'] + (spec['end'] - spec['start']) * min(1., t / spec['ramp_s'])

    def active(self, t_ns):
        if self.spec['target'] != 'stations':
            return self.stations
        return int(round(self.level(t_ns) * self.stations))


# ---------------------------------------------------------------- stations --

class Vehicle:
    """Simple planar kinematics for synthetic CAM content (not a traffic model)."""

    def __init__(self, rng, speed, origin_lat, origin_lon):
        self.rng = rng
        self.lat0, self.lon0 = origin_lat, origin_lon
        self.x, self.y = rng.uniform(-1000, 1000), rng.uniform(-1000, 1000)
        self.heading = rng.uniform(0, 360)
        self.cruise = speed * rng.uniform(.85, 1.15)
        self.speed = self.cruise
        self.accel = 0.
        self.yaw = 0.
        self.turn_left = 0.
        self.t = 0

    def advance(self, t_ns):
        while self.t < t_ns:
            dt = min(.05, (t_ns - self.t) / 1e9)
            self.t += int(round(dt * 1e9)) or (t_ns - self.t)
            if self.cruise <= 0:
                continue
            noise = self.rng.gauss(0, .6)
            self.accel += (-.5 * self.accel + .3 * (self.cruise - self.speed)) * dt + noise * math.sqrt(dt)
            self.accel = max(-6., min(3., self.accel))
            self.speed = max(0., min(50., self.speed + self.accel * dt))
            if self.turn_left <= 0 and self.rng.random() < .04 * dt:
                self.turn_left = self.rng.uniform(3, 8)
                self.yaw = self.rng.choice((-1, 1)) * self.rng.uniform(5, 15)
            if self.turn_left > 0:
                self.turn_left -= dt
                if self.turn_left <= 0:
                    self.yaw = 0.
            self.heading = (self.heading + self.yaw * dt) % 360
            rad = math.radians(self.heading)
            self.x += self.speed * math.sin(rad) * dt
            self.y += self.speed * math.cos(rad) * dt

    def lat_lon_1e7(self):
        lat = self.lat0 + self.y / 111320.
        lon = self.lon0 + self.x / (111320. * math.cos(math.radians(self.lat0)))
        return int(round(lat * 1e7)), int(round(lon * 1e7))


class Station:
    def __init__(self, index, group_index, group, mac, station_id, seed, config, trace):
        self.idx = index
        self.group_index = group_index
        self.group = group
        self.mac = mac
        self.station_id = station_id
        # Separate streams: the traffic process (timing, mobility, payload) must not
        # depend on channel contention, which drives the MAC stream (backoff, scrambler).
        self.rng = random.Random(seed * 1000003 + index)
        self.mac_rng = random.Random((seed * 1000003 + index) ^ 0x5eed_ed_ca)
        self.model = group['model']
        self.message = group['message']
        self.ac = group['ac']
        aifsn, cwmin, cwmax = EDCA[self.ac]
        self.aifs_ns = SIFS_NS + aifsn * SLOT_NS
        self.cw = cwmin
        self.cwmax = cwmax
        self.encoding = group['encoding']
        self.queue = collections.deque()
        self.backoff = 0
        self.immediate = None
        self.tx_busy = -1
        self.sequence = self.rng.randrange(4096)
        self.vehicle = Vehicle(self.rng, group['speed_mps'], config['origin_lat'], config['origin_lon'])
        self.level_db = -self.rng.uniform(0, config['synthetic_level_spread_db'])
        self.last_cam = None
        self.last_lf = None
        self.t_gen_cam = T_GEN_CAM_MAX_NS
        self.n_gen_cam = 0
        self.path = collections.deque(maxlen=23)
        self.trace_frames = trace.select(group['trace_source']) if trace is not None and self.message == 'pcap' else []
        self.trace_pos = 0
        self.trace_base = 0
        self.stats = collections.Counter()
        self.delay_sum = 0
        self.delay_max = 0
        self.delays = collections.deque(maxlen=2000)


# ----------------------------------------------------------------- frames --

class FrameRecord:
    __slots__ = ('uid', 'station', 'gen_ns', 'psdu', 'encoding', 'airtime_ns', 'seed', 'status',
                 'tx_start_ns', 'tx_end_ns', 'collided', 'hw_status', 'hw_tx_unix', 'hw_late_ms')

    def __init__(self, uid, station, gen_ns, psdu, encoding, seed):
        self.uid = uid
        self.station = station
        self.gen_ns = gen_ns
        self.psdu = psdu
        self.encoding = encoding
        self.airtime_ns = airtime_ns(len(psdu), encoding)
        self.seed = seed
        self.status = 'queued'
        self.tx_start_ns = -1
        self.tx_end_ns = -1
        self.collided = False
        self.hw_status = ''
        self.hw_tx_unix = 0.
        self.hw_late_ms = 0.


SERIES_FIELDS = ('generated', 'scheduled', 'collided', 'dropped', 'busy_ns', 'offered_ns',
                 'transmitted', 'level', 'active')


class Simulation:
    """Single-collision-domain EDCA simulator with integer nanosecond time.

    Broadcast frames: no ACK, no retransmission, CW remains CWmin. A frame
    arriving while the medium has been idle for at least AIFS with a zero
    backoff is sent immediately; otherwise the EDCA backoff procedure applies,
    including post-transmission backoff. Starts within CCA_WINDOW_NS collide.
    """

    def __init__(self, config, trace=None, epoch=None, on_scheduled=None):
        self.cfg = config
        self.epoch = time.time() if epoch is None else epoch
        self.on_scheduled = on_scheduled
        self.trace = trace
        self.stations = []
        prefix = parse_mac_text(config['mac_prefix'] + ':00:00:00')[:3]
        index = 0
        for gi, group in enumerate(config['groups']):
            for _ in range(group['count']):
                mac = parse_mac_text(group['mac']) if group['mac'] else prefix + index.to_bytes(3, 'big')
                self.stations.append(Station(index, gi, group, mac, config['station_id_base'] + index,
                                             config['seed'], config, trace))
                index += 1
        self.workload = Workload(config['workload'], len(self.stations))
        self.heap = []
        for s in self.stations:
            heapq.heappush(self.heap, (self._first_event(s), s.idx))
        self.now = 0
        self.busy_until = 0
        self.idle_start = 0
        self.busy_id = 0
        self.after_collision = False
        self.contenders = set()
        self.counting = set()
        self.log = []
        self.log_truncated = False
        self.uid = 0
        self.totals = collections.Counter()
        self.series = {k: [] for k in SERIES_FIELDS}
        self.last_busy = (0, 0)
        # Hardware mode schedules ahead of the wall clock; reports use this clock.
        self.clock_ns = None

    # -- traffic processes ------------------------------------------------
    def _first_event(self, s):
        if s.model == 'trace':
            if not s.trace_frames:
                return math.inf
            return 0
        if s.model == 'etsi_cam':
            return s.rng.randrange(self.cfg['cam_check_ms'] * 1_000_000)
        return s.rng.randrange(max(1, int(1e9 / s.group['rate_hz'])))

    def _process(self, s, t):
        """Run one step of the station's traffic process; return (msdu, next_t)."""
        level = self.workload.level(t)
        active = s.idx < self.workload.active(t)
        if s.model == 'trace':
            frames = s.trace_frames
            msdu = frames[s.trace_pos].msdu
            s.trace_pos += 1
            speed = self.cfg['trace_speed']
            if s.trace_pos == len(frames):
                if not self.cfg['trace_loop']:
                    return (msdu if active else None), None
                span = frames[-1].time_s - frames[0].time_s
                gap = span / max(1, len(frames) - 1) if len(frames) > 1 else 1.
                s.trace_base += int((span + gap) / speed * 1e9)
                s.trace_pos = 0
            nxt = s.trace_base + int((frames[s.trace_pos].time_s - frames[0].time_s) / speed * 1e9)
            return (msdu if active else None), max(t + 1, nxt)
        if s.model == 'etsi_cam':
            s.vehicle.advance(t)
            nxt = t + self.cfg['cam_check_ms'] * 1_000_000
            if not active or not self._cam_due(s, t):
                return None, nxt
            return self._message(s, t), nxt
        rate = s.group['rate_hz'] * (level if self.workload.spec['target'] == 'rate' else 1.)
        if rate <= 0:
            return None, t + BIN_NS
        period = 1e9 / rate
        if s.model == 'periodic':
            interval = period
        elif s.model == 'jitter':
            j = s.group['jitter']
            interval = period * (1 + s.rng.uniform(-j, j))
        else:
            interval = s.rng.expovariate(rate) * 1e9
        nxt = t + max(1, int(round(interval)))
        return (self._message(s, t) if active else None), nxt

    def _cam_due(self, s, t):
        """EN 302 637-2 generation conditions with T_GenCamDcc = T_GenCamMin."""
        v = s.vehicle
        if s.last_cam is None:
            return True
        last_t, heading, x, y, speed = s.last_cam
        elapsed = t - last_t
        if elapsed >= T_GEN_CAM_MAX_NS:
            return True
        if elapsed < T_GEN_CAM_MIN_NS:
            return False
        turned = abs((v.heading - heading + 180) % 360 - 180) > 4
        moved = math.hypot(v.x - x, v.y - y) > 4
        accelerated = abs(v.speed - speed) > .5
        if s.group['station_type'] != 15 and (turned or moved or accelerated):
            s.t_gen_cam, s.n_gen_cam = elapsed, 0
            return True
        if elapsed >= s.t_gen_cam:
            s.n_gen_cam += 1
            if s.n_gen_cam >= N_GEN_CAM:
                s.t_gen_cam = T_GEN_CAM_MAX_NS
            return True
        return False

    def _message(self, s, t):
        g = s.group
        unix = self.epoch + t / 1e9
        stamp = its_ms(unix)
        v = s.vehicle
        v.advance(t)
        lat, lon = v.lat_lon_1e7()
        speed = int(round(v.speed * 100))
        heading = int(round(v.heading * 10)) % 3600
        if s.message == 'pcap':
            frames = s.trace_frames
            msdu = frames[s.trace_pos % len(frames)].msdu
            s.trace_pos += 1
            return msdu
        if s.message == 'generic':
            size = s.rng.randint(g['size_min'], g['size_max'])
            return its_msdu(s.mac, g['station_type'], stamp, lat, lon, speed, heading,
                            s.ac, g['btp_port'] or BTP_PORT_GENERIC, s.rng.randbytes(size))
        lf = None
        if s.last_lf is None or t - s.last_lf >= LF_INTERVAL_NS:
            s.last_lf = t
            if g['station_type'] != 15:
                lf, previous = [], (lat, lon, t)
                for plat, plon, pt in reversed(s.path):
                    dlat, dlon = plat - previous[0], plon - previous[1]
                    dtime = max(1, min(65535, (previous[2] - pt) // 10_000_000))
                    if max(abs(dlat), abs(dlon)) > 131071:
                        break
                    lf.append((dlat, dlon, 0, dtime))
                    previous = (plat, plon, pt)
        if g['station_type'] != 15:
            s.path.append((lat, lon, t))
        s.last_cam = (t, v.heading, v.x, v.y, v.speed)
        stationary = g['station_type'] == 15 or g['speed_mps'] == 0
        cam = encode_cam(s.station_id, stamp, g['station_type'], lat, lon,
                         heading_01deg=3601 if stationary else heading,
                         speed_cms=0 if stationary else min(16382, speed),
                         accel_01=clamp(v.accel * 10, -160, 160), curvature=0,
                         yaw_001=clamp(v.yaw * 100, -32766, 32766), altitude_cm=12000,
                         low_frequency=lf)
        return its_msdu(s.mac, g['station_type'], stamp, lat, lon, 0 if stationary else speed,
                        heading, s.ac, g['btp_port'] or BTP_PORT_CAM, cam)

    # -- statistics helpers -----------------------------------------------
    def _bin(self, t_ns):
        index = int(t_ns // BIN_NS)
        series = self.series
        while len(series['generated']) <= index:
            start = len(series['generated']) * BIN_NS
            for key in SERIES_FIELDS:
                series[key].append(0)
            series['level'][-1] = self.workload.level(start)
            series['active'][-1] = self.workload.active(start)
        return index

    def _add_busy(self, start, end):
        while start < end:
            index = self._bin(start)
            stop = min(end, (index + 1) * BIN_NS)
            self.series['busy_ns'][index] += stop - start
            start = stop

    # -- EDCA ---------------------------------------------------------------
    def _draw(self, s):
        return s.mac_rng.randint(0, s.cw)

    def _defer(self, s):
        extra = EIFS_EXTRA_NS if (self.cfg['eifs_after_collision'] and self.after_collision
                                  and s.tx_busy != self.busy_id) else 0
        return s.aifs_ns + extra

    def _candidate(self, s):
        if s.immediate is not None:
            return s.immediate
        return self.idle_start + self._defer(s) + s.backoff * SLOT_NS

    def _arrival(self, s, t):
        msdu, nxt = self._process(s, t)
        if nxt is not None and nxt != math.inf:
            heapq.heappush(self.heap, (nxt, s.idx))
        if msdu is None:
            return
        seed = s.mac_rng.randint(1, 127)
        psdu = qos_data_mpdu(s.mac, s.sequence, AC_UP[s.ac], msdu)
        s.sequence = (s.sequence + 1) % 4096
        frame = FrameRecord(self.uid, s.idx, t, psdu, s.encoding, seed)
        self.uid += 1
        if len(self.log) < self.cfg['log_limit']:
            self.log.append(frame)
        else:
            self.log_truncated = True
        index = self._bin(t)
        self.series['generated'][index] += 1
        self.series['offered_ns'][index] += frame.airtime_ns
        self.totals['generated'] += 1
        s.stats['generated'] += 1
        s.stats['bytes'] += len(psdu)
        if len(s.queue) >= self.cfg['queue_limit']:
            frame.status = 'dropped_queue'
            self.totals['dropped_queue'] += 1
            s.stats['dropped_queue'] += 1
            self.series['dropped'][index] += 1
            return
        s.queue.append(frame)
        if len(s.queue) > 1:
            return
        if t < self.busy_until:
            if s.backoff == 0:
                s.backoff = self._draw(s)
        else:
            start = self.idle_start + self._defer(s)
            if s.backoff and t > start and (t - start) // SLOT_NS >= s.backoff:
                s.backoff = 0
            if s.backoff == 0 and t >= start:
                s.immediate = t
        self.contenders.add(s)
        self.counting.add(s)

    def _transmit(self, group, t0):
        end = t0
        frames = []
        for s in group:
            frame = s.queue.popleft()
            frame.tx_start_ns = self._candidate(s)
            frame.tx_end_ns = frame.tx_start_ns + frame.airtime_ns
            end = max(end, frame.tx_end_ns)
            frames.append((s, frame))
        for s in self.counting - set(group):
            if s.immediate is not None:
                s.immediate = None
                s.backoff = self._draw(s)
            else:
                start = self.idle_start + self._defer(s)
                if t0 > start:
                    s.backoff = max(0, s.backoff - (t0 - start) // SLOT_NS)
        self.busy_id += 1
        collided = len(group) > 1
        for s, frame in frames:
            s.immediate = None
            s.backoff = self._draw(s)
            s.tx_busy = self.busy_id
            frame.status = 'scheduled'
            frame.collided = collided
            delay = frame.tx_start_ns - frame.gen_ns
            s.delay_sum += delay
            s.delay_max = max(s.delay_max, delay)
            s.delays.append(delay)
            s.stats['scheduled'] += 1
            s.stats['airtime_ns'] += frame.airtime_ns
            self.totals['scheduled'] += 1
            index = self._bin(frame.tx_start_ns)
            self.series['scheduled'][index] += 1
            if collided:
                s.stats['collided'] += 1
                self.totals['collided'] += 1
                self.series['collided'][index] += 1
            if not s.queue:
                self.contenders.discard(s)
        for s in list(self.counting):
            if s.backoff == 0 and not s.queue and s.immediate is None:
                self.counting.discard(s)
        if collided:
            self.totals['collision_events'] += 1
        self._add_busy(t0, end)
        self.totals['busy_ns'] += end - t0
        self.last_busy = (t0, end)
        self.busy_until = self.idle_start = end
        self.after_collision = collided
        if self.on_scheduled is not None:
            for _, frame in frames:
                self.on_scheduled(frame)

    def advance(self, until_ns):
        """Process all events with time <= until_ns."""
        heap = self.heap
        while True:
            t_arr = heap[0][0] if heap else math.inf
            best = min((self._candidate(s) for s in self.contenders), default=math.inf)
            if t_arr < best + CCA_WINDOW_NS and t_arr <= until_ns:
                _, index = heapq.heappop(heap)
                self._arrival(self.stations[index], t_arr)
                continue
            if best <= until_ns:
                group = [s for s in self.contenders if self._candidate(s) < best + CCA_WINDOW_NS]
                self._transmit(sorted(group, key=lambda s: s.idx), best)
                continue
            break
        self.now = max(self.now, until_ns)
        self._bin(max(0, until_ns - 1))

    def finish(self, end_ns):
        self.advance(end_ns)
        for s in self.stations:
            while s.queue:
                frame = s.queue.popleft()
                frame.status = 'unsent_at_end'
                s.stats['unsent_at_end'] += 1
                self.totals['unsent_at_end'] += 1
        self.contenders.clear()

    # -- reporting ------------------------------------------------------------
    def elapsed_ns(self):
        return max(1, self.now if self.clock_ns is None else min(self.now, self.clock_ns))

    def busy_ns_until(self, t_ns):
        busy = self.totals['busy_ns']
        start, end = self.last_busy
        if end > t_ns:
            busy -= end - max(start, t_ns)
        return max(0, busy)

    def station_rows(self):
        rows = []
        elapsed = self.elapsed_ns() / 1e9
        for s in self.stations:
            st = s.stats
            delays = sorted(s.delays)
            p95 = delays[min(len(delays) - 1, int(.95 * len(delays)))] / 1e6 if delays else None
            rows.append({'index': s.idx, 'group': s.group['name'], 'mac': format_mac(s.mac),
                         'station_id': s.station_id, 'message': s.message, 'model': s.model,
                         'ac': s.ac, 'encoding': s.encoding, 'rate_mbps': MBPS[s.encoding],
                         'generated': st['generated'], 'scheduled': st['scheduled'],
                         'collided': st['collided'], 'dropped_queue': st['dropped_queue'],
                         'unsent_at_end': st['unsent_at_end'], 'queued': len(s.queue),
                         'transmitted': st['transmitted'], 'hw_late': st['hw_late'],
                         'hw_skipped_collision': st['hw_skipped_collision'],
                         'bytes_generated': st['bytes'],
                         'mean_psdu_bytes': round(st['bytes'] / st['generated'], 1) if st['generated'] else None,
                         'generation_rate_hz': round(st['generated'] / elapsed, 3),
                         'airtime_s': round(st['airtime_ns'] / 1e9, 6),
                         'mean_access_delay_ms': round(s.delay_sum / st['scheduled'] / 1e6, 4) if st['scheduled'] else None,
                         'p95_access_delay_ms': None if p95 is None else round(p95, 4),
                         'max_access_delay_ms': round(s.delay_max / 1e6, 4) if st['scheduled'] else None})
        return rows

    def window(self, seconds=1.):
        """Totals over the last complete `seconds` of simulated time."""
        bins = max(1, int(round(seconds * 1e9 / BIN_NS)))
        last = int(self.elapsed_ns() // BIN_NS)
        first = max(0, last - bins)
        span = max(1, last - first) * BIN_NS / 1e9
        out = {}
        for key in ('generated', 'scheduled', 'collided', 'busy_ns', 'offered_ns', 'transmitted'):
            out[key] = sum(self.series[key][first:last]) / span
        return out

    def summary(self):
        elapsed = self.elapsed_ns()
        t = self.totals
        recent = self.window(1.)
        busy = self.busy_ns_until(elapsed)
        return {'epoch_unix': self.epoch, 'simulated_s': elapsed / 1e9, 'stations': len(self.stations),
                'generated': t['generated'], 'scheduled': t['scheduled'], 'collided': t['collided'],
                'collision_events': t['collision_events'], 'dropped_queue': t['dropped_queue'],
                'unsent_at_end': t['unsent_at_end'],
                'queued': sum(len(s.queue) for s in self.stations),
                'generation_rate_hz': t['generated'] / (elapsed / 1e9),
                'generation_rate_hz_1s': recent['generated'],
                'scheduled_rate_hz_1s': recent['scheduled'],
                'offered_load': sum(self.series['offered_ns']) / elapsed,
                'sim_channel_busy_ratio': min(1., busy / elapsed),
                'sim_channel_busy_ratio_1s': min(1., recent['busy_ns'] / 1e9),
                'collision_ratio': t['collided'] / t['scheduled'] if t['scheduled'] else 0.,
                'log_frames': len(self.log), 'log_truncated': self.log_truncated}

    def series_rows(self, max_points=None):
        n = int(math.ceil(self.elapsed_ns() / BIN_NS))
        group = 1 if not max_points or n <= max_points else int(math.ceil(n / max_points))
        rows = []
        for start in range(0, n, group):
            stop = min(n, start + group)
            span = (stop - start) * BIN_NS / 1e9
            pick = lambda key: self.series[key][start:stop]
            rows.append({'t_s': round(start * BIN_NS / 1e9, 3), 'span_s': span,
                         'level': pick('level')[0], 'active_stations': pick('active')[0],
                         'generated': sum(pick('generated')), 'scheduled': sum(pick('scheduled')),
                         'collided': sum(pick('collided')), 'dropped_queue': sum(pick('dropped')),
                         'transmitted': sum(pick('transmitted')),
                         'generation_rate_hz': sum(pick('generated')) / span,
                         'offered_load': sum(pick('offered_ns')) / (span * 1e9),
                         'sim_channel_busy_ratio': min(1., sum(pick('busy_ns')) / (span * 1e9))})
        return rows


# ------------------------------------------------------------------ exports --

def frames_for_pcap(sim, which):
    if which == 'generated':
        items = [(sim.epoch + f.gen_ns / 1e9, f) for f in sim.log]
    elif which == 'scheduled':
        items = [(sim.epoch + f.tx_start_ns / 1e9, f) for f in sim.log if f.status == 'scheduled']
    elif which == 'transmitted':
        items = [(f.hw_tx_unix, f) for f in sim.log if f.hw_status == 'transmitted']
    else:
        raise ValueError('Insieme PCAP: generated, scheduled oppure transmitted')
    items.sort(key=lambda item: item[0])
    return items


def pcap_bytes(sim, phy, which='scheduled', frequency=5860e6):
    """Radiotap PCAP written by the modem's existing Pcap class."""
    with tempfile.TemporaryDirectory() as folder:
        writer = phy.Pcap(Path(folder) / 'traffic.pcap', frequency, SAMPLE_RATE)
        try:
            for timestamp, frame in frames_for_pcap(sim, which):
                writer.write(phy.Frame(frame.psdu, frame.encoding, timestamp, 0., 0.))
        finally:
            writer.close()
        return writer.path.read_bytes()


def _csv(rows, fields):
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=fields, extrasaction='ignore', lineterminator='\n')
    writer.writeheader()
    for row in rows:
        writer.writerow({k: '' if row.get(k) is None else row.get(k) for k in fields})
    return out.getvalue().encode()


STATION_FIELDS = ('index', 'group', 'mac', 'station_id', 'message', 'model', 'ac', 'encoding',
                  'rate_mbps', 'generated', 'scheduled', 'collided', 'dropped_queue', 'unsent_at_end',
                  'queued', 'transmitted', 'hw_late', 'hw_skipped_collision', 'bytes_generated',
                  'mean_psdu_bytes', 'generation_rate_hz', 'airtime_s', 'mean_access_delay_ms',
                  'p95_access_delay_ms', 'max_access_delay_ms')
FRAME_FIELDS = ('uid', 'station', 'mac', 'gen_time_s', 'psdu_bytes', 'encoding', 'rate_mbps', 'ac',
                'status', 'tx_start_s', 'tx_end_s', 'airtime_us', 'access_delay_ms', 'collided',
                'hw_status', 'hw_tx_unix', 'hw_lateness_ms')
SERIES_CSV_FIELDS = ('t_s', 'span_s', 'level', 'active_stations', 'generated', 'scheduled', 'collided',
                     'dropped_queue', 'transmitted', 'generation_rate_hz', 'offered_load',
                     'sim_channel_busy_ratio')


def stations_csv(sim):
    return _csv(sim.station_rows(), STATION_FIELDS)


def frames_csv(sim):
    def rows():
        for f in sim.log:
            s = sim.stations[f.station]
            scheduled = f.tx_start_ns >= 0
            yield {'uid': f.uid, 'station': f.station, 'mac': format_mac(s.mac),
                   'gen_time_s': f'{f.gen_ns / 1e9:.9f}', 'psdu_bytes': len(f.psdu),
                   'encoding': f.encoding, 'rate_mbps': MBPS[f.encoding], 'ac': s.ac, 'status': f.status,
                   'tx_start_s': f'{f.tx_start_ns / 1e9:.9f}' if scheduled else None,
                   'tx_end_s': f'{f.tx_end_ns / 1e9:.9f}' if scheduled else None,
                   'airtime_us': f.airtime_ns / 1000,
                   'access_delay_ms': f'{(f.tx_start_ns - f.gen_ns) / 1e6:.6f}' if scheduled else None,
                   'collided': int(f.collided), 'hw_status': f.hw_status,
                   'hw_tx_unix': f'{f.hw_tx_unix:.6f}' if f.hw_tx_unix else None,
                   'hw_lateness_ms': f'{f.hw_late_ms:.3f}' if f.hw_status in ('transmitted', 'late') else None}
    return _csv(rows(), FRAME_FIELDS)


def series_csv(sim):
    return _csv(sim.series_rows(), SERIES_CSV_FIELDS)


# --------------------------------------------------------- RF measurements --

class OccupancyMeter:
    """Uncalibrated energy detection on complex baseband samples.

    Mean power is computed over 8 us windows. A window is busy when it is
    more than `margin_db` above a floor estimated as the minimum of recent
    per-block 10th percentiles. Any RF energy counts, not only 802.11p.
    """

    def __init__(self, margin_db=10., source='rx'):
        self.margin_db = margin_db
        self.source = source
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        with getattr(self, 'lock', threading.Lock()):
            self.floors = collections.deque(maxlen=50)
            self.recent = collections.deque()
            self.busy = 0
            self.windows = 0
            self.samples = 0
            self.last = None
            self.started = None

    def feed(self, iq, sample_rate, now=None, source=None):
        now = time.monotonic() if now is None else now
        width = max(1, int(round(8e-6 * sample_rate)))
        count = len(iq) // width
        if not count:
            return
        power = np.mean(np.abs(np.asarray(iq[:count * width]).reshape(count, width)) ** 2, axis=1)
        level = 10 * np.log10(np.maximum(power, 1e-20))
        with self.lock:
            if source:
                self.source = source
            self.floors.append(float(np.percentile(level, 10)))
            threshold = min(self.floors) + self.margin_db
            busy = int(np.count_nonzero(level > threshold))
            self.busy += busy
            self.windows += count
            self.samples += len(iq)
            self.started = now if self.started is None else self.started
            self.last = now
            self.threshold = threshold
            self.recent.append((now, busy, count))
            while self.recent and self.recent[0][0] < now - 1:
                self.recent.popleft()

    def snapshot(self, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            if not self.windows:
                return None
            busy = sum(r[1] for r in self.recent)
            total = sum(r[2] for r in self.recent)
            return {'source': self.source, 'occupancy': self.busy / self.windows,
                    'occupancy_1s': busy / total if total else None,
                    'floor_dbfs': min(self.floors), 'threshold_dbfs': self.threshold,
                    'samples': self.samples, 'age_s': now - self.last,
                    'margin_db': self.margin_db}


class Synthesizer:
    """Composite baseband of scheduled frames for display only, never transmitted.

    Waveforms are cached per (PSDU length, encoding) and therefore represent
    the PPDU duration and spectrum, not each frame's exact payload. Collided
    frames are summed, as overlapping signals would be at a receiver.
    """

    def __init__(self, phy, config, stations, seed=0):
        self.phy = phy
        self.cache = collections.OrderedDict()
        self.noise = 10 ** (config['synthetic_noise_dbfs'] / 20)
        self.gains = [10 ** (s.level_db / 20) for s in stations]
        self.rng = np.random.default_rng(seed)

    def waveform(self, length, encoding):
        key = (length, encoding)
        if key not in self.cache:
            body = bytes(max(0, length - 4))
            psdu = body + struct.pack('<I', zlib.crc32(body))
            self.cache[key] = self.phy.encode(psdu, encoding, 93, .15)
            if len(self.cache) > 256:
                self.cache.popitem(last=False)
        self.cache.move_to_end(key)
        return self.cache[key]

    def render(self, frames, start_ns, stop_ns):
        n = int(round((stop_ns - start_ns) * SAMPLE_RATE / 1e9))
        iq = ((self.rng.standard_normal(n) + 1j * self.rng.standard_normal(n)) *
              (self.noise / math.sqrt(2))).astype(np.complex64)
        for frame in frames:
            if frame.tx_end_ns <= start_ns or frame.tx_start_ns >= stop_ns:
                continue
            wave = self.waveform(len(frame.psdu), frame.encoding)
            offset = int(round((frame.tx_start_ns - start_ns) * SAMPLE_RATE / 1e9))
            a, b = max(0, offset), min(n, offset + len(wave))
            if a < b:
                phase = np.exp(2j * np.pi * self.rng.random()) * self.gains[frame.station]
                iq[a:b] += (wave[a - offset:b - offset] * phase).astype(np.complex64)
        return iq


# --------------------------------------------------------------- controller --

class HardwareItem:
    __slots__ = ('frame', 'due_unix', 'psdu', 'encoding', 'seed')

    def __init__(self, frame, due_unix):
        self.frame = frame
        self.due_unix = due_unix
        self.psdu = frame.psdu
        self.encoding = frame.encoding
        self.seed = frame.seed


class TrafficController:
    """Runs one traffic session at a time: realtime, batch or hardware."""

    def __init__(self, phy, monitor_factory, radio_state=None, rx_spectrum=None, rx_waterfall=None,
                 hw_enabled=False, hw_max_duration=30., hw_max_tx_gain=.5, hw_max_frames=20000,
                 frequency=5860e6):
        self.phy = phy
        self.monitor_factory = monitor_factory
        self.radio_state = radio_state or (lambda: {})
        self.rx_spectrum = rx_spectrum
        self.rx_waterfall = rx_waterfall
        self.hw_limits = {'enabled': bool(hw_enabled),
                          'max_duration_s': min(HW_DURATION_CAP_S, float(hw_max_duration)),
                          'max_tx_gain': float(hw_max_tx_gain), 'max_frames': int(hw_max_frames)}
        self.frequency = frequency
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.trace = None
        self.config = validate_config({})
        self.sim = None
        self.mode = None
        self.state = 'idle'
        self.error = ''
        self.thread = None
        self.stop_event = threading.Event()
        self.duration_s = 0.
        self.started_mono = None
        self.monitor = monitor_factory()
        self.synthetic_meter = OccupancyMeter(source='synthetic')
        self.rx_meter = OccupancyMeter(source='rx')
        self.hw_queue = collections.deque()
        self.hw_active = False
        self.hw_deadline = 0.
        self.hw_stats = collections.Counter()
        self.hw_late_sum = 0.
        self.hw_late_max = 0.
        self.run_id = 0

    # -- configuration --------------------------------------------------------
    def configure(self, config):
        with self.lock:
            if self.running():
                raise ValueError('Fermare la sessione di traffico prima di modificarla')
            self.config = validate_config(config, self.trace)

    def load_trace(self, data, name='trace.pcap'):
        trace = Trace(data, name)
        with self.lock:
            if self.running():
                raise ValueError('Fermare la sessione di traffico prima di caricare un trace')
            self.trace = trace
            return trace.summary

    def running(self):
        return self.thread is not None and self.thread.is_alive()

    # -- RX measurement ---------------------------------------------------------
    def measure(self, iq, sample_rate, source='rx'):
        self.rx_meter.feed(iq, sample_rate, source=source)

    def radio_stopped(self):
        with self.cond:
            if self.hw_active:
                self.error = 'Radio fermata: trasmissione hardware interrotta'
                self.stop_event.set()
            self.cond.notify_all()

    # -- hardware gate ------------------------------------------------------------
    def hardware_refusal(self, acknowledge=None, duration=None):
        limits = self.hw_limits
        if not limits['enabled']:
            return 'Trasmissione hardware disabilitata (--traffic-no-hw-tx o modalità demo)'
        radio = self.radio_state()
        if radio.get('demo'):
            return 'Modalità demo: nessuna radio'
        if not radio.get('running') or not radio.get('ready'):
            return 'Avviare prima la radio (scheda Modem) in modalità tx o trx'
        if radio.get('mode') not in ('tx', 'trx'):
            return 'La radio non ha un percorso TX (modalità rx)'
        applied = radio.get('applied', {})
        if applied.get('sample_rate') != SAMPLE_RATE:
            return 'Il generatore richiede 10 MS/s (canale 802.11p da 10 MHz)'
        if applied.get('tx_gain', 1) > limits['max_tx_gain']:
            return f"tx_gain {applied.get('tx_gain')} oltre il limite {limits['max_tx_gain']}"
        if acknowledge is not None and acknowledge != HW_ACK:
            return 'Conferma del setup RF isolato e attenuato mancante'
        if duration is not None and not 0 < duration <= limits['max_duration_s']:
            return f"Durata hardware ammessa: 0..{limits['max_duration_s']} s"
        return ''

    def hw_check(self, args):
        """Re-checked by the modem's TX thread before every burst."""
        if not self.hw_active:
            return 'sessione hardware non attiva'
        if time.time() > self.hw_deadline:
            return 'durata massima raggiunta'
        if getattr(args, 'tx_gain', 1) > self.hw_limits['max_tx_gain']:
            return 'tx_gain oltre il limite'
        if getattr(args, 'sample_rate', 0) != SAMPLE_RATE:
            return 'sample rate diverso da 10 MS/s'
        if self.hw_stats['transmitted'] >= self.hw_limits['max_frames']:
            return 'numero massimo di frame raggiunto'
        return ''

    def next_hw_burst(self, timeout=.05):
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                if self.hw_queue and self.hw_active:
                    wait = self.hw_queue[0].due_unix - time.time()
                    if wait <= .001:
                        item = self.hw_queue.popleft()
                        late = -wait * 1000
                        if late > self.config['hw_max_late_ms']:
                            self._hw_mark(item, 'late', late_ms=late)
                            continue
                        return item
                else:
                    wait = timeout
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.cond.wait(min(remaining, max(.0005, wait)))

    def _hw_mark(self, item, status, late_ms=0., started=0.):
        frame = item.frame
        frame.hw_status = status
        frame.hw_late_ms = late_ms
        frame.hw_tx_unix = started
        self.hw_stats[status] += 1
        if self.sim is not None:
            station = self.sim.stations[frame.station]
            key = {'transmitted': 'transmitted', 'late': 'hw_late',
                   'skipped_collision': 'hw_skipped_collision'}.get(status, 'hw_' + status)
            station.stats[key] += 1

    def hw_transmitted(self, item, started_unix):
        with self.lock:
            late = (started_unix - item.due_unix) * 1000
            self._hw_mark(item, 'transmitted', late_ms=late, started=started_unix)
            self.hw_late_sum += late
            self.hw_late_max = max(self.hw_late_max, late)
            if self.sim is not None:
                rel = int((started_unix - self.sim.epoch) * 1e9)
                self.sim.series['transmitted'][self.sim._bin(max(0, rel))] += 1

    def hw_refused(self, item, reason):
        with self.lock:
            self._hw_mark(item, 'refused')
            self.hw_stats['refusal:' + reason] += 1
            if reason in ('durata massima raggiunta', 'numero massimo di frame raggiunto',
                          'tx_gain oltre il limite', 'sample rate diverso da 10 MS/s'):
                self.error = self.error or f'Trasmissione hardware interrotta: {reason}'
                self.stop_event.set()

    # -- sessions -------------------------------------------------------------------
    def start(self, mode, acknowledge=None, duration=None):
        with self.lock:
            if self.running():
                raise ValueError('Sessione di traffico già in corso')
            if mode not in ('realtime', 'batch', 'hardware'):
                raise ValueError('Modalità: realtime, batch oppure hardware')
            duration = self.config['duration_s'] if duration is None else _number(duration, 'durata', .1, 3600)
            if mode == 'hardware':
                refusal = self.hardware_refusal(acknowledge, duration)
                if refusal:
                    raise ValueError(refusal)
                if self.config['workload']['kind'] != 'static':
                    raise ValueError('In hardware è ammesso solo il carico statico; usare la simulazione offline')
            self.stop_event = threading.Event()
            self.mode = mode
            self.state = 'running'
            self.error = ''
            self.duration_s = duration
            self.run_id += 1
            self.hw_queue.clear()
            self.hw_stats = collections.Counter()
            self.hw_late_sum = self.hw_late_max = 0.
            self.monitor = self.monitor_factory()
            self.synthetic_meter.reset()
            self.started_mono = time.monotonic()
            hook = self._enqueue_hw if mode == 'hardware' else None
            self.sim = Simulation(self.config, self.trace, time.time(), hook)
            if mode == 'hardware':
                self.hw_active = True
                self.hw_deadline = time.time() + duration + .5
            target = self._run_batch if mode == 'batch' else self._run_paced
            self.thread = threading.Thread(target=self._guard, args=(target,), daemon=True,
                                           name=f'traffic-{mode}')
            self.thread.start()

    def _guard(self, target):
        try:
            target()
            with self.lock:
                self.state = 'stopped' if self.stop_event.is_set() else 'completed'
        except Exception as exc:
            with self.lock:
                self.error = str(exc)
                self.state = 'error'
        finally:
            with self.cond:
                if self.hw_active:
                    self.hw_active = False
                    while self.hw_queue:
                        self._hw_mark(self.hw_queue.popleft(), 'not_sent')
                self.cond.notify_all()
                if self.error and self.state != 'error':
                    self.state = 'error'

    def _enqueue_hw(self, frame):
        item = HardwareItem(frame, self.sim.epoch + frame.tx_start_ns / 1e9)
        if frame.collided and self.config['hw_collision_policy'] == 'skip':
            self._hw_mark(item, 'skipped_collision')
            return
        self.hw_queue.append(item)
        self.cond.notify_all()

    def _run_batch(self):
        end = int(self.duration_s * 1e9)
        step = 250_000_000
        t = 0
        while t < end and not self.stop_event.is_set():
            t = min(end, t + step)
            with self.lock:
                self.sim.advance(t)
        with self.lock:
            self.sim.finish(min(t, end))

    def _run_paced(self):
        sim = self.sim
        end = int(self.duration_s * 1e9)
        hardware = self.mode == 'hardware'
        # Hardware needs frames queued before they are due; display does not.
        lookahead = 100_000_000 if hardware else 0
        synth = None if hardware else Synthesizer(self.phy, self.config, sim.stations, self.config['seed'])
        rendered = 0
        pending = collections.deque()
        if synth is not None:
            sim.on_scheduled = pending.append
        start = time.monotonic()
        while not self.stop_event.is_set():
            now = int((time.monotonic() - start) * 1e9)
            if now >= end:
                break
            with self.lock:
                sim.advance(min(end, now + lookahead))
                sim.clock_ns = now
                if hardware:
                    radio = self.radio_state()
                    if not radio.get('running') or not radio.get('ready'):
                        self.error = 'Radio fermata: trasmissione hardware interrotta'
                        break
            if synth is not None:
                if now - rendered > 1_000_000_000:
                    rendered = now - BIN_NS
                while rendered + BIN_NS <= now:
                    window = [f for f in pending if f.tx_start_ns < rendered + BIN_NS]
                    iq = synth.render(window, rendered, rendered + BIN_NS)
                    while pending and pending[0].tx_end_ns <= rendered + BIN_NS:
                        pending.popleft()
                    with self.lock:
                        for i in range(0, len(iq), 65536):
                            self.monitor.feed(iq[i:i + 65536], SAMPLE_RATE, None, False,
                                              time.monotonic(), self.frequency)
                    self.synthetic_meter.feed(iq, SAMPLE_RATE, source='synthetic')
                    rendered += BIN_NS
            self.stop_event.wait(.05)
        with self.lock:
            stopped_at = min(end, int((time.monotonic() - start) * 1e9))
            sim.clock_ns = None
            # Frames already handed to the scheduler beyond the stop time remain scheduled.
            sim.finish(max(sim.now, stopped_at) if stopped_at < end else end)

    def stop(self):
        self.stop_event.set()
        with self.cond:
            self.cond.notify_all()

    def close(self):
        self.stop()
        if self.thread:
            self.thread.join(timeout=10)

    # -- reporting ----------------------------------------------------------------
    def snapshot(self, source='auto'):
        with self.lock:
            sim = self.sim
            summary = sim.summary() if sim else None
            stations = sim.station_rows() if sim else []
            series = sim.series_rows(600) if sim else []
            radio = self.radio_state()
            hw = dict(self.hw_limits)
            hw['refusal'] = self.hardware_refusal()
            hw['active'] = self.hw_active
            hw['acknowledge'] = HW_ACK
            hw['queued'] = len(self.hw_queue)
            counts = dict(self.hw_stats)
            transmitted = counts.get('transmitted', 0)
            hw['counts'] = counts
            hw['mean_lateness_ms'] = self.hw_late_sum / transmitted if transmitted else None
            hw['max_lateness_ms'] = self.hw_late_max if transmitted else None
            measured = self.rx_meter.snapshot()
            if measured is not None and (radio.get('demo') or measured['source'] == 'demo'):
                measured['source'] = 'demo'
            use_rx = source == 'rx' or (source == 'auto' and self.mode == 'hardware')
            spectrum, spectrum_source = None, 'rx' if use_rx else 'synthetic'
            if use_rx and self.rx_spectrum is not None:
                spectrum = self.rx_spectrum()
            elif not use_rx:
                latest = self.monitor.snapshot()['latest']
                spectrum = latest['spectrum'] if latest else None
                if latest is not None:
                    spectrum = dict(spectrum, age_s=latest['age_s'])
            elapsed = (time.monotonic() - self.started_mono) if self.started_mono and self.running() else None
            progress = (summary['simulated_s'] / self.duration_s) if summary and self.duration_s else 0
            return {'mode': self.mode, 'state': self.state, 'running': self.running(),
                    'error': self.error, 'config': self.config, 'duration_s': self.duration_s,
                    'progress': min(1., progress), 'wall_elapsed_s': elapsed,
                    'trace': self.trace.summary if self.trace else None,
                    'summary': summary, 'stations': stations, 'series': series,
                    'hardware': hw, 'radio': {k: radio.get(k) for k in ('running', 'ready', 'demo', 'mode')},
                    'occupancy': {'synthetic': self.synthetic_meter.snapshot() if self.mode == 'realtime' else None,
                                  'measured': measured},
                    'spectrum': spectrum, 'spectrum_source': spectrum_source,
                    'run_id': self.run_id, 'encodings': list(zip(ENCODING_LABELS, MBPS)),
                    'edca': {ac: {'aifsn': v[0], 'cwmin': v[1], 'cwmax': v[2],
                                  'aifs_us': (SIFS_NS + v[0] * SLOT_NS) / 1000} for ac, v in EDCA.items()}}

    def waterfall(self, after=0, source='synthetic'):
        if source == 'rx' and self.rx_waterfall is not None:
            data = self.rx_waterfall(after)
        else:
            with self.lock:
                data = self.monitor.waterfall_snapshot(after)
        data['source'] = source
        return data

    def export(self, kind):
        with self.lock:
            sim = self.sim
            if sim is None:
                raise ValueError('Nessuna sessione da esportare')
            if self.running() and kind.endswith('.pcap'):
                raise ValueError('Fermare la sessione prima di esportare il PCAP')
            if kind in ('generated.pcap', 'scheduled.pcap', 'transmitted.pcap'):
                return pcap_bytes(sim, self.phy, kind.split('.')[0], self.frequency), 'application/vnd.tcpdump.pcap'
            if kind == 'stations.csv':
                return stations_csv(sim), 'text/csv; charset=utf-8'
            if kind == 'frames.csv':
                return frames_csv(sim), 'text/csv; charset=utf-8'
            if kind == 'timeseries.csv':
                return series_csv(sim), 'text/csv; charset=utf-8'
            if kind == 'summary.json':
                body = {'mode': self.mode, 'state': self.state, 'config': self.config,
                        'summary': sim.summary(), 'hardware': dict(self.hw_stats),
                        'measured_occupancy': self.rx_meter.snapshot(),
                        'trace': self.trace.summary if self.trace else None}
                return json.dumps(body, indent=2).encode(), 'application/json'
        raise ValueError('Esportazione sconosciuta')


def run_headless(config_path, out_dir, phy, trace_path=None, duration=None, frequency=5860e6):
    """Offline batch simulation from a JSON configuration; no radio is opened."""
    config = json.loads(Path(config_path).read_text()) if config_path else {}
    trace = Trace(Path(trace_path).read_bytes(), Path(trace_path).name) if trace_path else None
    if duration is not None:
        config['duration_s'] = duration
    config = validate_config(config, trace)
    sim = Simulation(config, trace)
    sim.finish(int(config['duration_s'] * 1e9))
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'summary.json').write_text(json.dumps({'config': config, 'summary': sim.summary()}, indent=2))
    (out / 'stations.csv').write_bytes(stations_csv(sim))
    (out / 'frames.csv').write_bytes(frames_csv(sim))
    (out / 'timeseries.csv').write_bytes(series_csv(sim))
    for which in ('generated', 'scheduled'):
        (out / f'{which}.pcap').write_bytes(pcap_bytes(sim, phy, which, frequency))
    return sim.summary()
