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
# Conservative reservation for the template AND one run's records/queues/stats.
RECORD_RESERVE = 32_768
STREAM_RESERVE = (RING_BLOCKS + 4) * BLOCK * 8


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
    base = STREAM_RESERVE + len(gen.stations) * 65_536 + math.ceil(duration * 10) * 4096

    def check():
        if cancel.is_set():
            raise InterruptedError('Preparation cancelled')
        used = base + iq_bytes + gen.totals['generated'] * RECORD_RESERVE
        if used > ram_limit:
            raise ValueError('Scenario exceeds the RAM budget (512 MiB by default); reduce duration or load')
        if gen.log_truncated:
            raise ValueError('Scenario exceeds the frame log limit; reduce duration or load')
        return used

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
        end = cursor + 100 + size + 1000
        if end > total:
            gen.mark(frame, 'not_sent')
            cursor = total
            continue
        if len(entries) >= max_frames:
            raise ValueError('Scenario exceeds the maximum number of transmitted frames')
        # Reserve before invoking an encoder with temporary allocations.
        if check() + size * 8 + 4 * 1024**2 > ram_limit:
            raise ValueError('Scenario exceeds the RAM budget; reduce duration or load')
        iq = np.ascontiguousarray(phy.encode(frame.psdu, frame.encoding, frame.seed, amplitude),
                                  dtype=np.complex64)
        if len(iq) != size:
            raise ValueError('PHY length does not match the sample schedule')
        iq.flags.writeable = False
        entries.append(Entry(frame.uid, cursor + 100, iq))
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
    digest = hashlib.sha256(json.dumps(dict(config=gen.cfg, epoch=gen.epoch,
        samples=total, amplitude=amplitude, format='cf32-v1', rate=RATE),
        sort_keys=True, separators=(',', ':')).encode())
    for e in entries:
        if cancel is not None and cancel.is_set():
            raise InterruptedError('Preparation cancelled')
        digest.update(f'{e.uid}:{e.offset}:{len(e.iq)};'.encode())
        digest.update(memoryview(e.iq.astype('<c8', copy=False)).cast('B'))
    return digest.hexdigest()
