"""Sample-indexed 802.11p scenarios, prepared and played entirely in RAM."""
from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import math
import threading
import time

import numpy as np

RATE = 10_000_000
BLOCK = 65_536
RING_BLOCKS = 16
RAM_LIMIT = 512 * 1024**2
MIN_RAM_MIB = 64
MAX_RAM_MIB = 8192
# Covers both record objects, queue/index entries and per-frame overhead.
# PSDU bytes are accounted separately; the immutable payloads may be shared.
RECORD_RESERVE = 4096
STREAM_RESERVE = (RING_BLOCKS + 4) * BLOCK * 8


def ram_limit_bytes(mib):
    if (type(mib) not in (int, float) or not math.isfinite(mib)
            or int(mib) != mib or not MIN_RAM_MIB <= mib <= MAX_RAM_MIB):
        raise ValueError(f'Scenario RAM budget must be an integer in {MIN_RAM_MIB}..{MAX_RAM_MIB} MiB')
    return int(mib) * 1024**2


def ram_breakdown(stations, samples, frames, psdu_bytes, iq_bytes):
    return dict(iq=iq_bytes, records=frames * RECORD_RESERVE + 2 * psdu_bytes,
                buffers=STREAM_RESERVE + stations * 65_536 + math.ceil(samples / (RATE / 10)) * 4096)


def check_ram_budget(parts, limit, extra=0):
    required = sum(parts.values()) + extra
    if required > limit:
        mib = 1024**2
        detail = ', '.join(f'{"IQ" if name == "iq" else name} {value / mib:.1f} MiB' for name, value in parts.items())
        if extra:
            detail += f', preparation workspace {extra / mib:.1f} MiB'
        raise ValueError(f'Scenario exceeds the RAM budget: at least {required / mib:.1f} MiB needed, '
                         f'limit {limit / mib:g} MiB ({detail}). '
                         'Increase Scenario RAM budget or reduce duration/load')
    return required


@dataclasses.dataclass(frozen=True)
class Entry:
    uid: int
    offset: int                 # First preamble sample, not the leading padding.
    iq: np.ndarray


@dataclasses.dataclass(frozen=True)
class Scenario:
    template: object
    entries: tuple
    total_samples: int
    amplitude: float
    ram_bytes: int
    digest: str

    @property
    def duration(self):
        return self.total_samples / RATE

    def new_run(self):
        # The immutable config and input trace need not be duplicated.
        g = self.template
        return copy.deepcopy(g, {id(g.cfg): g.cfg, id(g.trace): g.trace})

    def describe(self):
        g = self.template
        return dict(id=self.digest, duration_s=self.duration, sample_rate=RATE,
                    amplitude=self.amplitude, ram_bytes=self.ram_bytes,
                    planned_frames=len(self.entries), generated=g.totals['generated'],
                    dropped=sum(g.totals[k] for k in ('dropped_queue', 'expired', 'not_sent')),
                    tx_airtime_ratio=sum(len(e.iq) for e in self.entries) / self.total_samples,
                    content_epoch_unix=g.epoch)

    def blocks(self, cancel=None):
        """Render exact-duration IQ lazily; silence costs only one bounded block."""
        index = 0
        for start in range(0, self.total_samples, BLOCK):
            if cancel and cancel.is_set():
                raise InterruptedError('Scenario interrupted')
            end = min(start + BLOCK, self.total_samples)
            out = np.zeros(end - start, np.complex64)
            while index < len(self.entries):
                e = self.entries[index]
                stop = e.offset + len(e.iq)
                if e.offset >= end:
                    break
                lo, hi = max(start, e.offset), min(end, stop)
                if hi > lo:
                    out[lo - start:hi - start] = e.iq[lo - e.offset:hi - e.offset]
                if stop > end:
                    break
                index += 1
            yield out


