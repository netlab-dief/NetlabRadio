#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""IEEE 802.11p traffic generator: virtual ITS stations transmitted by the B200.

Standard library + NumPy. Frames are built here (802.11 QoS Data in OCB mode,
LLC/SNAP, GeoNetworking single-hop broadcast, BTP-B, CAM in UPER); the OFDM
waveform is produced by ieee80211p_native.encode and sent by Radio.transmit,
the existing PHY and UHD path.

Each virtual station runs its own traffic process. A frame is handed to the
radio at the instant it is generated; while the radio is busy, waiting frames
leave in access-category order (AC_VO, AC_VI, AC_BE, AC_BK), then in order of
generation. There is no channel-access simulation: one SDR transmits one
burst at a time. Counters kept apart:
  generated   frames produced by the stations' traffic processes;
  transmitted bursts accepted by UHD and confirmed with BURST_ACK;
  dropped     queue full, waited too long, refused by a safeguard, not sent;
  measured    RF occupancy from energy detection on received IQ samples.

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
DBPS = (24, 36, 48, 72, 96, 144, 192, 216)
MBPS = tuple(d / 8 for d in DBPS)
ENCODING_LABELS = ('BPSK 1/2', 'BPSK 3/4', 'QPSK 1/2', 'QPSK 3/4',
                   '16QAM 1/2', '16QAM 3/4', '64QAM 2/3', '64QAM 3/4')


def airtime_ns(psdu_len, encoding):
    """PPDU duration: 32 us preamble, 8 us SIGNAL, 8 us per DATA symbol."""
    return 40_000 + 8_000 * math.ceil((22 + 8 * psdu_len) / DBPS[encoding])


# Transmission priority among waiting frames (not EDCA: no AIFS or backoff).
AC_RANK = {'AC_VO': 0, 'AC_VI': 1, 'AC_BE': 2, 'AC_BK': 3}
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

DEFAULT_GROUP = {'name': 'group', 'count': 1, 'message': 'cam', 'model': 'etsi_cam',
                 'rate_hz': 10., 'jitter': 0.1, 'size_min': 200, 'size_max': 200,
                 'encoding': 2, 'ac': 'AC_BE', 'station_type': 5, 'speed_mps': 13.9,
                 'btp_port': 0, 'trace_source': 'all', 'mac': ''}
