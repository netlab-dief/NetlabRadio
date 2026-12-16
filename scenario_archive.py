"""Explicit, versioned scenario export/import; JSON + little-endian IQ, no pickle.

The writer streams existing RAM buffers. The reader never executes code,
extracts files, regenerates CAMs, or invokes the PHY encoder.
"""
from __future__ import annotations

import hashlib
import json
import math
import struct
import zlib

import numpy as np

import deterministic_tx as dt
import its_traffic as traffic

MAGIC = b'N80211S1'
MAX_METADATA = 64 * 1024**2


def max_archive_bytes(ram_limit=dt.RAM_LIMIT):
    return min(ram_limit, dt.MAX_RAM_MIB * 1024**2) + MAX_METADATA + len(MAGIC) + 4 + 32


MAX_ARCHIVE = max_archive_bytes()
MIME = 'application/octet-stream'


class Archive:
    """A streaming download; creating it does not write a file."""
    def __init__(self, scenario):
        self.scenario = scenario
        g = scenario.template
        manifest = dict(version=1, sample_format='cf32le', sample_rate=dt.RATE,
            scenario_id=scenario.digest, config=g.cfg, epoch=g.epoch,
            total_samples=scenario.total_samples, amplitude=scenario.amplitude,
            frames=[[f.uid, f.station, f.gen_ns, f.psdu.hex(), f.encoding, f.seed, f.status]
                    for f in g.log], drop_bins=g.series['dropped'],
            schedule=[[e.uid, e.offset, len(e.iq)] for e in scenario.entries])
        raw = json.dumps(manifest, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        if len(raw) > MAX_METADATA:
            raise ValueError('Scenario metadata exceeds the archive limit')
        self.header = MAGIC + struct.pack('<I', len(raw)) + raw
        self.size = len(self.header) + sum(e.iq.nbytes for e in scenario.entries) + 32

    def chunks(self):
        checksum = hashlib.sha256(self.header)
        yield self.header
        for e in self.scenario.entries:
            view = memoryview(e.iq.astype('<c8', copy=False)).cast('B')
            checksum.update(view)
            yield view
        yield checksum.digest()


def _integer(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'Invalid scenario {label}')
    return value


def _number(value, low, high, label):
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f'Invalid scenario {label}')
    return value


def _reject_constant(_):
    raise ValueError('Non-finite scenario metadata')


def load(stream, size, *, max_duration=600., max_frames=20000, ram_limit=dt.RAM_LIMIT):
    """Read exactly one bounded archive, leaving the previous scenario untouched."""
    try:
        return _load(stream, size, max_duration, max_frames, ram_limit)
    except (KeyError, TypeError, IndexError, UnicodeError, RecursionError, OverflowError) as exc:
        raise ValueError('Invalid scenario archive metadata') from exc