def prepare(config, trace, duration, amplitude, phy, max_frames, cancel=None,
            epoch=None, ram_limit=RAM_LIMIT):
    import its_traffic as traffic

    cancel = cancel or threading.Event()
    total = math.ceil(duration * RATE)
    if total < 1 or not math.isfinite(amplitude) or not 0 < amplitude <= 1:
        raise ValueError('Invalid duration or amplitude')
    gen = traffic.Generator(copy.deepcopy(config), trace, time.time() if epoch is None else epoch)
    entries, iq_bytes = [], 0
    counted_records, psdu_bytes = 0, 0

    def check(extra=0):
        nonlocal counted_records, psdu_bytes
        if cancel.is_set():
            raise InterruptedError('Preparation cancelled')
        if gen.log_truncated:
            raise ValueError('Scenario exceeds the frame log limit; reduce duration or load')
        # Count each new record once, rather than rescanning the entire log.
        for index in range(counted_records, len(gen.log)):
            psdu_bytes += len(gen.log[index].psdu)
        counted_records = len(gen.log)
        parts = ram_breakdown(len(gen.stations), total, counted_records, psdu_bytes, iq_bytes)
        return check_ram_budget(parts, ram_limit, extra)

    leading, trailing = traffic.tx_padding(config)
    cursor = 0
    while True:
        check()
        nxt = gen.next_event_ns()
        # Advance generation event by event, even while the transmitter is busy.
        # This bounds allocation and preserves queue-full semantics.
        if nxt < total * 100 and nxt <= cursor * 100:
            gen.generate_until(nxt)
            continue
        if cursor >= total:
            break
        gen.generate_until(cursor * 100)
        frame = gen.pop_ready(cursor * 100, int(config['max_wait_ms'] * 1e6))
        if frame is None:
            if nxt >= total * 100:
                break
            cursor = (int(nxt) + 99) // 100
            continue
        size = frame.airtime_ns // 100
        end = cursor + leading + size + trailing
        if end > total:
            gen.mark(frame, 'not_sent')
            cursor = total
            continue
        if len(entries) >= max_frames:
            raise ValueError('Scenario exceeds the maximum number of transmitted frames')
        # Reserve before invoking an encoder with temporary allocations.
        check(extra=size * 8 + 4 * 1024**2)
        iq = np.ascontiguousarray(phy.encode(frame.psdu, frame.encoding, frame.seed, amplitude),
                                  dtype=np.complex64)
        if len(iq) != size:
            raise ValueError('PHY length does not match the sample schedule')
        iq.flags.writeable = False
        entries.append(Entry(frame.uid, cursor + leading, iq))
        iq_bytes += iq.nbytes
        frame.status = 'planned'
        cursor = end
    # Generate all remaining arrivals without permitting extra transmissions.
    while gen.next_event_ns() < total * 100:
        check()
        gen.generate_until(gen.next_event_ns())
    gen.generate_until(total * 100 - 1)
    gen.flush('not_sent')
    used = check()
    digest = content_digest(gen, entries, total, amplitude, cancel)
    return Scenario(gen, tuple(entries), total, amplitude, used, digest)


def content_digest(gen, entries, total, amplitude, cancel=None):
    """Stable identifier shared by preparation and archive verification."""
    config = dict(gen.cfg)
    # Preserve identifiers of archives made before spacing was configurable.
    if config.get('spacing_mode', 'default') == 'default' and config.get('frame_gap_us', 110.) == 110.:
        config.pop('spacing_mode', None)
        config.pop('frame_gap_us', None)
    digest = hashlib.sha256(json.dumps(dict(config=config, epoch=gen.epoch,
        samples=total, amplitude=amplitude, format='cf32-v1', rate=RATE),
        sort_keys=True, separators=(',', ':')).encode())
    for e in entries:
        if cancel is not None and cancel.is_set():
            raise InterruptedError('Preparation cancelled')
        digest.update(f'{e.uid}:{e.offset}:{len(e.iq)};'.encode())
        digest.update(memoryview(e.iq.astype('<c8', copy=False)).cast('B'))
    return digest.hexdigest()
