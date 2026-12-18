#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Experimental standalone legacy OFDM modem: Python + NumPy + libuhd.

No GNU Radio imports. Derived protocol tables and coding conventions from
bastibl/gr-ieee802-11 (Copyright Bastian Bloessl, GPL-3.0-or-later).
UDP input is an MSDU; UDP output is the received MPDU without FCS, matching
the supplied flowgraph. Run --self-test before using --mode trx.
"""
from __future__ import annotations

import argparse
import ctypes as C
import ctypes.util
import contextlib
import dataclasses
import functools
import logging
import math
import os
from pathlib import Path
import queue
import signal
import socket
import struct
import sys
import threading
import time
import zlib

try:
    import numpy as np
except ImportError:
    raise SystemExit("NumPy is required: python3 -m pip install numpy")

LOG = logging.getLogger("80211p")
RATES = [  # bits/subcarrier, data bits/symbol, SIGNAL field, puncturing
    (1, 24, 13, (1, 1)), (1, 36, 15, (1, 1, 1, 0, 0, 1)),
    (2, 48, 5, (1, 1)), (2, 72, 7, (1, 1, 1, 0, 0, 1)),
    (4, 96, 9, (1, 1)), (4, 144, 11, (1, 1, 1, 0, 0, 1)),
    (6, 192, 1, (1, 1, 1, 0)), (6, 216, 3, (1, 1, 1, 0, 0, 1)),
]
DATA_K = np.array([k for k in range(-26, 27) if k not in (-21, -7, 0, 7, 21)])
DATA = DATA_K % 64
PILOT_K = np.array([-21, -7, 7, 21])
PILOT = PILOT_K % 64
ACTIVE = np.r_[np.arange(-26, 0), np.arange(1, 27)] % 64
LONG_SHIFTED = np.array([
    0,0,0,0,0,0,1,1,-1,-1,1,1,-1,1,-1,1,1,1,1,1,1,-1,-1,1,1,-1,
    1,-1,1,1,1,1,0,1,-1,-1,1,1,-1,1,-1,1,-1,-1,-1,-1,-1,1,1,-1,
    -1,1,-1,1,-1,1,1,1,1,0,0,0,0,0], dtype=np.complex128)
LONG_F = np.fft.ifftshift(LONG_SHIFTED)
LONG_T = np.fft.ifft(LONG_F) * (64 / np.sqrt(52))
SHORT_F = np.zeros(64, dtype=np.complex128)
SHORT_F[np.array([-24,-20,-16,-12,-8,-4,4,8,12,16,20,24]) % 64] = (
    np.array([1,-1,1,-1,-1,1,-1,-1,1,1,1,1]) * (1+1j) * np.sqrt(13/6))
SHORT_T = np.fft.ifft(SHORT_F) * (64 / np.sqrt(52))
PREAMBLE = np.r_[np.tile(SHORT_T[:16], 10), LONG_T[-32:], LONG_T, LONG_T]


@functools.lru_cache(maxsize=128)
def scrambler_sequence(seed):
    """One 127-bit period of the x^7 + x^4 + 1 scrambler output for an initial state."""
    out = np.empty(127, dtype=np.uint8)
    state = seed & 127
    for i in range(127):
        feedback = ((state >> 6) ^ (state >> 3)) & 1
        out[i] = feedback
        state = ((state << 1) & 126) | feedback
    out.flags.writeable = False
    return out


def scramble(bits, seed):
    # The scrambler sequence does not depend on the data: XOR with its period.
    bits = np.asarray(bits)
    return bits.astype(np.uint8) ^ np.resize(scrambler_sequence(int(seed) & 127), len(bits))


POLARITY = 1 - 2 * scramble(np.zeros(127, dtype=np.uint8), 127).astype(np.int8)
PARITY = np.array([i.bit_count() & 1 for i in range(128)], dtype=np.uint8)
STATES = np.arange(64)
PRED0 = STATES >> 1
PRED1 = PRED0 + 32
INPUT = STATES & 1
REG0 = (PRED0 << 1) | INPUT
REG1 = (PRED1 << 1) | INPUT
EXPECT0 = np.stack([PARITY[REG0 & 0o155], PARITY[REG0 & 0o117]], axis=1)
EXPECT1 = np.stack([PARITY[REG1 & 0o155], PARITY[REG1 & 0o117]], axis=1)


def convolutional(bits):
    # Rate-1/2, K=7 encoder. The register holds bit i at weight 1 and bit i-k at
    # weight 2**k; each output is the parity of the register under a mask.
    n = len(bits)
    padded = np.r_[np.zeros(6, dtype=np.uint8), np.asarray(bits).astype(np.uint8) & 1]
    out = np.zeros((n, 2), dtype=np.uint8)
    for column, mask in enumerate((0o155, 0o117)):
        for k in range(7):
            if mask >> k & 1:
                out[:, column] ^= padded[6 - k:6 - k + n]
    return out.ravel()


def viterbi(soft, final_zero=False):
    """Max-log decoder; positive soft values favour bit 1, zero is erasure."""
    pairs = np.asarray(soft, dtype=np.float64).reshape(-1, 2)
    metrics = np.full(64, -1e30)
    metrics[0] = 0
    history = np.empty((len(pairs), 64), dtype=np.bool_)
    e0, e1 = 2.0 * EXPECT0 - 1.0, 2.0 * EXPECT1 - 1.0
    for i, pair in enumerate(pairs):
        a = metrics[PRED0] + e0 @ pair
        b = metrics[PRED1] + e1 @ pair
        choose = b > a
        history[i] = choose
        metrics = np.where(choose, b, a)
        metrics -= metrics.max()
    state = 0 if final_zero else int(np.argmax(metrics))
    out = np.empty(len(pairs), dtype=np.uint8)
    for i in range(len(pairs)-1, -1, -1):
        out[i] = state & 1
        state = (state >> 1) | (32 if history[i, state] else 0)
    return out


@functools.lru_cache(maxsize=4)
def interleaver(bpsc):
    n = 48 * bpsc
    k = np.arange(n)
    i = (n // 16) * (k % 16) + k // 16
    s = max(bpsc // 2, 1)
    return s * (i // s) + (i + n - (16 * i) // n) % s


def constellation(bpsc):
    bits = ((np.arange(1 << bpsc)[:, None] >> np.arange(bpsc)) & 1)
    if bpsc == 1:
        points = (2 * bits[:, 0] - 1).astype(complex)
    else:
        half = bpsc // 2
        levels = {1: np.array([-1, 1]), 2: np.array([-3, 3, -1, 1]),
                  3: np.array([-7, 7, -1, 1, -5, 5, -3, 3])}[half]
        axis_index = np.arange(1 << bpsc)
        points = (levels[axis_index & ((1 << half)-1)] +
                  1j * levels[axis_index >> half]) / np.sqrt({2:2, 4:10, 6:42}[bpsc])
    return points, bits


CONST = {b: constellation(b) for b in (1, 2, 4, 6)}


# Optional acceleration. The NumPy decoder remains available without Numba.
ACCELERATED = False
try:
    from numba import njit

    @njit(cache=True, nogil=True)
    def _fast_viterbi(soft, final_zero):
        n = len(soft)//2
        metrics = np.full(64,-1e30)
        metrics[0] = 0.
        history = np.empty((n,64),np.uint8)
        for i in range(n):
            next_metrics = np.empty(64)
            best = -1e30
            for state in range(64):
                p0 = state>>1
                p1 = p0+32
                reg0 = (p0<<1)|(state&1)
                reg1 = (p1<<1)|(state&1)
                a = metrics[p0] + (2.*PARITY[reg0&0o155]-1.)*soft[2*i] + (2.*PARITY[reg0&0o117]-1.)*soft[2*i+1]
                b = metrics[p1] + (2.*PARITY[reg1&0o155]-1.)*soft[2*i] + (2.*PARITY[reg1&0o117]-1.)*soft[2*i+1]
                history[i,state] = 1 if b>a else 0
                next_metrics[state] = max(a,b)
                best = max(best,next_metrics[state])
            metrics = next_metrics-best
        state = 0 if final_zero else np.argmax(metrics)
        out = np.empty(n,np.uint8)
        for i in range(n-1,-1,-1):
            out[i] = state&1
            state = (state>>1)|(32 if history[i,state] else 0)
        return out

    _numpy_viterbi = viterbi

    def viterbi(soft, final_zero=False):
        return _fast_viterbi(np.asarray(soft,dtype=np.float64).ravel(),final_zero)

    ACCELERATED = True
except ImportError:
    pass


def demap(symbols, bpsc, weights=None):
    points, labels = CONST[bpsc]
    dist = abs(np.asarray(symbols).reshape(-1, 1) - points[None, :]) ** 2
    out = np.stack([dist[:, labels[:, b] == 0].min(axis=1) -
                    dist[:, labels[:, b] == 1].min(axis=1) for b in range(bpsc)], axis=1)
    if weights is not None:
        out *= np.asarray(weights).reshape(-1, 1)
    return out.ravel()


def coded_symbols(bits, encoding):
    bpsc, _, _, pattern = RATES[encoding]
    encoded = convolutional(bits)
    coded = encoded[np.resize(np.array(pattern, bool), len(encoded))]
    rows = coded.reshape(-1, 48 * bpsc)
    inter = np.empty_like(rows)
    inter[:, interleaver(bpsc)] = rows
    groups = inter.reshape(-1, 48, bpsc)
    indexes = (groups * (1 << np.arange(bpsc))).sum(axis=2)
    return CONST[bpsc][0][indexes]


def ofdm(data, first_pilot):
    bins = np.zeros((len(data), 64), dtype=complex)
    bins[:, DATA] = data
    p = POLARITY[(np.arange(len(data)) + first_pilot) % 127]
    bins[:, PILOT] = p[:, None] * np.array([1, 1, 1, -1])
    symbols = np.fft.ifft(bins, axis=1) * (64 / np.sqrt(52))
    return np.c_[symbols[:, -16:], symbols].ravel()


def encode(psdu, encoding=3, seed=93, amplitude=0.15):
    if not 4 <= len(psdu) <= 4095:
        raise ValueError("PSDU must include the FCS and be 4..4095 bytes long")
    if not 1 <= seed <= 127:
        raise ValueError("Scrambler seed must be 1..127")
    _, dbps, rate, _ = RATES[encoding]
    sig = np.zeros(24, dtype=np.uint8)
    sig[:4] = [(rate >> b) & 1 for b in (3, 2, 1, 0)]
    sig[5:17] = [(len(psdu) >> b) & 1 for b in range(12)]
    sig[17] = sig[:17].sum() % 2
    nsyms = math.ceil((16 + 8 * len(psdu) + 6) / dbps)
    bits = np.zeros(nsyms * dbps, dtype=np.uint8)
    bits[16:16+8*len(psdu)] = np.unpackbits(np.frombuffer(psdu, np.uint8), bitorder="little")
    bits = scramble(bits, seed)
    bits[16+8*len(psdu):22+8*len(psdu)] = 0
    iq = np.r_[PREAMBLE, ofdm(coded_symbols(sig, 0), 0),
               ofdm(coded_symbols(bits, encoding), 1)] * amplitude
    # Keep the DAC in range without clipping; no payload-dependent clipping.
    iq /= max(1.0, float(abs(iq).max()) / 0.95)
    return iq.astype(np.complex64)


def make_mpdu(payload, sequence=0, src=bytes.fromhex("04e548203bc8"),
              dst=b"\xff"*6, bssid=b"\xff"*6):
    if len(payload) > 1500:
        raise ValueError("UDP payload larger than 1500 bytes")
    frame = struct.pack("<HH", 8, 0) + dst + src + bssid + struct.pack("<H", (sequence & 4095) << 4) + payload
    return frame + struct.pack("<I", zlib.crc32(frame))


def check_fcs(psdu):
    return len(psdu) >= 4 and struct.pack("<I", zlib.crc32(psdu[:-4])) == psdu[-4:]


@dataclasses.dataclass
class Frame:
    psdu: bytes
    encoding: int
    timestamp: float
    cfo_hz: float
    snr_db: float


class BadFrame(ValueError):
    pass


class NeedSamples(Exception):
    pass


class Receiver:
    """Chunk-safe STF detector, LTF LS channel estimate and pilot phase tracking."""
    def __init__(self, sample_rate=10e6, threshold=0.72, chan_est=0, on_symbols=None, keep_bad_fcs=False):
        self.rate = sample_rate
        self.threshold = threshold
        self.buffer = np.empty(0, np.complex64)
        self.timestamp = 0.0
        self.pending = False
        self.bad = 0
        self.good = 0
        self.errors = {k:0 for k in ('ltf','signal','service','fcs','pilots')}
        self.keep_bad_fcs = keep_bad_fcs
        self.detected = 0
        self.chan_est = chan_est
        self.on_symbols = on_symbols

    def reset(self):
        self.buffer = np.empty(0, np.complex64)
        self.pending = False

    def discard(self, n):
        self.buffer = self.buffer[n:]
        self.timestamp += n / self.rate
        self.pending = False

    @staticmethod
    def moving(x, n):
        acc = np.r_[0, np.cumsum(x)]
        return acc[n:] - acc[:-n]

    def detect(self):
        x = self.buffer
        n = 48
        if len(x) < n + 16 + 24:
            return None
        p = self.moving(x[16:] * x[:-16].conj(), n)
        a = self.moving(abs(x[:-16])**2, n)
        b = self.moving(abs(x[16:])**2, n)
        valid = (abs(p)**2 / np.maximum(a*b, 1e-25) > self.threshold**2) & (a/n > 1e-10)
        runs = np.convolve(valid.astype(np.int16), np.ones(24, np.int16), mode="valid")
        hits = np.flatnonzero(runs == 24)
        return int(hits[0]) if len(hits) else None

    def locate(self):
        # A detection can begin before the actual STF because of partial windows.
        x = self.buffer
        if len(x) < 640:
            raise NeedSamples
        seg = x[:112]
        coarse = np.angle(np.vdot(seg[:-16], seg[16:])) / 16
        search = x[:min(len(x), 640)] * np.exp(-1j * coarse * np.arange(min(len(x),640)))
        corr = np.correlate(search, LONG_T, "valid")
        energy = self.moving(abs(search)**2, 64)
        score = abs(corr)**2 / np.maximum(energy * np.vdot(LONG_T,LONG_T).real, 1e-25)
        pair = np.minimum(score[:-64], score[64:])
        # LTF must occur near STF; avoid locking onto payload or a later packet.
        pair[350:] = 0
        pos = int(np.argmax(pair))
        if pair[pos] < 0.42:
            raise BadFrame("LTF not found")
        residual = np.angle(np.vdot(search[pos:pos+64], search[pos+64:pos+128])) / 64
        return pos, coarse + residual

    def decode(self):
        t, cfo = self.locate()
        x = self.buffer
        def fft_at(start):
            if start + 64 > len(x):
                raise NeedSamples
            return np.fft.fft(x[start:start+64] * np.exp(-1j*cfo*np.arange(start,start+64)))
        l1, l2 = fft_at(t), fft_at(t+64)
        h = np.ones(64, dtype=complex)
        h[ACTIVE] = (l1[ACTIVE] + l2[ACTIVE]) / (2 * LONG_F[ACTIVE])
        if np.min(abs(h[PILOT])) < 1e-9:
            raise BadFrame("Pilots in fading")
        weights = abs(h[DATA])**2
        weights /= max(float(weights.mean()), 1e-20)
        noise = np.mean(abs(l1[ACTIVE]-l2[ACTIVE])**2) / 2
        snr = 10*np.log10(max(float(np.mean(abs(h[ACTIVE])**2)),1e-20) / max(float(noise),1e-20))
        channel = ChannelEqualizer(h, self.chan_est, l1, l2)
        def equalized(symbol, bpsc=1):
            spectrum = fft_at(t+128+80*symbol+16)
            symbols = channel.equalize(spectrum, symbol, bpsc)
            if symbol > 0 and self.on_symbols is not None:
                # Same tap as frame_equalizer's carrier port: before MAC/FCS.
                self.on_symbols(symbols)
            return symbols
        sig = viterbi(demap(equalized(0), 1, weights)[interleaver(1)], True)
        if sig[4] or np.any(sig[18:]) or int(sig[:18].sum()) % 2:
            raise BadFrame("SIGNAL parity/tail")
        rate_field = sum(int(sig[i]) << (3-i) for i in range(4))
        enc = next((i for i,r in enumerate(RATES) if r[2]==rate_field), None)
        if enc is None:
            raise BadFrame("SIGNAL RATE")
        length = sum(int(sig[5+i]) << i for i in range(12))
        if not 4 <= length <= 4095:
            raise BadFrame("SIGNAL LENGTH")
        bpsc, dbps, _, pattern = RATES[enc]
        nsym = math.ceil((16+8*length+6)/dbps)
        end = t+128+80*(1+nsym)
        if len(x) < end:
            raise NeedSamples
        soft = np.stack([demap(equalized(i+1,bpsc),bpsc,weights)[interleaver(bpsc)]
                         for i in range(nsym)]).ravel()
        mask = np.resize(np.array(pattern,bool), nsym*dbps*2)
        depunct = np.zeros(len(mask))
        depunct[mask] = soft
        # Tail is before scrambled PAD; force state zero at tail, not after PAD.
        bits = viterbi(depunct[:2*(16+8*length+6)], True)
        # Recover state after the first seven scrambled SERVICE zero bits.
        state = sum(int(bits[i]) << (6-i) for i in range(7))
        clear = np.zeros(16+8*length, np.uint8)
        clear[7:] = scramble(bits[7:16+8*length], state)
        if np.any(clear[7:16]):
            raise BadFrame("SERVICE")
        psdu = np.packbits(clear[16:], bitorder="little").tobytes()
        return Frame(psdu, enc, self.timestamp+(t-192)/self.rate,
                     cfo*self.rate/(2*np.pi), float(snr)), end

    def feed(self, samples, timestamp=None):
        if not len(self.buffer):
            self.timestamp = time.time() if timestamp is None else timestamp
        self.buffer = np.r_[self.buffer, np.asarray(samples,dtype=np.complex64)]
        frames = []
        while True:
            if not self.pending:
                hit = self.detect()
                if hit is None:
                    if len(self.buffer) > 192:
                        self.discard(len(self.buffer)-192)
                    break
                self.discard(max(0, hit-16))
                self.pending = True
                self.detected += 1
            try:
                frame, end = self.decode()
            except NeedSamples:
                break
            except BadFrame as exc:
                self.bad += 1
                reason = str(exc)
                key = 'ltf' if reason.startswith('LTF') else 'signal' if reason.startswith('SIGNAL') else 'pilots' if reason.startswith('Pilots') else 'service'
                self.errors[key] += 1
                self.discard(32)
                continue
            if check_fcs(frame.psdu):
                frames.append(frame)
                self.good += 1
            else:
                self.bad += 1
                self.errors['fcs'] += 1
                if self.keep_bad_fcs:frames.append(frame)
            self.discard(end)
        return frames


class ChannelEqualizer:
    """LS, decision-directed LMS, linear pilot comb and STA (alpha/beta upstream).

    The native modem retains its own pilot phase/slope correction. This is not
    a claim of bit-for-bit equivalence to GNU Radio's synchronizer/equalizer.
    """
    def __init__(self, channel, algorithm=0, l1=None, l2=None):
        if algorithm not in range(4):
            raise ValueError("Equalizer must be 0..3")
        self.h = channel.copy()
        self.algorithm = algorithm
        if algorithm == 2 and l1 is not None:
            a = self.comb(l1, LONG_F[PILOT])
            b = self.comb(l2, LONG_F[PILOT])
            self.h = 0.8*a + 0.2*b

    @staticmethod
    def comb(spectrum, pilot_ref):
        pilots = spectrum[PILOT] / pilot_ref
        average = pilots.mean()
        shifted = np.interp(np.arange(64), [0,11,25,39,53,64],
                            np.r_[average,pilots,average])
        return np.fft.ifftshift(shifted)

    def equalize(self, spectrum, symbol, bpsc):
        safe = np.where(abs(self.h)>1e-12, self.h, 1e-12)
        ref = POLARITY[symbol%127] * np.array([1,1,1,-1])
        phases = np.unwrap(np.angle(spectrum[PILOT]/safe[PILOT]*ref))
        # Symmetric pilot positions have zero mean: exact least-squares fit.
        phase = phases.mean()
        slope = np.dot(PILOT_K,phases) / 980.
        carriers = np.fft.fftfreq(64)*64
        corrected = spectrum*np.exp(-1j*(phase+slope*carriers))
        if self.algorithm == 2:
            self.h = 0.8*self.h + 0.2*self.comb(corrected,ref)
        safe = np.where(abs(self.h)>1e-12,self.h,1e-12)
        symbols = corrected[DATA]/safe[DATA]
        if self.algorithm in (1,3):
            points = CONST[bpsc][0]
            decisions = points[abs(symbols[:,None]-points).argmin(axis=1)]
            estimate = self.h.copy()
            estimate[DATA] = corrected[DATA]/decisions
            estimate[PILOT] = corrected[PILOT]/ref
            if self.algorithm == 1:
                self.h[DATA] = 0.5*self.h[DATA]+0.5*estimate[DATA]
            else:
                shifted = np.fft.fftshift(estimate)
                updated = shifted.copy()
                for i in range(6,59):
                    indexes = [k for k in range(i-2,i+3) if 6<=k<=58 and k!=32]
                    updated[i] = shifted[indexes].mean()
                update = np.fft.ifftshift(updated)
                self.h[ACTIVE] = 0.5*self.h[ACTIVE]+0.5*update[ACTIVE]
        return symbols


class Pcap:
    """Radiotap PCAP, host epoch timestamps; frames include the FCS."""
    def __init__(self, path, frequency, sample_rate):
        requested = Path(path).expanduser().resolve()
        self.path = requested
        self.file = self.path.open('wb')
        self.file.write(struct.pack("<IHHIIII",0xa1b2c3d4,2,4,0,0,65535,127))
        self.file.flush()
        self.frames = self.bad_fcs = 0
        self.frequency = frequency
        self.rate = sample_rate

    def status(self):
        return {'path':str(self.path),'frames':self.frames,'bad_fcs':self.bad_fcs,
                'bytes':self.file.tell() if not self.file.closed else self.path.stat().st_size,
                'active':not self.file.closed}

    def write(self, frame):
        # FLAGS (FCS present), RATE, CHANNEL. Radiotap channel has 2-byte alignment.
        mbps = RATES[frame.encoding][1] * self.rate / 80 / 1e6
        bad_fcs = not check_fcs(frame.psdu)
        flags = 0x10 | (0x40 if bad_fcs else 0)
        channel_flags = 0x40 | (0x100 if self.frequency >= 3e9 else 0x80)
        if self.rate == 10e6:
            channel_flags |= 0x4000  # Half-rate OFDM channel.
        elif self.rate == 5e6:
            channel_flags |= 0x8000  # Quarter-rate OFDM channel.
        if self.rate in (5e6,10e6,20e6):
            rt = struct.pack("<BBHIBBHH",0,0,14,0x0e,flags,round(mbps*2),
                             round(self.frequency/1e6),channel_flags)
        else:
            # Custom sample clocks have no standard legacy Radiotap RATE value.
            rt = struct.pack("<BBHIBxHH",0,0,14,0x0a,flags,
                             round(self.frequency/1e6),channel_flags)
        packet = rt + frame.psdu
        usec = round(frame.timestamp*1e6)
        self.file.write(struct.pack("<IIII",usec//1000000,usec%1000000,len(packet),len(packet)))
        self.file.write(packet)
        self.file.flush()
        self.frames += 1
        self.bad_fcs += int(bad_fcs)

    def close(self):
        self.file.close()


# UHD C ABI: installed public headers in include/uhd/usrp/usrp.h and types/*.h.
H = C.c_void_p
Z = C.c_size_t
D = C.c_double
B = C.c_bool
I = C.c_int
P = C.POINTER


class StreamArgs(C.Structure):
    _fields_ = [("cpu",C.c_char_p),("otw",C.c_char_p),("args",C.c_char_p),
                ("channels",P(Z)),("n",I)]


class StreamCmd(C.Structure):
    _fields_ = [("mode",I),("n",Z),("now",B),("secs",C.c_int64),("frac",D)]


class TuneRequest(C.Structure):
    _fields_ = [("target",D),("rf_policy",I),("rf",D),("dsp_policy",I),
                ("dsp",D),("args",C.c_char_p)]


class TuneResult(C.Structure):
    _fields_ = [(n,D) for n in ("clipped","target","actual","dsp_target","dsp_actual")]


class UHD:
    def __init__(self, library=None):
        candidates = [library, os.environ.get("UHD_LIBRARY")]
        if sys.platform == "darwin":
            candidates.extend(("/opt/homebrew/opt/uhd/lib/libuhd.dylib",
                               "/usr/local/opt/uhd/lib/libuhd.dylib"))
        candidates.append(ctypes.util.find_library("uhd"))
        errors = []
        for path in filter(None,candidates):
            try:
                self.lib = C.CDLL(path)
                break
            except OSError as exc:
                errors.append(str(exc))
        else:
            install_hint = ("brew install uhd" if sys.platform == "darwin" else
                            "sudo apt install libuhd-dev uhd-host (Debian/Ubuntu); see LINUX.md")
            raise RuntimeError("libuhd not found. Install: " + install_hint +
                               "\nOr set --uhd-library / UHD_LIBRARY to its path.\n" + "\n".join(errors))
        self.functions = {}
        def bind(name, *args):
            f = getattr(self.lib,"uhd_"+name)
            f.argtypes = list(args)
            f.restype = I
            self.functions[name] = f
        bind("get_last_error",C.c_char_p,Z)
        for kind in ("usrp","rx_streamer","tx_streamer","rx_metadata","tx_metadata","async_metadata"):
            bind(kind+"_free",P(H))
        bind("usrp_make",P(H),C.c_char_p)
        for kind in ("rx_streamer","tx_streamer","rx_metadata","async_metadata"):
            bind(kind+"_make",P(H))
        bind("tx_metadata_make",P(H),B,C.c_int64,D,B,B)
        bind("usrp_get_pp_string",H,C.c_char_p,Z)
        bind("usrp_set_time_now",H,C.c_int64,D,Z)
        bind("usrp_get_time_now",H,Z,P(C.c_int64),P(D))
        for direction in ("rx","tx"):
            for what in ("rate","bandwidth","normalized_"+direction+"_gain"):
                name = "usrp_set_"+direction+"_"+what if not what.startswith("normalized") else "usrp_set_"+what
                bind(name,H,D,Z)
            bind("usrp_get_"+direction+"_rate",H,Z,P(D))
            bind("usrp_get_"+direction+"_bandwidth",H,Z,P(D))
            bind("usrp_set_"+direction+"_freq",H,P(TuneRequest),Z,P(TuneResult))
            bind("usrp_set_"+direction+"_antenna",H,C.c_char_p,Z)
            bind("usrp_get_"+direction+"_stream",H,P(StreamArgs),H)
        bind("rx_streamer_issue_stream_cmd",H,P(StreamCmd))
        bind("rx_streamer_recv",H,P(H),Z,P(H),D,B,P(Z))
        bind("rx_metadata_error_code",H,P(I))
        bind("rx_metadata_time_spec",H,P(C.c_int64),P(D))
        bind("tx_streamer_send",H,P(H),Z,P(H),D,P(Z))
        bind("tx_streamer_recv_async_msg",H,P(H),D,P(B))
        bind("async_metadata_event_code",H,P(I))

    def call(self,name,*args):
        rc = self.functions[name](*args)
        if rc:
            error = C.create_string_buffer(2048)
            self.functions["get_last_error"](error,len(error))
            raise RuntimeError(f"UHD {name}: {error.value.decode(errors='replace')} (code {rc})")


class Radio:
    def __init__(self, args):
        self.api = UHD(args.uhd_library)
        self.handles = []
        self.actual_bandwidth = {}
        self.usrp = H()
        self.api.call("usrp_make",C.byref(self.usrp),args.device.encode())
        self.handles.append(("usrp",self.usrp))
        try:
            text = C.create_string_buffer(4096)
            self.api.call("usrp_get_pp_string",self.usrp,text,len(text))
            LOG.info("%s",text.value.decode())
            now = time.time()
            self.api.call("usrp_set_time_now",self.usrp,int(now),now-int(now),0)
            self.rx = self.tx = None
            for direction in ("rx","tx"):
                if args.mode not in (direction,"trx"):
                    continue
                self.api.call("usrp_set_"+direction+"_rate",self.usrp,args.sample_rate,0)
                actual = D()
                self.api.call("usrp_get_"+direction+"_rate",self.usrp,0,C.byref(actual))
                if abs(actual.value-args.sample_rate)>1:
                    raise RuntimeError(f"Sample rate {direction} actual {actual.value}, requested {args.sample_rate}")
                self.set_bandwidth(direction,args)
                self.api.call("usrp_set_normalized_"+direction+"_gain",self.usrp,getattr(args,direction+"_gain"),0)
                self.api.call("usrp_set_"+direction+"_antenna",self.usrp,getattr(args,direction+"_antenna").encode(),0)
                req = TuneRequest(args.freq,77 if args.lo_offset else 65,args.freq-args.lo_offset,65,0,b"")
                result = TuneResult()
                self.api.call("usrp_set_"+direction+"_freq",self.usrp,C.byref(req),0,C.byref(result))
                streamer = H()
                self.api.call(direction+"_streamer_make",C.byref(streamer))
                self.handles.append((direction+"_streamer",streamer))
                channels = (Z*1)(0)
                sa = StreamArgs(b"fc32",b"sc16",b"",channels,1)
                self.api.call("usrp_get_"+direction+"_stream",self.usrp,C.byref(sa),streamer)
                setattr(self,direction,streamer)
            self.antennas = {'rx':args.rx_antenna,'tx':args.tx_antenna}
            self.rxmd = self.new_metadata("rx_metadata") if self.rx else None
            self.asyncmd = self.new_metadata("async_metadata") if self.tx else None
            self.txmd = {}
            if self.tx:
                for sob,eob in ((True,True),):
                    self.txmd[sob,eob] = self.new_metadata("tx_metadata",False,0,0.,sob,eob)
        except BaseException:
            self.close()
            raise

    def new_metadata(self,kind,*args):
        h = H()
        self.api.call(kind+"_make",C.byref(h),*args)
        self.handles.append((kind,h))
        return h

    def command(self,start):
        cmd = StreamCmd(97 if start else 111,0,True,0,0.)
        self.api.call("rx_streamer_issue_stream_cmd",self.rx,C.byref(cmd))

    def receive(self,count):
        iq = np.empty(count,np.complex64)
        pointers = (H*1)(iq.ctypes.data)
        n,code = Z(),I()
        self.api.call("rx_streamer_recv",self.rx,pointers,count,C.byref(self.rxmd),0.2,False,C.byref(n))
        self.api.call("rx_metadata_error_code",self.rxmd,C.byref(code))
        secs,frac = C.c_int64(),D()
        self.api.call("rx_metadata_time_spec",self.rxmd,C.byref(secs),C.byref(frac))
        if code.value not in (0,1,8):
            raise RuntimeError(f"UHD RX metadata error 0x{code.value:x}")
        return iq[:n.value],secs.value+frac.value,code.value

    def transmit(self,iq, padding=(100, 1000)):
        if getattr(self, 'tx_fault', False):
            raise RuntimeError('TX fault: stop and reopen the radio')
        iq = np.ascontiguousarray(np.r_[np.zeros(padding[0],np.complex64),iq,np.zeros(padding[1],np.complex64)],dtype=np.complex64)
        # UHD fragments this buffer and applies EOB to its last fragment. Sending
        # EOB in a later Python call can leave the device waiting for samples.
        pointers = (H*1)(iq.ctypes.data)
        n = Z()
        md = self.txmd[True,True]
        self.api.call("tx_streamer_send",self.tx,pointers,len(iq),C.byref(md),1.,C.byref(n))
        if n.value != len(iq):
            # EOB may already have been applied to an accepted fragment. Do not
            # append the remainder as though this were an intact OFDM frame.
            raise RuntimeError(f"UHD TX timeout/short send: {n.value}/{len(iq)} samples accepted; burst incomplete")
        deadline = time.monotonic()+1.
        while time.monotonic() < deadline:
            valid = B()
            self.api.call("tx_streamer_recv_async_msg",self.tx,C.byref(self.asyncmd),0.05,C.byref(valid))
            if valid.value:
                code = I()
                self.api.call("async_metadata_event_code",self.asyncmd,C.byref(code))
                if code.value == 1:
                    return
                event = {2:"underflow (TX buffer emptied)",4:"sequence error",
                         8:"time error",16:"underflow inside packet",32:"sequence error inside burst"}.get(code.value,"unknown event")
                raise RuntimeError(f"UHD TX async error 0x{code.value:x}: {event}; burst not confirmed")
        raise RuntimeError("UHD TX: no BURST_ACK within 1 second")

    def transmit_scenario(self, scenario, cancelled, scheduled=None):
        """One timed continuous burst. Any discontinuity invalidates the run.

        Only this method consumes async metadata until the final ACK or cleanup.
        A failed cleanup latches a TX fault; reopen the radio before another TX.
        """
        import deterministic_tx as dt
        if getattr(self, 'tx_fault', False):
            raise RuntimeError('TX fault: stop and reopen the radio')
        halt, ack = threading.Event(), threading.Event()
        blocks = queue.Queue(maxsize=dt.RING_BLOCKS)
        errors = queue.Queue()
        metadata = []
        reader = producer = None
        ended = False
        started = False
        def md(timed=False, secs=0, frac=0., sob=False, eob=False):
            h = H()
            self.api.call('tx_metadata_make',C.byref(h),timed,secs,frac,sob,eob)
            metadata.append(h)
            return h
        def send(iq, meta):
            pointers, n = (H*1)(iq.ctypes.data), Z()
            self.api.call('tx_streamer_send',self.tx,pointers,len(iq),C.byref(meta),1.,C.byref(n))
            if n.value != len(iq):
                raise RuntimeError(f'UHD timed TX short send: {n.value}/{len(iq)}; run invalid')
        def read_event(timeout):
            valid = B()
            self.api.call('tx_streamer_recv_async_msg',self.tx,C.byref(self.asyncmd),timeout,C.byref(valid))
            if not valid.value:
                return None
            code = I()
            self.api.call('async_metadata_event_code',self.asyncmd,C.byref(code))
            return code.value
        def monitor():
            try:
                while not halt.is_set():
                    code = read_event(.02)
                    if code == 1:
                        ack.set()
                    elif code is not None:
                        errors.put(RuntimeError(f'UHD timed TX async error 0x{code:x}; run invalid'))
            except BaseException as exc:
                errors.put(exc)
        iterator = iter(scenario.blocks(halt))
        def produce():
            try:
                for block in iterator:
                    while not halt.is_set():
                        try:
                            blocks.put(block, timeout=.02)
                            break
                        except queue.Full:
                            pass
                    if halt.is_set():
                        return
            except BaseException as exc:
                errors.put(exc)
        try:
            # Flush old ACKs before establishing the single async reader.
            for _ in range(256):
                code = read_event(0.)
                if code is None:
                    break
                if code != 1:
                    raise RuntimeError(f'UHD stale TX error 0x{code:x}; reopen the radio')
            else:
                raise RuntimeError('UHD async queue did not drain')
            for _ in range(min(dt.RING_BLOCKS, math.ceil(scenario.total_samples / dt.BLOCK))):
                blocks.put(next(iterator))
            if cancelled():
                raise InterruptedError('Scenario interrupted before start')
            producer = threading.Thread(target=produce, daemon=True, name='scenario-iq')
            producer.start()
            secs, frac = C.c_int64(), D()
            self.api.call('usrp_get_time_now',self.usrp,0,C.byref(secs),C.byref(frac))
            fraction = frac.value + .5
            full = secs.value + int(fraction)
            fraction %= 1.
            first = md(True,full,fraction,True,False)
            middle = md()
            last = md(eob=True)
            reader = threading.Thread(target=monitor, daemon=True, name='scenario-async')
            self.scenario_threads = (producer, reader)
            reader.start()
            deadline = time.monotonic() + .5 + scenario.duration + 2.
            if scheduled:
                scheduled(full + fraction, time.monotonic() + .5)
            sent = 0
            while sent < scenario.total_samples:
                if cancelled():
                    raise InterruptedError('Scenario interrupted; queued samples may still leave the radio')
                if not errors.empty():
                    raise errors.get()
                if time.monotonic() > deadline:
                    raise RuntimeError('UHD timed TX deadline exceeded; run invalid')
                try:
                    block = blocks.get(timeout=.05)
                except queue.Empty:
                    continue
                final = sent + len(block) == scenario.total_samples
                meta = first if sent == 0 else last if final else middle
                if sent == 0 and final:
                    meta = md(True,full,fraction,True,True)
                started = True
                send(block,meta)
                ended = final
                sent += len(block)
            while not ack.wait(.02):
                if cancelled():
                    raise InterruptedError('Scenario interrupted while awaiting final ACK')
                if not errors.empty():
                    raise errors.get()
                if time.monotonic() > deadline:
                    raise RuntimeError('UHD timed TX: final BURST_ACK missing; run invalid')
            if not errors.empty():
                raise errors.get()
            return full + fraction
        finally:
            # Stop feeding first, then terminate and drain before releasing TX.
            if started and not ack.is_set():
                try:
                    if not ended:
                        send(np.empty(0,np.complex64),md(eob=True))
                    if not ack.wait(2.):
                        self.tx_fault = True
                except BaseException:
                    self.tx_fault = True
            halt.set()
            for thread in (producer,reader):
                if thread:
                    thread.join(timeout=2.)
                    if thread.is_alive():
                        self.tx_fault = True
            # A reader still running must retain its metadata until radio close.
            for h in metadata:
                self.api.call('tx_metadata_free',C.byref(h))

    def set_bandwidth(self,direction,args):
        requested=getattr(args,'rf_bandwidth',0)
        target=requested if requested else min(56e6,max(200e3,args.sample_rate))
        self.api.call('usrp_set_'+direction+'_bandwidth',self.usrp,target,0)
        actual=D()
        self.api.call('usrp_get_'+direction+'_bandwidth',self.usrp,0,C.byref(actual))
        self.actual_bandwidth[direction]=actual.value
        LOG.info('%s RF bandwidth requested %.6f MHz, actual %.6f MHz',direction.upper(),target/1e6,actual.value/1e6)

    def reconfigure(self, args, changed):
        """Called only with capture/decode/TX paused at block/burst boundaries."""
        for direction in ("rx","tx"):
            if not getattr(self,direction):
                continue
            if direction+'_antenna' in changed:
                self.api.call('usrp_set_'+direction+'_antenna',self.usrp,getattr(args,direction+'_antenna').encode(),0)
                self.antennas[direction] = getattr(args,direction+'_antenna')
            if "sample_rate" in changed:
                self.api.call("usrp_set_"+direction+"_rate",self.usrp,args.sample_rate,0)
                actual = D()
                self.api.call("usrp_get_"+direction+"_rate",self.usrp,0,C.byref(actual))
                if abs(actual.value-args.sample_rate)>1:
                    raise RuntimeError(f"Sample rate {direction} actual {actual.value}")
            if {"sample_rate","rf_bandwidth"} & changed:
                self.set_bandwidth(direction,args)
            if direction+"_gain" in changed:
                self.api.call("usrp_set_normalized_"+direction+"_gain",self.usrp,getattr(args,direction+"_gain"),0)
            if {"freq","lo_offset"} & changed:
                req = TuneRequest(args.freq,77 if args.lo_offset else 65,args.freq-args.lo_offset,65,0,b"")
                result = TuneResult()
                self.api.call("usrp_set_"+direction+"_freq",self.usrp,C.byref(req),0,C.byref(result))

    def close(self):
        if any(t.is_alive() for t in getattr(self, 'scenario_threads', ())):
            LOG.error('Scenario worker still running; retaining UHD handles')
            return
        for kind,h in reversed(self.handles):
            try:
                self.api.call(kind+"_free",C.byref(h))
            except Exception as exc:
                LOG.warning("Cleanup %s: %s",kind,exc)
        self.handles.clear()


def parse_mac(value):
    try:
        result = bytes.fromhex(value.replace(":",""))
        if len(result)==6:
            return result
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("MAC atteso: 04:e5:48:20:3b:c8")


def run(args, control=None):
    stop = control.stop_event if control is not None else threading.Event()
    failures = queue.Queue()
    iq_queue = queue.Queue(maxsize=args.queue_blocks)
    counters = dict(rx=0,tx=0,traffic_tx=0,overflow=0,dropped=0,crc_or_sync=0,detected=0,ltf=0,signal=0,service=0,fcs=0,pilots=0,decode_ms=0,decode_load=0)
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT,signal.SIGTERM):
            signal.signal(sig,lambda *_: stop.set())
    radio = Radio(args)
    sockets = []
    pcap = None
    threads = []
    capture_lock, decode_lock, tx_lock = threading.Lock(),threading.Lock(),threading.Lock()
    reconfiguring = threading.Event()
    def guarded(fn):
        def worker():
            try:
                fn()
            except BaseException as exc:
                failures.put(exc)
                stop.set()
        return worker
    def start(fn):
        t = threading.Thread(target=guarded(fn),name=fn.__name__,daemon=True)
        threads.append(t)
        t.start()
    try:
        if ACCELERATED:
            # Compile before starting the radio; compilation must not starve RX.
            viterbi(np.zeros(48),True)
        else:
            LOG.warning("Numba unavailable: using the slower NumPy decoder. To accelerate: python -m pip install numba")
        if radio.rx:
            pcap = Pcap(args.pcap,args.freq,args.sample_rate)
            LOG.info('PCAP: %s',pcap.path)
            if control is not None:control.capture_status(pcap.status())
            udp_out = socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
            sockets.append(udp_out)
            receiver = Receiver(args.sample_rate,args.threshold,getattr(args,"chan_est",0),
                                control.symbols if control is not None else None,
                                keep_bad_fcs=getattr(args,'save_bad_fcs',False))
            # Measure stream progress independently of packet detection.
            counters.update(rx_timeouts=0, rx_restarts=0, last_iq_ms=None, rx_status="Waiting")
            last_iq = None
            attempts = 0
            restart_gap = threading.Event()

            def watch_rx():
                nonlocal attempts, armed_at
                now = time.monotonic()
                last = last_iq
                counters["last_iq_ms"] = None if last is None else round((now-last)*1000)
                if last is not None and last >= armed_at:
                    attempts = 0
                if now - max(armed_at, last or 0) < 1.0:
                    counters["rx_status"] = ("Running" if last is not None and last >= armed_at
                                             else "Recovering" if attempts else "Waiting")
                    return
                counters["rx_status"] = "Stalled"
                if attempts >= 3:
                    return
                # Serialize with settings and shutdown in the controller thread.
                reconfiguring.set()
                try:
                    if not capture_lock.acquire(timeout=0.3):
                        return
                    try:
                        if stop.is_set() or last_iq != last:
                            return
                        with decode_lock:
                            if stop.is_set():
                                return
                            LOG.warning("RX: no IQ for >=1 s, restarting stream (%d/3)", attempts+1)
                            radio.command(False)
                            while True:
                                try:
                                    iq_queue.get_nowait()
                                except queue.Empty:
                                    break
                            receiver.reset()
                            restart_gap.set()
                            if stop.is_set():
                                return
                            radio.command(True)
                            armed_at = time.monotonic()
                            attempts += 1
                            counters["rx_restarts"] += 1
                            counters["rx_status"] = "Recovering"
                    finally:
                        capture_lock.release()
                finally:
                    reconfiguring.clear()

            def capture():
                nonlocal last_iq
                discontinuity = False
                monitor_gap = False
                while not stop.is_set():
                    if reconfiguring.is_set():
                        stop.wait(0.005)
                        continue
                    with capture_lock:
                        iq,ts,error = radio.receive(args.block_size)
                        if error == 1:
                            counters["rx_timeouts"] += 1
                        if error==8:
                            counters["overflow"] += 1
                            discontinuity = True
                            monitor_gap = True
                        if not len(iq):
                            continue
                        last_iq = time.monotonic()
                        if restart_gap.is_set():
                            monitor_gap = True
                            restart_gap.clear()
                        if control is not None:
                            # Raw IQ tap precedes the decode queue and packet detection.
                            control.samples(iq,args.sample_rate,ts,monitor_gap,center_freq=args.freq)
                            monitor_gap = False
                        try:
                            iq_queue.put_nowait((iq,ts,discontinuity))
                            discontinuity = False
                        except queue.Full:
                            counters["dropped"] += 1
                            discontinuity = True
            def decode_worker():
                while not stop.is_set():
                    if reconfiguring.is_set():
                        stop.wait(0.005)
                        continue
                    with decode_lock:
                        try:
                            iq,ts,gap = iq_queue.get(timeout=0.02)
                        except queue.Empty:
                            continue
                        if gap:
                            receiver.reset()
                        started = time.perf_counter()
                        frames = receiver.feed(iq,ts)
                        elapsed = time.perf_counter()-started
                        counters['decode_ms'] = round(elapsed*1000,2)
                        counters['decode_load'] = round(elapsed*args.sample_rate/max(len(iq),1),2)
                        for frame in frames:
                            pcap.write(frame)
                            if control is not None:control.capture_status(pcap.status())
                            if not check_fcs(frame.psdu):continue
                            # Original PHY output: MAC header retained, FCS stripped.
                            data = frame.psdu[:-4]
                            if args.rx_payload_only:
                                try:
                                    data = extract_payload(data)
                                except ValueError:
                                    continue
                            udp_out.sendto(data,(args.rx_host,args.rx_port))
                            counters["rx"] += 1
                            if control is not None:
                                control.frame(frame)
                            LOG.info("RX %d B enc=%d CFO=%.0f Hz SNR~%.1f dB",len(data),frame.encoding,frame.cfo_hz,frame.snr_db)
                        counters["crc_or_sync"] = receiver.bad
                        counters['detected'] = receiver.detected
                        counters.update(receiver.errors)
            radio.command(True)
            armed_at = time.monotonic()
            start(capture)
            start(decode_worker)
        if radio.tx:
            udp_in = socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
            sockets.append(udp_in)
            udp_in.bind((args.tx_host,args.tx_port))
            udp_in.settimeout(0.2)
            def transmit_worker():
                seq = 0
                while not stop.is_set():
                    try:
                        payload,_ = udp_in.recvfrom(65535)
                    except socket.timeout:
                        continue
                    if len(payload)>1500:
                        LOG.warning("Dropped UDP payload %d B (>1500)",len(payload))
                        continue
                    traffic = getattr(control, 'traffic', None) if control is not None else None
                    if traffic is not None and traffic.active and traffic.mode == 'deterministic':
                        LOG.warning('Dropped UDP payload: deterministic scenario owns TX')
                        continue
                    # Never leave a received UDP frame waiting behind a whole
                    # scenario: acquire nonblocking and discard during ownership.
                    acquired = False
                    while not stop.is_set():
                        if traffic is not None and traffic.active and traffic.mode == 'deterministic':
                            break
                        if tx_lock.acquire(timeout=.02):
                            acquired = True
                            break
                    if not acquired:
                        LOG.warning('Dropped UDP payload: TX reserved or stopping')
                        continue
                    try:
                        if traffic is not None and traffic.active and traffic.mode == 'deterministic':
                            LOG.warning('Dropped UDP payload: deterministic scenario owns TX')
                            continue
                        psdu = make_mpdu(payload,seq,args.src,args.dst,args.bssid)
                        radio.transmit(encode(psdu,args.encoding,seq%127+1,args.amplitude))
                        seq = (seq+1)%4096
                        counters["tx"] += 1
                    finally:
                        tx_lock.release()
                    LOG.info("TX payload %d B",len(payload))
            start(transmit_worker)
            traffic = getattr(control,'traffic',None) if control is not None else None
            if traffic is not None:
                def traffic_tx_worker():
                    # Bursts from the traffic generator: only while an armed session
                    # is active; limits are re-checked before every burst.
                    while not stop.is_set():
                        scenario = traffic.next_scenario()
                        if scenario is not None:
                            try:
                                with tx_lock:
                                    refusal = traffic.check(args)
                                    if refusal:
                                        raise RuntimeError(refusal)
                                    if not traffic.scenario_imported and args.amplitude != scenario.amplitude:
                                        raise RuntimeError('Amplitude changed: prepare the scenario again')
                                    radio.transmit_scenario(scenario,
                                        lambda: stop.is_set() or traffic.stop_event.is_set(),
                                        traffic.scenario_scheduled)
                                traffic.finish_scenario()
                                counters['traffic_tx'] += len(scenario.entries)
                            except Exception as exc:
                                traffic.finish_scenario(exc)
                                LOG.warning('Deterministic scenario invalid: %s', exc)
                            continue
                        frame = traffic.next_burst(0.1)
                        if frame is None:
                            continue
                        try:
                            with tx_lock:
                                refusal = traffic.check(args)
                                if not refusal:
                                    iq = encode(frame.psdu,frame.encoding,frame.seed,args.amplitude)
                                    started = time.time()
                                    from its_traffic import tx_padding
                                    radio.transmit(iq, padding=tx_padding(traffic.config, args.sample_rate))
                                    counters["traffic_tx"] += 1
                        except Exception as exc:
                            traffic.refused(frame, str(exc))
                            raise
                        # Keep controller callbacks outside TX ownership: radio
                        # reconfiguration takes the controller lock first.
                        if refusal:
                            traffic.refused(frame,refusal)
                        else:
                            traffic.transmitted(frame,started)
                start(traffic_tx_worker)
        LOG.info("Mode %s, %.3f MHz, %.1f MS/s; Ctrl-C to stop",args.mode,args.freq/1e6,args.sample_rate/1e6)
        LOG.info("UDP TX %s:%d -> radio; radio -> UDP %s:%d; PCAP %s",args.tx_host,args.tx_port,args.rx_host,args.rx_port,args.pcap)
        if control is not None:
            control.radio_info(radio)
            control.ready()
        next_log = time.monotonic()+5
        while not stop.wait(0.1):
            if radio.rx:
                watch_rx()
            if control is not None:
                control.stats(counters,iq_queue.qsize())
                traffic_guard = getattr(control, 'traffic', None)
                with (traffic_guard.lock if traffic_guard is not None else contextlib.nullcontext()):
                    try:
                        settings = control.commands.get_nowait()
                    except queue.Empty:
                        settings = None
                    if settings:
                        changed = {k for k,v in settings.items() if getattr(args,k,None)!=v}
                        if changed:
                            if traffic_guard is not None and traffic_guard.active and traffic_guard.mode == 'deterministic':
                                LOG.warning('Rejected radio settings during deterministic scenario')
                                continue
                            reconfiguring.set()
                            with capture_lock,decode_lock,tx_lock:
                                reset = bool(changed & {"freq","sample_rate","rf_bandwidth","lo_offset","chan_est","rx_antenna"})
                                if radio.rx and reset:
                                    radio.command(False)
                                for k,v in settings.items():
                                    setattr(args,k,v)
                                radio.reconfigure(args,changed)
                                if radio.rx:receiver.keep_bad_fcs = args.save_bad_fcs
                                if radio.rx and reset:
                                    while not iq_queue.empty():
                                        try:
                                            iq_queue.get_nowait()
                                        except queue.Empty:
                                            break
                                    receiver.reset()
                                    receiver.rate = args.sample_rate
                                    receiver.chan_est = args.chan_est
                                    pcap.frequency,pcap.rate = args.freq,args.sample_rate
                                    radio.command(True)
                                    armed_at = time.monotonic()
                                    attempts = 0
                                    last_iq = None
                            reconfiguring.clear()
                            control.radio_info(radio)
                            control.applied(settings,reset)
            if time.monotonic()>=next_log:
                LOG.info("Counters %s; IQ queue %d/%d",counters,iq_queue.qsize(),args.queue_blocks)
                next_log = time.monotonic()+5
    finally:
        stop.set()
        traffic = getattr(control, 'traffic', None) if control is not None else None
        if traffic is not None:
            traffic.radio_stopped()
        if radio.rx:
            try:
                radio.command(False)
            except Exception as exc:
                LOG.warning("Stop RX: %s",exc)
        for t in threads:
            t.join(timeout=10)
        if any(t.is_alive() for t in threads):
            # Never free C handles while a worker is still using them.
            LOG.error("Worker still running; exiting without releasing UHD handles")
        else:
            radio.close()
            if pcap:
                pcap.close()
                if control is not None:control.capture_status(pcap.status())
            for s in sockets:
                s.close()
        LOG.info("Final counters %s",counters)
        if control is not None:control.stats(counters,iq_queue.qsize())
    if not failures.empty():
        raise RuntimeError("Worker failed") from failures.get()


def extract_payload(mpdu):
    if len(mpdu)<24:
        raise ValueError("MPDU too short")
    fc = int.from_bytes(mpdu[:2],"little")
    if (fc>>2)&3 != 2 or fc & 0x4000:
        raise ValueError("--rx-payload-only requires unencrypted DATA frames")
    hdr = 24 + (6 if fc&0x300==0x300 else 0)
    if fc & 0x80:
        hdr += 2
        if fc & 0x8000:
            hdr += 4
    if len(mpdu)<hdr:
        raise ValueError("Incomplete DATA header")
    return mpdu[hdr:]


def self_test():
    rng = np.random.default_rng(80211)
    count = 0
    for enc in range(8):
        for size in (0,37,500,1500):
            payload = rng.bytes(size)
            psdu = make_mpdu(payload,count)
            tx = encode(psdu,enc,seed=count%127+1)
            # Unknown arrival time, two-tap multipath, CFO, arbitrary phase, AWGN.
            ch = np.convolve(tx,np.array([1,0,0,0.12+0.07j]))
            iq = np.r_[np.zeros(293),ch,np.zeros(800)].astype(complex)
            iq *= np.exp(1j*(0.83+2*np.pi*22000*np.arange(len(iq))/10e6))
            iq += (rng.normal(size=len(iq))+1j*rng.normal(size=len(iq)))*0.0007
            rx = Receiver()
            frames = []
            for pos in range(0,len(iq),511):
                frames.extend(rx.feed(iq[pos:pos+511],1700000000+pos/10e6))
            if len(frames)!=1 or frames[0].psdu!=psdu or frames[0].encoding!=enc:
                raise AssertionError(f"Loopback failed enc={enc} size={size}: {len(frames)} frames, bad={rx.bad}")
            if abs(frames[0].cfo_hz-22000)>1000:
                raise AssertionError("CFO estimate")
            count += 1
    print(f"PASS: {count} TX/RX frames, 8 encodings, 0..1500 B, CFO/multipath/AWGN, 511-sample chunks.")
    print("Internal software test: does not demonstrate RF interoperability with 802.11p devices.")


def main():
    p = argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--self-test",action="store_true")
    p.add_argument("--gui",action="store_true",help="Open the local GUI with the original flowgraph controls")
    p.add_argument("--no-gui",action="store_true",help="Run in the terminal")
    p.add_argument("--gui-demo",action="store_true",help="GUI with explicitly simulated software loopback, without a radio")
    p.add_argument("--no-browser",action="store_true",help="Do not open the browser automatically")
    p.add_argument("--gui-port",type=int,default=0,help="Local HTTP port; 0 selects an available port")
    p.add_argument("--mode",choices=("rx","tx","trx"),default="trx")
    p.add_argument("--freq",type=float,default=5860e6)
    p.add_argument("--sample-rate",type=float,default=10e6,help="Sample rate in S/s: 62500..61.44e6; hardware must accept it")
    p.add_argument("--rf-bandwidth",type=float,default=0,help="Analog RF filter bandwidth in Hz: 0=auto, otherwise 200e3..56e6")
    p.add_argument("--device",default="type=b200")
    p.add_argument("--uhd-library")
    p.add_argument("--rx-gain",type=float,default=0.75,help="Normalized gain, 0..1")
    p.add_argument("--tx-gain",type=float,default=0.9,help="Normalized gain, 0..1")
    p.add_argument("--rx-antenna",choices=('RX2','TX/RX'),default="RX2",help="Receive connector: match the physical antenna; TX uses TX/RX")
    p.add_argument("--tx-antenna",choices=('TX/RX',),default="TX/RX")
    p.add_argument("--lo-offset",type=float,default=0)
    p.add_argument("--encoding",type=int,choices=range(8),default=3)
    p.add_argument("--chan-est",type=int,choices=range(4),default=0)
    p.add_argument("--amplitude",type=float,default=0.3,help="Digital RMS level of TX bursts (fraction of DAC full scale); peaks are kept below 0.95, so values above ~0.31 change nothing")
    p.add_argument("--threshold",type=float,default=0.72)
    p.add_argument("--src",type=parse_mac,default=bytes.fromhex("04e548203bc8"))
    p.add_argument("--dst",type=parse_mac,default=b"\xff"*6)
    p.add_argument("--bssid",type=parse_mac,default=b"\xff"*6)
    p.add_argument("--tx-host",default="127.0.0.1")
    p.add_argument("--tx-port",type=int,default=52001)
    p.add_argument("--rx-host",default="127.0.0.1")
    p.add_argument("--rx-port",type=int,default=51001)
    p.add_argument("--rx-payload-only",action="store_true")
    p.add_argument("--pcap",default="ieee80211p_rx.pcap")
    p.add_argument("--save-bad-fcs",action='store_true',help='Also save reconstructed bad-FCS frames, marked in Radiotap; never forwarded over UDP')
    p.add_argument("--block-size",type=int,default=65536)
    p.add_argument("--queue-blocks",type=int,default=32)
    t = p.add_argument_group("IEEE 802.11p traffic generator (GUI tab; transmits only when armed)")
    t.add_argument("--traffic-hw-tx",action="store_true",help="Accepted for compatibility; has no effect")
    t.add_argument("--traffic-no-hw-tx",action="store_true",help="Disable the traffic generator entirely")
    t.add_argument("--traffic-ram-mib",type=int,default=512,help="Scenario RAM budget in MiB (64..8192; default 512), also editable in the GUI")
    t.add_argument("--traffic-max-duration",type=float,default=30.,help="Maximum traffic generator session in seconds (<=600)")
    t.add_argument("--traffic-max-tx-gain",type=float,default=0.9,help="Highest normalized tx_gain allowed for the traffic generator")
    t.add_argument("--traffic-max-frames",type=int,default=20000,help="Maximum bursts per traffic generator session")
    args = p.parse_args()
    if not math.isfinite(args.freq) or not 70e6<=args.freq<=6e9:
        p.error('freq must be between 70e6 and 6e9 Hz')
    if not math.isfinite(args.sample_rate) or not 62500<=args.sample_rate<=61.44e6:
        p.error('sample-rate must be between 62500 and 61.44e6 S/s')
    if not math.isfinite(args.rf_bandwidth) or (args.rf_bandwidth!=0 and not 200e3<=args.rf_bandwidth<=56e6):
        p.error('rf-bandwidth must be 0 (auto), or 200e3..56e6 Hz')
    for name in ("rx_gain","tx_gain"):
        if not 0<=getattr(args,name)<=1:
            p.error("gain must be between 0 and 1")
    if not 0<args.amplitude<=1 or not 0<args.threshold<1:
        p.error("amplitude in (0,1], threshold in (0,1)")
    if args.block_size<1024 or args.queue_blocks<1:
        p.error("block-size >=1024 and queue-blocks >=1")
    for port in (args.tx_port,args.rx_port):
        if not 1<=port<=65535:
            p.error("UDP port must be 1..65535")
    if not 64<=args.traffic_ram_mib<=8192:
        p.error("traffic-ram-mib must be in 64..8192 MiB")
    if not 0<args.traffic_max_duration<=600 or not 0<=args.traffic_max_tx_gain<=1 or args.traffic_max_frames<1:
        p.error("traffic-max-duration in (0,600], traffic-max-tx-gain in [0,1], traffic-max-frames >=1")
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    if args.self_test:
        self_test()
    elif (args.gui or args.gui_demo) and not args.no_gui:
        from gui import launch
        launch(args,sys.modules[__name__])
    else:
        run(args)


if __name__ == "__main__":
    main()