DEFAULT_CONFIG = {
    'seed': 1, 'queue_limit': 32, 'max_wait_ms': 100.,
    'spacing_mode': 'default', 'frame_gap_us': 110.,
    'mac_prefix': '02:11:00', 'station_id_base': 1000,
    'origin_lat': 45.0, 'origin_lon': 10.0, 'cam_check_ms': 100,
    'workload': {'kind': 'static', 'target': 'rate', 'steps': [[0., 1.]],
                 'start': .2, 'end': 1., 'ramp_s': 60.},
    'trace_speed': 1., 'trace_loop': True,
    'log_limit': 200000,
    'groups': [dict(DEFAULT_GROUP, name='vehicles', count=10),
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
        raise ValueError(f'Invalid MAC: {text}')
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
                raise ValueError(f'{value} does not fit in {width} bits')
            self.value = (self.value << width) | value
            self.size += width

    def integer(self, value, low, high):
        if not low <= value <= high:
            raise ValueError(f'{value} outside {low}..{high}')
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
        raise ValueError('PSDU larger than 4095 bytes')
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
        raise ValueError('MPDU too short')
    fc = int.from_bytes(mpdu[:2], 'little')
    if (fc >> 2) & 3 != 2:
        raise ValueError('not a DATA frame')
    subtype = (fc >> 4) & 15
    if subtype & 4:
        raise ValueError('DATA frame without payload')
    if fc & 0x4000:
        raise ValueError('protected frame')
    if has_fcs is None:
        has_fcs = len(mpdu) >= 28 and struct.pack('<I', zlib.crc32(mpdu[:-4])) == mpdu[-4:]
    header = 24 + (6 if fc & 0x300 == 0x300 else 0)
    if subtype & 8:
        header += 2 + (4 if fc & 0x8000 else 0)
    end = len(mpdu) - (4 if has_fcs else 0)
    if end <= header:
        raise ValueError('empty payload')
    return mpdu[10:16], mpdu[header:end]


def _radiotap(packet):
    if len(packet) < 8:
        raise ValueError('Radiotap header too short')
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
            raise ValueError('Ethernet frame too short')
        ethertype, start = int.from_bytes(packet[12:14], 'big'), 14
        if ethertype == 0x8100:
            ethertype, start = int.from_bytes(packet[16:18], 'big'), 18
        if ethertype != 0x8947:
            raise ValueError('Ethernet frame is not GeoNetworking')
        return packet[6:12], LLC_SNAP_GN + packet[start:]
    raise ValueError(f'linktype {linktype} not supported')


def _pcap_records(data):
    magic = data[:4]
    if magic in (b'\xd4\xc3\xb2\xa1', b'\x4d\x3c\xb2\xa1'):
        endian = '<'
    elif magic in (b'\xa1\xb2\xc3\xd4', b'\xa1\xb2\x3c\x4d'):
        endian = '>'
    else:
        raise ValueError('Unrecognized PCAP format')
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
            skipped['MSDU larger than 2304 bytes'] += 1
            continue
        frames.append(TraceFrame(timestamp, bytes(source), bytes(msdu)))
        if len(frames) >= limit:
            skipped['frame limit reached'] += 1
            break
    if not frames:
        raise ValueError('No replayable 802.11 DATA / GeoNetworking frames in the file')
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
        raise ValueError(f'{name}: a numeric value is required')
    if not low <= value <= high:
        raise ValueError(f'{name} outside the range {low}..{high}')
    if integer:
        if int(value) != value:
            raise ValueError(f'{name} must be an integer')
        return int(value)
    return float(value)


def tx_padding(config, sample_rate=10_000_000):
    """Leading/trailing silence; custom gap is rounded up to whole samples."""
    if config.get('spacing_mode', 'default') == 'default':
        return 100, 1000
    return 0, math.ceil(config['frame_gap_us'] * sample_rate / 1e6)


def validate_config(config, trace=None, *, frozen_trace=False):
    """Return a complete, validated copy of a traffic configuration."""
    if not isinstance(config, dict):
        raise ValueError('Configuration: JSON object expected')
    unknown = set(config) - set(DEFAULT_CONFIG)
    if unknown:
        raise ValueError('Unknown fields: ' + ', '.join(sorted(unknown)))
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    merged.update(json.loads(json.dumps(config)))
    out = {}
    out['seed'] = _number(merged['seed'], 'seed', 0, 2**32 - 1, True)
    out['queue_limit'] = _number(merged['queue_limit'], 'queue limit', 1, 1024, True)
    out['log_limit'] = _number(merged['log_limit'], 'log_limit', 0, 2000000, True)
    out['station_id_base'] = _number(merged['station_id_base'], 'station ID base', 0, 2**32 - 1, True)
    out['origin_lat'] = _number(merged['origin_lat'], 'latitude', -89, 89)
    out['origin_lon'] = _number(merged['origin_lon'], 'longitude', -179, 179)
    out['cam_check_ms'] = _number(merged['cam_check_ms'], 'T_CheckCamGen', 10, 100, True)
    out['trace_speed'] = _number(merged['trace_speed'], 'trace speed', .01, 100)
    if merged['spacing_mode'] not in ('default', 'custom'):
        raise ValueError('spacing_mode must be default or custom')
    out['spacing_mode'] = merged['spacing_mode']
    out['frame_gap_us'] = _number(merged['frame_gap_us'], 'frame gap (us)', 0, 1000000)
    out['max_wait_ms'] = _number(merged['max_wait_ms'], 'maximum queue wait', 1, 10000)
    if not isinstance(merged['trace_loop'], bool):
        raise ValueError('trace_loop must be a boolean')
    out['trace_loop'] = merged['trace_loop']
    try:
        prefix = bytes.fromhex(str(merged['mac_prefix']).replace(':', '').replace('-', ''))
    except ValueError:
        prefix = b''
    if len(prefix) != 3 or prefix[0] & 1 or not prefix[0] & 2:
        raise ValueError('MAC prefix: 3 bytes, unicast and locally administered (e.g. 02:11:00)')
    out['mac_prefix'] = format_mac(prefix)
    workload = merged['workload']
    if not isinstance(workload, dict) or set(workload) - set(DEFAULT_CONFIG['workload']):
        raise ValueError('invalid workload')
    workload = dict(DEFAULT_CONFIG['workload'], **workload)
    if workload['kind'] not in ('static', 'step', 'ramp'):
        raise ValueError('workload: static, step or ramp')
    if workload['target'] not in ('rate', 'stations'):
        raise ValueError('workload target: rate or stations')
    top = 10. if workload['target'] == 'rate' else 1.
    steps = workload['steps']
    if not isinstance(steps, list) or not 1 <= len(steps) <= 100:
        raise ValueError('step workload: 1..100 steps')
    clean_steps = []
    for step in steps:
        if not isinstance(step, (list, tuple)) or len(step) != 2:
            raise ValueError('Step: [time_s, level]')
        t = _number(step[0], 'step time', 0, 3600)
        if clean_steps and t <= clean_steps[-1][0]:
            raise ValueError('Step times must be strictly increasing')
        clean_steps.append([t, _number(step[1], 'step level', 0, top)])
    out['workload'] = {'kind': workload['kind'], 'target': workload['target'], 'steps': clean_steps,
                       'start': _number(workload['start'], 'ramp start level', 0, top),
                       'end': _number(workload['end'], 'ramp end level', 0, top),
                       'ramp_s': _number(workload['ramp_s'], 'ramp duration', .1, 3600)}
    groups = merged['groups']
    if not isinstance(groups, list) or not 1 <= len(groups) <= 32:
        raise ValueError('From 1 to 32 station groups')
    out['groups'] = []
    total = 0
    fixed_macs = set()
    for number, group in enumerate(groups, 1):
        if not isinstance(group, dict) or set(group) - set(DEFAULT_GROUP):
            raise ValueError(f'Group {number}: invalid fields')
        g = dict(DEFAULT_GROUP, **group)
        label = f'Group {number}'
        clean = {'name': str(g['name'])[:40] or f'group{number}',
                 'count': _number(g['count'], f'{label} stations', 1, 512, True),
                 'rate_hz': _number(g['rate_hz'], f'{label} rate', .01, 100),
                 'jitter': _number(g['jitter'], f'{label} jitter', 0, .99),
                 'size_min': _number(g['size_min'], f'{label} min size', 0, MAX_GENERIC_PAYLOAD, True),
                 'size_max': _number(g['size_max'], f'{label} max size', 0, MAX_GENERIC_PAYLOAD, True),
                 'encoding': _number(g['encoding'], f'{label} PHY', 0, 7, True),
                 'station_type': _number(g['station_type'], f'{label} station type', 0, 15, True),
                 'speed_mps': _number(g['speed_mps'], f'{label} speed', 0, 70),
                 'btp_port': _number(g['btp_port'], f'{label} BTP port', 0, 65535, True)}
        if clean['size_min'] > clean['size_max']:
            raise ValueError(f'{label}: min size > max size')
        if clean['station_type'] not in STATION_TYPES:
            raise ValueError(f'{label}: station type not defined in the CDD')
        if g['message'] not in MESSAGES:
            raise ValueError(f'{label}: message must be cam, generic or pcap')
        if g['model'] not in MODELS:
            raise ValueError(f'{label}: invalid model')
        if g['ac'] not in AC_RANK:
            raise ValueError(f'{label}: invalid access category')
        if g['model'] == 'etsi_cam' and g['message'] != 'cam':
            raise ValueError(f'{label}: the etsi_cam model requires CAM messages')
        if g['model'] == 'trace' and g['message'] != 'pcap':
            raise ValueError(f'{label}: the trace model requires pcap messages')
        clean.update(message=g['message'], model=g['model'], ac=g['ac'])
        source = str(g['trace_source'] or 'all').strip().lower()
        if source != 'all':
            source = format_mac(parse_mac_text(source))
        clean['trace_source'] = source
        mac = str(g['mac'] or '').strip()
        if mac:
            raw = parse_mac_text(mac)
            if raw[0] & 1:
                raise ValueError(f'{label}: multicast source MAC')
            if clean['count'] != 1:
                raise ValueError(f'{label}: a fixed MAC requires a single station')
            if raw in fixed_macs:
                raise ValueError(f'{label}: duplicate MAC')
            fixed_macs.add(raw)
            mac = format_mac(raw)
        clean['mac'] = mac
        if g['message'] == 'pcap' and not frozen_trace:
            if trace is None:
                raise ValueError(f'{label}: upload a PCAP file first')
            if not trace.select(source):
                raise ValueError(f'{label}: no trace frames from source {source}')
        total += clean['count']
        out['groups'].append(clean)
    if total > 512:
        raise ValueError('At most 512 virtual stations')
    if out['station_id_base'] + total - 1 > 2**32 - 1:
        raise ValueError('Station ID above 4294967295')
    derived = {prefix + i.to_bytes(3, 'big') for i in range(total)}
    if derived & fixed_macs:
        raise ValueError('A fixed MAC collides with a MAC derived from the prefix')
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
        # Separate streams: the traffic process (timing, mobility, payload) does
        # not depend on how frames leave the radio; the PHY stream picks seeds.
        self.rng = random.Random(seed * 1000003 + index)
        self.phy_rng = random.Random((seed * 1000003 + index) ^ 0x5eed_ed_ca)
        self.model = group['model']
        self.message = group['message']
        self.ac = group['ac']
        self.encoding = group['encoding']
        self.queue = collections.deque()
        self.sequence = self.rng.randrange(4096)
        self.vehicle = Vehicle(self.rng, group['speed_mps'], config['origin_lat'], config['origin_lon'])
        self.last_cam = None
        self.last_lf = None
        self.t_gen_cam = T_GEN_CAM_MAX_NS
        self.n_gen_cam = 0
        self.path = collections.deque(maxlen=23)
        self.trace_frames = trace.select(group['trace_source']) if trace is not None and self.message == 'pcap' else []
        self.trace_pos = 0
        self.trace_base = 0
        self.stats = collections.Counter()
        self.delay_sum = 0.
        self.delay_max = 0.
        self.delays = collections.deque(maxlen=2000)


# ----------------------------------------------------------------- frames --

class FrameRecord:
    __slots__ = ('uid', 'station', 'gen_ns', 'psdu', 'encoding', 'airtime_ns', 'seed', 'status',
                 'tx_unix', 'delay_ms')

    def __init__(self, uid, station, gen_ns, psdu, encoding, seed):
        self.uid = uid
        self.station = station
        self.gen_ns = gen_ns
        self.psdu = psdu
        self.encoding = encoding
        self.airtime_ns = airtime_ns(len(psdu), encoding)
        self.seed = seed
        self.status = 'queued'
        self.tx_unix = 0.
        self.delay_ms = None


SERIES_FIELDS = ('generated', 'transmitted', 'dropped', 'offered_ns', 'airtime_ns',
                 'level', 'active', 'rx_busy', 'rx_windows')
DROP_STATUSES = ('dropped_queue', 'expired', 'refused', 'not_sent')


class Generator:
    """Virtual stations' traffic processes and the transmit queue of one radio.

    Time is in integer nanoseconds since the session start (host monotonic
    clock); `epoch` maps it to Unix time for ITS timestamps and exports.
    """

    def __init__(self, config, trace=None, epoch=None):
        self.cfg = config
        self.epoch = time.time() if epoch is None else epoch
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
            first = self._first_event(s)
            if first != math.inf:
                heapq.heappush(self.heap, (first, s.idx))
        self.ready = []
        self.now = 0
        self.log = []
        self.log_truncated = False
        self.uid = 0
        self.totals = collections.Counter()
        self.series = {k: [] for k in SERIES_FIELDS}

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

    # -- bookkeeping ---------------------------------------------------------
    def _bin(self, t_ns):
        index = int(max(0, t_ns) // BIN_NS)
        series = self.series
        while len(series['generated']) <= index:
            start = len(series['generated']) * BIN_NS
            for key in SERIES_FIELDS:
                series[key].append(0)
            series['level'][-1] = self.workload.level(start)
            series['active'][-1] = self.workload.active(start)
        return index

    def _generate(self, s, t):
        msdu, nxt = self._process(s, t)
        if nxt is not None and nxt != math.inf:
            heapq.heappush(self.heap, (nxt, s.idx))
        if msdu is None:
            return
        psdu = qos_data_mpdu(s.mac, s.sequence, AC_UP[s.ac], msdu)
        s.sequence = (s.sequence + 1) % 4096
        frame = FrameRecord(self.uid, s.idx, t, psdu, s.encoding, s.phy_rng.randint(1, 127))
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
            self.mark(frame, 'dropped_queue')
            return
        s.queue.append(frame)
        heapq.heappush(self.ready, (AC_RANK[s.ac], t, frame.uid, frame))

    def generate_until(self, t_ns):
        """Run every traffic process up to t_ns (inclusive)."""
        heap = self.heap
        while heap and heap[0][0] <= t_ns:
            t, index = heapq.heappop(heap)
            self._generate(self.stations[index], t)
        self.now = max(self.now, t_ns)
        self._bin(self.now - 1)

    def next_event_ns(self):
        return self.heap[0][0] if self.heap else math.inf

    def pop_ready(self, now_ns, max_wait_ns):
        """Highest-priority waiting frame; frames older than max_wait are expired."""
        while self.ready:
            frame = heapq.heappop(self.ready)[3]
            head = self.stations[frame.station].queue.popleft()
            assert head is frame
            if now_ns - frame.gen_ns > max_wait_ns:
                self.mark(frame, 'expired')
                continue
            return frame
        return None

    def mark(self, frame, status, tx_unix=0., tx_offset_ns=None):
        s = self.stations[frame.station]
        frame.status = status
        s.stats[status] += 1
        self.totals[status] += 1
        if status == 'transmitted':
            frame.tx_unix = tx_unix
            offset = int((tx_unix - self.epoch) * 1e9) if tx_offset_ns is None else tx_offset_ns
            delay = (offset - frame.gen_ns) / 1e6
            frame.delay_ms = delay
            s.delay_sum += delay
            s.delay_max = max(s.delay_max, delay)
            s.delays.append(delay)
            s.stats['airtime_ns'] += frame.airtime_ns
            self.totals['airtime_ns'] += frame.airtime_ns
            self.totals['delay_sum'] += delay
            self.totals['delay_max'] = max(self.totals['delay_max'], delay)
            index = self._bin(offset)
            self.series['transmitted'][index] += 1
            self.series['airtime_ns'][index] += frame.airtime_ns
        else:
            self.series['dropped'][self._bin(max(frame.gen_ns, self.now - 1))] += 1

    def flush(self, status='not_sent'):
        while self.ready:
            frame = heapq.heappop(self.ready)[3]
            self.stations[frame.station].queue.popleft()
            self.mark(frame, status)

    def record_rx(self, t_ns, busy, windows):
        index = self._bin(t_ns)
        self.series['rx_busy'][index] += busy
        self.series['rx_windows'][index] += windows

    # -- reporting ------------------------------------------------------------
    def elapsed_ns(self):
        return max(1, self.now)

    def station_rows(self):
        rows = []
        elapsed = self.elapsed_ns() / 1e9
        for s in self.stations:
            st = s.stats
            delays = sorted(s.delays)
            p95 = delays[min(len(delays) - 1, int(.95 * len(delays)))] if delays else None
            sent = st['transmitted']
            rows.append({'index': s.idx, 'group': s.group['name'], 'mac': format_mac(s.mac),
                         'station_id': s.station_id, 'message': s.message, 'model': s.model,
                         'ac': s.ac, 'encoding': s.encoding, 'rate_mbps': MBPS[s.encoding],
                         'generated': st['generated'], 'transmitted': sent,
                         'dropped_queue': st['dropped_queue'], 'expired': st['expired'],
                         'refused': st['refused'], 'not_sent': st['not_sent'], 'queued': len(s.queue),
                         'bytes_generated': st['bytes'],
                         'mean_psdu_bytes': round(st['bytes'] / st['generated'], 1) if st['generated'] else None,
                         'generation_rate_hz': round(st['generated'] / elapsed, 3),
                         'transmission_rate_hz': round(sent / elapsed, 3),
                         'airtime_s': round(st['airtime_ns'] / 1e9, 6),
                         'mean_delay_ms': round(s.delay_sum / sent, 3) if sent else None,
                         'p95_delay_ms': None if p95 is None else round(p95, 3),
                         'max_delay_ms': round(s.delay_max, 3) if sent else None})
        return rows

    def window(self, seconds=1.):
        """Rates over the last complete `seconds` of the session."""
        bins = max(1, int(round(seconds * 1e9 / BIN_NS)))
        last = int(self.elapsed_ns() // BIN_NS)
        first = max(0, last - bins)
        span = max(1, last - first) * BIN_NS / 1e9
        pick = lambda key: sum(self.series[key][first:last])
        windows = pick('rx_windows')
        return {'generated': pick('generated') / span, 'transmitted': pick('transmitted') / span,
                'dropped': pick('dropped') / span, 'airtime': pick('airtime_ns') / (span * 1e9),
                'rx_occupancy': pick('rx_busy') / windows if windows else None}

    def summary(self):
        elapsed = self.elapsed_ns()
        t = self.totals
        recent = self.window(1.)
        sent = t['transmitted']
        return {'epoch_unix': self.epoch, 'elapsed_s': elapsed / 1e9, 'stations': len(self.stations),
                'generated': t['generated'], 'transmitted': sent,
                'dropped_queue': t['dropped_queue'], 'expired': t['expired'], 'refused': t['refused'],
                'not_sent': t['not_sent'], 'dropped': sum(t[k] for k in DROP_STATUSES),
                'queued': len(self.ready),
                'generation_rate_hz': t['generated'] / (elapsed / 1e9),
                'generation_rate_hz_1s': recent['generated'],
                'transmission_rate_hz': sent / (elapsed / 1e9),
                'transmission_rate_hz_1s': recent['transmitted'],
                'tx_airtime_ratio': min(1., t['airtime_ns'] / elapsed),
                'tx_airtime_ratio_1s': min(1., recent['airtime']),
                'offered_load': sum(self.series['offered_ns']) / elapsed,
                'rx_occupancy_1s': recent['rx_occupancy'],
                'mean_delay_ms': t['delay_sum'] / sent if sent else None,
                'max_delay_ms': t['delay_max'] if sent else None,
                'log_frames': len(self.log), 'log_truncated': self.log_truncated}

    def series_rows(self, max_points=None):
        n = int(math.ceil(self.elapsed_ns() / BIN_NS))
        group = 1 if not max_points or n <= max_points else int(math.ceil(n / max_points))
        rows = []
        for start in range(0, n, group):
            stop = min(n, start + group)
            span = (stop - start) * BIN_NS / 1e9
            pick = lambda key: self.series[key][start:stop]
            windows = sum(pick('rx_windows'))
            rows.append({'t_s': round(start * BIN_NS / 1e9, 3), 'span_s': span,
                         'level': pick('level')[0], 'active_stations': pick('active')[0],
                         'generated': sum(pick('generated')), 'transmitted': sum(pick('transmitted')),
                         'dropped': sum(pick('dropped')),
                         'generation_rate_hz': sum(pick('generated')) / span,
                         'transmission_rate_hz': sum(pick('transmitted')) / span,
                         'tx_airtime_ratio': min(1., sum(pick('airtime_ns')) / (span * 1e9)),
                         'offered_load': sum(pick('offered_ns')) / (span * 1e9),
                         'rx_occupancy': sum(pick('rx_busy')) / windows if windows else None})
        return rows


# ------------------------------------------------------------------ exports --

def frames_for_pcap(gen, which):
    if which == 'generated':
        items = [(gen.epoch + f.gen_ns / 1e9, f) for f in gen.log]
    elif which == 'transmitted':
        items = [(f.tx_unix, f) for f in gen.log if f.status == 'transmitted']
    else:
        raise ValueError('PCAP set: generated or transmitted')
    items.sort(key=lambda item: item[0])
    return items


def pcap_bytes(gen, phy, which='transmitted', frequency=5860e6):
    """Radiotap PCAP written by the modem's existing Pcap class."""
    with tempfile.TemporaryDirectory() as folder:
        writer = phy.Pcap(Path(folder) / 'traffic.pcap', frequency, SAMPLE_RATE)
        try:
            for timestamp, frame in frames_for_pcap(gen, which):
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
                  'rate_mbps', 'generated', 'transmitted', 'dropped_queue', 'expired', 'refused',
                  'not_sent', 'queued', 'bytes_generated', 'mean_psdu_bytes', 'generation_rate_hz',
                  'transmission_rate_hz', 'airtime_s', 'mean_delay_ms', 'p95_delay_ms', 'max_delay_ms')
FRAME_FIELDS = ('uid', 'station', 'mac', 'ac', 'gen_time_s', 'gen_unix', 'psdu_bytes', 'encoding',
                'rate_mbps', 'airtime_us', 'status', 'tx_unix', 'delay_ms')
SERIES_CSV_FIELDS = ('t_s', 'span_s', 'level', 'active_stations', 'generated', 'transmitted', 'dropped',
                     'generation_rate_hz', 'transmission_rate_hz', 'tx_airtime_ratio', 'offered_load',
                     'rx_occupancy')


def stations_csv(gen):
    return _csv(gen.station_rows(), STATION_FIELDS)


def frames_csv(gen):
    def rows():
        for f in gen.log:
            s = gen.stations[f.station]
            sent = f.status == 'transmitted'
            yield {'uid': f.uid, 'station': f.station, 'mac': format_mac(s.mac), 'ac': s.ac,
                   'gen_time_s': f'{f.gen_ns / 1e9:.9f}', 'gen_unix': f'{gen.epoch + f.gen_ns / 1e9:.6f}',
                   'psdu_bytes': len(f.psdu), 'encoding': f.encoding, 'rate_mbps': MBPS[f.encoding],
                   'airtime_us': f.airtime_ns / 1000, 'status': f.status,
                   'tx_unix': f'{f.tx_unix:.6f}' if sent else None,
                   'delay_ms': f'{f.delay_ms:.3f}' if sent else None}
    return _csv(rows(), FRAME_FIELDS)


def series_csv(gen):
    return _csv(gen.series_rows(), SERIES_CSV_FIELDS)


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

    def totals(self):
        with self.lock:
            return self.busy, self.windows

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


# --------------------------------------------------------------- controller --

class TrafficController:
    """One transmission session at a time, fed to the modem's TX thread."""

    def __init__(self, phy, radio_state=None, rx_spectrum=None, rx_waterfall=None, enabled=True,
                 max_duration=30., max_tx_gain=.9, max_frames=20000, frequency=5860e6, ram_mib=512):
        import deterministic_tx as dt
        dt.ram_limit_bytes(ram_mib)
        self.phy = phy
        self.radio_state = radio_state or (lambda: {})
        self.rx_spectrum = rx_spectrum
        self.rx_waterfall = rx_waterfall
        self.limits = {'enabled': bool(enabled),
                       'max_duration_s': min(HW_DURATION_CAP_S, float(max_duration)),
                       'max_tx_gain': float(max_tx_gain), 'max_frames': int(max_frames),
                       'ram_mib': int(ram_mib)}
        self.frequency = frequency
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.trace = None
        self.config = validate_config({})
        self.gen = None
        self.state = 'idle'
        self.error = ''
        self.thread = None
        self.stop_event = threading.Event()
        self.duration_s = 0.
        self.started_mono = None
        self.deadline = 0.
        self.active = False
        self.rx_meter = OccupancyMeter(source='rx')
        self.rx_mark = (0, 0)
        self.live_inflight = 0
        self.run_id = 0
        self.scenario = None
        self.scenario_imported = False
        self.mode = 'live'
        self.scenario_pending = False
        self.scenario_claimed = False
        self.scheduled_unix = None
        self.scheduled_mono = None
        self.run_valid = None
        self.run_progress = 0.
        self.run_radio = None

    # -- configuration --------------------------------------------------------
    def configure(self, config):
        with self.lock:
            if self.running():
                raise ValueError('Stop the generator before changing it')
            self.config = validate_config(config, self.trace)
            self.scenario = None
            self.scenario_imported = False

    def load_trace(self, data, name='trace.pcap'):
        trace = Trace(data, name)
        with self.lock:
            if self.running():
                raise ValueError('Stop the generator before uploading a trace')
            self.trace = trace
            self.scenario = None
            self.scenario_imported = False
            return trace.summary

    def running(self):
        return self.active or self.live_inflight > 0 or (self.thread is not None and self.thread.is_alive())

    def set_ram_budget(self, mib):
        import deterministic_tx as dt
        dt.ram_limit_bytes(mib)
        with self.lock:
            if self.running():
                raise ValueError('Stop the generator before changing its RAM budget')
            self.limits['ram_mib'] = int(mib)

    def scenario_file_limit(self):
        import deterministic_tx as dt
        import scenario_archive
        with self.lock:
            return scenario_archive.max_archive_bytes(dt.ram_limit_bytes(self.limits['ram_mib']))

    def scenario_archive(self):
        import scenario_archive
        with self.lock:
            if self.running():
                raise ValueError('Stop the generator before saving a scenario')
            if self.scenario is None:
                raise ValueError('Prepare or load a scenario first')
            return scenario_archive.Archive(self.scenario)

    def load_scenario(self, stream, size):
        import scenario_archive
        import deterministic_tx as dt
        with self.cond:
            if self.running():
                raise ValueError('Stop the generator before loading a scenario')
            # Decode into a separate object: a bad/truncated file cannot replace
            # the previously prepared scenario. Nothing is armed by importing.
            loaded = scenario_archive.load(stream, size,
                max_duration=self.limits['max_duration_s'], max_frames=self.limits['max_frames'],
                ram_limit=dt.ram_limit_bytes(self.limits['ram_mib']))
            self.scenario = loaded
            self.scenario_imported = True
            self.config = loaded.template.cfg
            self.trace = None
            self.gen = None
            self.mode = 'deterministic'
            self.duration_s = loaded.duration
            self.error = ''
            self.state = 'ready'
            self.scheduled_unix = self.scheduled_mono = None
            self.run_valid = None
            self.run_progress = 0.
            self.run_radio = None
            self.stop_event = threading.Event()
            self.cond.notify_all()
            return loaded.describe()

    def prepare(self, duration, amplitude=None):
        import deterministic_tx as dt
        with self.cond:
            if self.running() or self.active:
                raise ValueError('Stop the generator before preparing a scenario')
            duration = _number(duration, 'duration', .1, self.limits['max_duration_s'])
            applied = self.radio_state().get('applied', {})
            amplitude = float(applied.get('amplitude', .15) if amplitude is None else amplitude)
            if not math.isfinite(amplitude) or not 0 < amplitude <= 1:
                raise ValueError('Amplitude must be in (0, 1]')
            validate_config(self.config, self.trace)
            self.scenario = None
            self.scenario_imported = False
            self.gen = None
            self.error = ''
            self.scheduled_unix = self.scheduled_mono = None
            self.run_valid = None
            self.run_radio = None
            self.mode = 'deterministic'
            self.state = 'preparing'
            self.duration_s = duration
            self.stop_event = threading.Event()
            config, trace = self.config, self.trace
            def build():
                try:
                    scenario = dt.prepare(config, trace, duration, amplitude, self.phy,
                                          self.limits['max_frames'], self.stop_event,
                                          ram_limit=dt.ram_limit_bytes(self.limits['ram_mib']))
                    with self.cond:
                        if self.stop_event.is_set():
                            self.state = 'stopped'
                        else:
                            self.scenario = scenario
                            self.state = 'ready'
                except InterruptedError:
                    with self.cond:
                        self.state = 'stopped'
                except Exception as exc:
                    with self.cond:
                        self.error = str(exc)
                        self.state = 'error'
            self.thread = threading.Thread(target=build, daemon=True, name='scenario-prepare')
            self.thread.start()

    def next_scenario(self):
        with self.cond:
            if self.active and self.scenario_pending:
                self.scenario_pending = False
                self.scenario_claimed = True
                return self.scenario
        return None

    def scenario_scheduled(self, unix, mono):
        with self.cond:
            self.scheduled_unix = unix
            self.scheduled_mono = mono
            self.state = 'scheduled'

    def finish_scenario(self, error=None):
        with self.cond:
            if not self.active:
                return
            self.run_valid = error is None
            self.run_progress = (min(1., max(0., time.monotonic() - self.scheduled_mono) / self.duration_s)
                                 if self.scheduled_mono is not None else 0.)
            if error is None:
                self.run_progress = 1.
                frames = {f.uid: f for f in self.gen.log}
                for e in self.scenario.entries:
                    # Export content-relative time; actual hardware start is
                    # recorded separately and must not rewrite CAM timestamps.
                    self.gen.mark(frames[e.uid], 'transmitted', self.gen.epoch + e.offset / SAMPLE_RATE,
                                  tx_offset_ns=e.offset * 100)
                self.state = 'completed'
            else:
                for f in self.gen.log:
                    if f.status == 'planned':
                        self.gen.mark(f, 'not_sent')
                self.error = str(error)
                self.state = 'stopped' if isinstance(error, InterruptedError) else 'error'
            self.active = False
            self.scenario_pending = False
            self.cond.notify_all()

    def _watch_scenario(self):
        while True:
            with self.cond:
                if not self.active:
                    return
                radio = self.radio_state()
                if not radio.get('running') or not radio.get('ready'):
                    self.stop_event.set()
                if self.stop_event.is_set() and not self.scenario_claimed:
                    self.finish_scenario(InterruptedError('Scenario stopped before transmission'))
                    return
                if self.scheduled_mono is not None:
                    now = time.monotonic() - self.scheduled_mono
                    if now >= 0:
                        self.state = 'running'
                        self.run_progress = min(1., now / self.duration_s)
                        self._sample_rx(min(int(now * 1e9), int(self.duration_s * 1e9) - 1))
                self.cond.wait(.02)

    # -- RX measurement ---------------------------------------------------------
    def measure(self, iq, sample_rate, source='rx'):
        self.rx_meter.feed(iq, sample_rate, source=source)

    def radio_stopped(self):
        with self.cond:
            if self.active:
                self.error = 'Radio stopped: generator interrupted'
                self.stop_event.set()
            self.cond.notify_all()

    # -- safeguards -------------------------------------------------------------
    def refusal(self, acknowledge=None, duration=None):
        limits = self.limits
        if not limits['enabled']:
            return 'Generator disabled (--traffic-no-hw-tx or demo mode)'
        radio = self.radio_state()
        if radio.get('demo'):
            return 'Demo mode: no radio'
        if not radio.get('running') or not radio.get('ready'):
            return 'Start the radio first (SDR Modem mode) in tx or trx mode'
        if radio.get('mode') not in ('tx', 'trx'):
            return 'The radio has no TX path (rx mode)'
        applied = radio.get('applied', {})
        if applied.get('sample_rate') != SAMPLE_RATE:
            return 'The generator requires 10 MS/s (10 MHz 802.11p channel)'
        if applied.get('tx_gain', 1) > limits['max_tx_gain']:
            return f"tx_gain {applied.get('tx_gain')} above the limit {limits['max_tx_gain']}"
        if acknowledge is not None and acknowledge != HW_ACK:
            return 'Confirmation of an isolated, attenuated RF setup is missing'
        if duration is not None and not 0 < duration <= limits['max_duration_s']:
            return f"Allowed duration: 0..{limits['max_duration_s']} s"
        return ''

    def check(self, args):
        """Re-checked by the modem's TX thread before every burst."""
        if not self.active:
            return 'generator not active'
        if time.monotonic() > self.deadline:
            return 'maximum duration reached'
        if getattr(args, 'tx_gain', 1) > self.limits['max_tx_gain']:
            return 'tx_gain above the limit'
        if getattr(args, 'sample_rate', 0) != SAMPLE_RATE:
            return 'sample rate is not 10 MS/s'
        if self.gen.totals['transmitted'] >= self.limits['max_frames']:
            return 'maximum number of frames reached'
        return ''

    # -- TX thread interface ------------------------------------------------------
    def _now_ns(self):
        return int((time.monotonic() - self.started_mono) * 1e9)

    def next_burst(self, timeout=.05):
        """Next frame to send, as soon as it is generated (blocks up to timeout)."""
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                wait = timeout
                if self.active and self.mode == 'live':
                    now = min(self._now_ns(), int(self.duration_s * 1e9))
                    self.gen.generate_until(now)
                    frame = self.gen.pop_ready(now, int(self.config['max_wait_ms'] * 1e6))
                    if frame is not None:
                        self.live_inflight += 1
                        return frame
                    wait = (self.gen.next_event_ns() - now) / 1e9
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.cond.wait(min(remaining, max(.0002, wait)))

    def transmitted(self, frame, started_unix):
        with self.lock:
            self.gen.mark(frame, 'transmitted', started_unix)
            self.live_inflight -= 1

    def refused(self, frame, reason):
        with self.lock:
            self.gen.mark(frame, 'refused')
            self.live_inflight -= 1
            if reason != 'generator not active':
                self.error = self.error or f'Generator interrupted: {reason}'
                self.stop_event.set()

    # -- sessions -------------------------------------------------------------------
    def start(self, acknowledge=None, duration=None, mode='live'):
        with self.lock:
            if self.running():
                raise ValueError('Generator already running')
            if mode not in ('live', 'deterministic'):
                raise ValueError('Unknown transmission mode')
            if mode == 'deterministic':
                if self.scenario is None:
                    raise ValueError('Prepare a scenario first')
                import deterministic_tx as dt
                dt.check_ram_budget({'scenario': self.scenario.ram_bytes}, dt.ram_limit_bytes(self.limits['ram_mib']))
                if duration is not None:
                    requested = _number(duration, 'duration', .1, HW_DURATION_CAP_S)
                    if math.ceil(requested * SAMPLE_RATE) != self.scenario.total_samples:
                        raise ValueError('Duration changed: prepare the scenario again')
                duration = self.scenario.duration
            if duration is None:
                raise ValueError('Duration required')
            duration = _number(duration, 'durata', .1, HW_DURATION_CAP_S)
            refusal = self.refusal(acknowledge if acknowledge is not None else '', duration)
            if refusal:
                raise ValueError(refusal)
            if mode == 'deterministic':
                radio = self.radio_state()
                if radio.get('settings_pending'):
                    raise ValueError('Wait until pending radio settings have been applied')
                applied = radio.get('applied', {})
                if not self.scenario_imported and applied.get('amplitude', .15) != self.scenario.amplitude:
                    raise ValueError('Amplitude changed: prepare the scenario again')
                self.stop_event = threading.Event()
                self.mode = mode
                self.state = 'arming'
                self.error = ''
                self.duration_s = duration
                self.run_id += 1
                self.gen = None
                self.gen = self.scenario.new_run()
                self.started_mono = time.monotonic()
                self.deadline = self.started_mono + duration + 3.
                self.scheduled_unix = self.scheduled_mono = None
                self.run_valid = None
                self.run_progress = 0.
                self.run_radio = dict(applied, amplitude=self.scenario.amplitude)
                self.rx_mark = self.rx_meter.totals()
                self.scenario_pending = True
                self.scenario_claimed = False
                self.active = True
                self.thread = threading.Thread(target=self._watch_scenario, daemon=True, name='scenario-session')
                self.thread.start()
                return
            validate_config(self.config, self.trace)
            self.mode = 'live'
            self.scheduled_unix = self.scheduled_mono = None
            self.run_radio = None
            self.run_valid = None
            self.stop_event = threading.Event()
            self.state = 'running'
            self.error = ''
            self.duration_s = duration
            self.run_id += 1
            self.gen = Generator(self.config, self.trace, time.time())
            self.started_mono = time.monotonic()
            self.deadline = self.started_mono + duration + .5
            self.rx_mark = self.rx_meter.totals()
            self.active = True
            self.thread = threading.Thread(target=self._run, daemon=True, name='traffic-generator')
            self.thread.start()

    def _sample_rx(self, now):
        busy, windows = self.rx_meter.totals()
        if windows > self.rx_mark[1]:
            self.gen.record_rx(now, busy - self.rx_mark[0], windows - self.rx_mark[1])
        self.rx_mark = (busy, windows)

    def _run(self):
        end = int(self.duration_s * 1e9)
        try:
            while not self.stop_event.is_set():
                now = self._now_ns()
                with self.cond:
                    self.gen.generate_until(min(now, end))
                    self._sample_rx(min(now, end - 1))
                    radio = self.radio_state()
                    if not radio.get('running') or not radio.get('ready'):
                        self.error = self.error or 'Radio stopped: generator interrupted'
                        break
                    self.cond.notify_all()
                if now >= end:
                    break
                self.stop_event.wait(.02)
        except Exception as exc:
            with self.lock:
                self.error = str(exc)
        finally:
            with self.cond:
                self.active = False
                self.gen.flush('not_sent')
                self.cond.notify_all()
                self.state = 'error' if self.error else 'stopped' if self.stop_event.is_set() else 'completed'

    def stop(self):
        self.stop_event.set()
        with self.cond:
            self.cond.notify_all()

    def close(self):
        self.stop()
        if self.thread:
            self.thread.join(timeout=10)

    # -- reporting ----------------------------------------------------------------
    def snapshot(self):
        with self.lock:
            gen = self.gen
            radio = self.radio_state()
            limits = dict(self.limits, refusal=self.refusal(), acknowledge=HW_ACK, active=self.active)
            measured = self.rx_meter.snapshot()
            if measured is not None and (radio.get('demo') or measured['source'] == 'demo'):
                measured['source'] = 'demo'
            summary = gen.summary() if gen else None
            if summary is not None and self.mode == 'deterministic':
                summary['pending_confirmation'] = len(self.scenario.entries) if self.active and self.scenario else 0
            return {'state': self.state, 'running': self.running(), 'error': self.error,
                    'mode': self.mode, 'scenario': self.scenario.describe() if self.scenario else None,
                    'scenario_imported': self.scenario_imported,
                    'run_valid': self.run_valid, 'scheduled_unix': self.scheduled_unix,
                    'run_radio': self.run_radio,
                    'config': self.config, 'duration_s': self.duration_s,
                    'progress': (self.run_progress
                                 if self.mode == 'deterministic' and self.scheduled_mono is not None
                                 else min(1., summary['elapsed_s'] / self.duration_s)
                                 if summary and self.duration_s and self.mode == 'live' else 0),
                    'trace': self.trace.summary if self.trace else None,
                    'summary': summary, 'stations': gen.station_rows() if gen else [],
                    'series': gen.series_rows(600) if gen else [],
                    'limits': limits, 'radio': {k: radio.get(k) for k in ('running', 'ready', 'demo', 'mode')},
                    'measured': measured,
                    'spectrum': self.rx_spectrum() if self.rx_spectrum is not None else None,
                    'run_id': self.run_id, 'encodings': list(zip(ENCODING_LABELS, MBPS)),
                    'ac_order': list(AC_RANK)}

    def waterfall(self, after=0):
        if self.rx_waterfall is None:
            return {'epoch': 0, 'latest_seq': 0, 'center_hz': None, 'sample_rate_hz': None,
                    'offset_db': -160., 'step_db': .5, 'rows': []}
        return self.rx_waterfall(after)

    def export(self, kind):
        with self.lock:
            gen = self.gen
            if gen is None:
                raise ValueError('No session to export')
            if self.running() and kind.endswith('.pcap'):
                raise ValueError('Stop the generator before exporting the PCAP')
            if kind in ('generated.pcap', 'transmitted.pcap'):
                return pcap_bytes(gen, self.phy, kind.split('.')[0], self.frequency), 'application/vnd.tcpdump.pcap'
            if kind == 'stations.csv':
                return stations_csv(gen), 'text/csv; charset=utf-8'
            if kind == 'frames.csv':
                return frames_csv(gen), 'text/csv; charset=utf-8'
            if kind == 'timeseries.csv':
                return series_csv(gen), 'text/csv; charset=utf-8'
            if kind == 'summary.json':
                body = {'state': self.state, 'duration_s': self.duration_s, 'config': self.config,
                        'mode': self.mode, 'scenario': self.scenario.describe() if self.scenario else None,
                        'scenario_imported': self.scenario_imported,
                        'run_valid': self.run_valid, 'scheduled_unix': self.scheduled_unix,
                        'run_radio': self.run_radio,
                        'schedule': [{'uid': e.uid, 'preamble_sample': e.offset,
                                      'samples': len(e.iq)} for e in self.scenario.entries]
                                    if self.mode == 'deterministic' and self.scenario else None,
                        'summary': gen.summary(), 'measured_occupancy': self.rx_meter.snapshot(),
                        'trace': self.trace.summary if self.trace else None}
                return json.dumps(body, indent=2).encode(), 'application/json'
        raise ValueError('Unknown export')