def _load(stream, size, max_duration, max_frames, ram_limit):
    _integer(size, len(MAGIC) + 4 + 32, max_archive_bytes(ram_limit), 'archive size')
    remaining = size
    checksum = hashlib.sha256()
    def read(count, hashed=True):
        nonlocal remaining
        if count < 0 or count > remaining:
            raise ValueError('Truncated scenario archive')
        data = stream.read(count)
        if len(data) != count:
            raise ValueError('Truncated scenario archive')
        remaining -= count
        if hashed:
            checksum.update(data)
        return data

    if read(len(MAGIC)) != MAGIC:
        raise ValueError('Unsupported scenario archive format or version')
    length = struct.unpack('<I', read(4))[0]
    if not 0 < length <= MAX_METADATA:
        raise ValueError('Scenario metadata exceeds the archive limit')
    manifest = json.loads(read(length), parse_constant=_reject_constant)
    if not isinstance(manifest, dict) or type(manifest.get('version')) is not int or manifest['version'] != 1:
        raise ValueError('Unsupported scenario archive version')
    if manifest.get('sample_format') != 'cf32le' or manifest.get('sample_rate') != dt.RATE:
        raise ValueError('Unsupported scenario IQ format or sample rate')
    # A frozen PCAP scenario already contains every frame and its IQ. It needs
    # no source trace; live generation still requires an uploaded trace.
    config = traffic.validate_config(manifest['config'], frozen_trace=True)
    total = _integer(manifest['total_samples'], dt.RATE // 10,
                     int(max_duration * dt.RATE), 'duration')
    amplitude = _number(manifest['amplitude'], 1e-12, 1., 'amplitude')
    epoch = _number(manifest['epoch'], 0., 1e11, 'content epoch')
    frames, schedule = manifest['frames'], manifest['schedule']
    if not isinstance(frames, list) or not isinstance(schedule, list):
        raise ValueError('Invalid scenario frame list or schedule')
    if len(schedule) > max_frames or len(frames) > config['log_limit']:
        raise ValueError('Scenario exceeds the frame limit')
    bins = math.ceil(total / (dt.RATE / 10))
    drops = manifest['drop_bins']
    if not isinstance(drops, list) or len(drops) != bins:
        raise ValueError('Invalid scenario time series')
    for count in drops:
        _integer(count, 0, len(frames), 'drop count')
    station_count = sum(g['count'] for g in config['groups'])
    psdu_bytes = sum(len(row[3]) // 2 for row in frames
                     if isinstance(row, list) and len(row) == 7 and isinstance(row[3], str))
    parts = dt.ram_breakdown(station_count, total, len(frames), psdu_bytes, 0)
    dt.check_ram_budget(parts, ram_limit)
    gen = traffic.Generator(config, None, epoch)
    gen.heap.clear()
    gen.now = total * 100 - 1
    gen._bin(gen.now)
    planned = set()
    for uid, record in enumerate(frames):
        if not isinstance(record, list) or len(record) != 7:
            raise ValueError('Invalid scenario frame record')
        rid, station, when, hex_psdu, encoding, seed, status = record
        if _integer(rid, 0, len(frames), 'frame UID') != uid:
            raise ValueError('Scenario frame UIDs must be consecutive')
        _integer(station, 0, station_count - 1, 'station')
        _integer(when, 0, total * 100 - 1, 'generation time')
        _integer(encoding, 0, 7, 'encoding')
        _integer(seed, 1, 127, 'scrambler seed')
        if not isinstance(hex_psdu, str) or not 56 <= len(hex_psdu) <= 8190:
            raise ValueError('Invalid scenario PSDU')
        psdu = bytes.fromhex(hex_psdu)
        if not 28 <= len(psdu) <= 4095 or zlib.crc32(psdu[:-4]) != int.from_bytes(psdu[-4:], 'little'):
            raise ValueError('Invalid scenario frame FCS')
        s = gen.stations[station]
        if encoding != s.encoding or status not in ('planned', 'dropped_queue', 'expired', 'not_sent'):
            raise ValueError('Invalid scenario frame encoding or status')
        f = traffic.FrameRecord(uid, station, when, psdu, encoding, seed)
        gen.log.append(f)
        s.stats['generated'] += 1
        s.stats['bytes'] += len(psdu)
        gen.totals['generated'] += 1
        index = gen._bin(when)
        gen.series['generated'][index] += 1
        gen.series['offered_ns'][index] += f.airtime_ns
        if status == 'planned':
            f.status = status
            planned.add(uid)
        else:
            gen.mark(f, status)
    if sum(drops) != sum(gen.totals[k] for k in traffic.DROP_STATUSES):
        raise ValueError('Inconsistent scenario drop counters')
    gen.series['dropped'] = drops
    gen.uid = len(frames)
    leading, trailing = traffic.tx_padding(config)
    entries, seen, previous_end = [], set(), -trailing
    specs, payload_bytes = [], 0
    for item in schedule:
        if not isinstance(item, list) or len(item) != 3:
            raise ValueError('Invalid scenario schedule entry')
        uid, offset, samples = item
        _integer(uid, 0, len(frames) - 1, 'scheduled UID')
        _integer(offset, leading, total, 'preamble offset')
        _integer(samples, 1, total, 'PPDU length')
        f = gen.log[uid]
        if uid not in planned or uid in seen:
            raise ValueError('Scenario schedule does not match planned frames')
        if samples * 100 != f.airtime_ns or offset + samples + trailing > total:
            raise ValueError('Scenario frame exceeds duration or has an invalid IQ length')
        if offset < previous_end + leading + trailing or (offset - leading) * 100 < f.gen_ns:
            raise ValueError('Scenario frames overlap or precede generation')
        if (offset - leading) * 100 - f.gen_ns > int(config['max_wait_ms'] * 1e6):
            raise ValueError('Scenario frame exceeds maximum queue wait')
        seen.add(uid)
        previous_end = offset + samples
        payload_bytes += samples * 8
        specs.append((uid, offset, samples))
    if seen != planned:
        raise ValueError('Scenario schedule is missing planned frames')
    parts['iq'] = payload_bytes
    reserve = dt.check_ram_budget(parts, ram_limit)
    if remaining != payload_bytes + 32:
        raise ValueError('Scenario archive length does not match its schedule')
    for uid, offset, samples in specs:
        iq = np.frombuffer(read(samples * 8), dtype='<c8').astype(np.complex64, copy=False)
        if not np.isfinite(iq).all() or (len(iq) and np.abs(iq).max() > .951):
            raise ValueError('Scenario IQ contains invalid or out-of-range samples')
        iq.flags.writeable = False
        entries.append(dt.Entry(uid, offset, iq))
    if read(32, hashed=False) != checksum.digest():
        raise ValueError('Scenario archive checksum mismatch')
    digest = dt.content_digest(gen, entries, total, amplitude)
    if manifest['scenario_id'] != digest:
        raise ValueError('Scenario identifier mismatch')
    return dt.Scenario(gen, tuple(entries), total, amplitude, reserve, digest)
