"""Eseguire accanto a ieee80211p_native.py. Senza --tx la prova è offline."""
import argparse
import signal
import time
import sys
import threading
from decimal import Decimal
from types import ModuleType, SimpleNamespace

import os
from pathlib import Path

images = Path(__file__).resolve().parent / "uhd-images"
if not os.environ.get("UHD_IMAGES_DIR") and (images / "usrp_b200_fw.hex").is_file():
    os.environ["UHD_IMAGES_DIR"] = str(images)

import numpy as np
from ieee80211p_native import Radio, make_mpdu, encode

try:
    import deterministic_tx as dt
except ModuleNotFoundError as exc:
    if exc.name != "deterministic_tx":
        raise
    # La versione fornita di Radio.transmit_scenario importa solo queste costanti.
    dt = ModuleType("deterministic_tx")
    dt.BLOCK = 65536
    dt.RING_BLOCKS = 8
    sys.modules[dt.__name__] = dt

fs = 10_000_000
gap_us = 100  # Valore predefinito, modificabile anche con --gap-us
args = SimpleNamespace(
    uhd_library=None, device="type=b200,serial=3288FCB", mode="tx", sample_rate=fs,
    rf_bandwidth=10_000_000, freq=5_860_000_000, lo_offset=0,
    tx_gain=0.85, tx_antenna="TX/RX", rx_antenna="RX2",
)


class Scenario:
    """Compatibile con il ciclo di invio della versione fornita di Radio."""
    duration = float("inf")
    total_samples = sys.maxsize  # Limite provvisorio finché non è noto l'ultimo blocco

    def __init__(self, gap):
        self.frames = tuple(
            np.ascontiguousarray(encode(make_mpdu(i.to_bytes(4, "big") + bytes(996),
                                                  sequence=i), encoding=0, amplitude=0.15),
                                 dtype=np.complex64)
            for i in range(100)
        )
        self.gap = gap
        self.zeros = np.zeros(min(gap, dt.BLOCK), dtype=np.complex64)
        self.stop_at = None
        self.finished_at = None

    def stop(self, *_):
        if self.stop_at is None:
            self.stop_at = time.monotonic()

    def cancelled(self):
        # Anche con durata infinita, limita l'attesa dell'ACK finale.
        now = time.monotonic()
        if self.finished_at is not None and now - self.finished_at > 4:
            raise TimeoutError("Manca la conferma finale UHD")
        return self.stop_at is not None and now - self.stop_at > 6

    def blocks(self, halt):
        index = offset = produced = 0
        # transmit_scenario precarica RING_BLOCKS prima di iniziare a inviare.
        minimum = dt.RING_BLOCKS * dt.BLOCK
        while not halt.is_set():
            block = np.empty(dt.BLOCK, dtype=np.complex64)
            pos = 0
            while pos < len(block):
                frame = self.frames[index]
                period = len(frame) + self.gap
                if offset < len(frame):
                    source = frame[offset:]
                else:
                    source = self.zeros[:period-offset]
                n = min(len(source), len(block)-pos)
                block[pos:pos+n] = source[:n]
                pos += n
                offset += n
                if offset == period:
                    index = (index + 1) % len(self.frames)
                    offset = 0
                # Termina su un frame completo, anche se Ctrl+C arriva nel gap.
                if (self.stop_at is not None and produced + pos >= minimum
                        and (offset == 0 or offset >= len(frame))):
                    # Pubblica il totale PRIMA di accodare il blocco con EOB.
                    self.total_samples = produced + pos
                    self.finished_at = time.monotonic()
                    yield block[:pos]
                    return
            produced += pos
            yield block


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gap-us", type=Decimal, default=Decimal(str(gap_us)))
    parser.add_argument("--tx", action="store_true", help="Trasmetti in banco RF isolato")
    opt = parser.parse_args()
    if not opt.gap_us.is_finite() or not 0 <= opt.gap_us <= sys.maxsize // 10:
        parser.error("Gap non valido")
    samples = opt.gap_us * 10
    if samples != int(samples):
        parser.error("Usa multipli di 0.1 µs")
    scenario = Scenario(int(samples))
    if not opt.tx:
        stream = scenario.blocks(threading.Event())
        block = np.empty(0, np.complex64)
        def take(n, expected=None):
            nonlocal block
            offset = 0
            while offset < n:
                if not len(block):
                    block = next(stream)
                k = min(n-offset, len(block))
                if expected is None:
                    if block[:k].any():
                        raise RuntimeError("Gap errato")
                elif not np.array_equal(block[:k], expected[offset:offset+k]):
                    raise RuntimeError("Frame errato")
                block = block[k:]
                offset += k
        for frame in scenario.frames:
            take(len(frame), frame)
            take(scenario.gap)
        take(len(scenario.frames[0]), scenario.frames[0])
        print("Verificati 100 intervalli, incluso F99 → F0. Radio inattiva.")
        return
    radio = Radio(args)
    previous = signal.signal(signal.SIGINT, scenario.stop)
    try:
        print(f"IFS {opt.gap_us} µs. Premi Ctrl+C per terminare.", flush=True)
        radio.transmit_scenario(scenario, cancelled=scenario.cancelled)
        print("Fine del burst confermata da UHD.")
    finally:
        try:
            radio.close()
        finally:
            signal.signal(signal.SIGINT, previous)


if __name__ == "__main__":
    main()
