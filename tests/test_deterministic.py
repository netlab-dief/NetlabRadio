"""Deterministic planning, continuous UHD metadata and session integration."""
import argparse
import ctypes as C
import dataclasses
import json
from pathlib import Path
import queue
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import deterministic_tx as dt
import gui
import ieee80211p_native as m
import its_traffic as t
from numpy.testing import assert_array_equal
from test_traffic import hw_args

np = m.np


def cfg(**group):
    return t.validate_config({'groups': [dict(t.DEFAULT_GROUP, count=2, model='periodic',
                                              rate_hz=50, **group)]})


def scenario(config=None, seconds=.1, **kw):
    return dt.prepare(config or cfg(), None, seconds, .15, m, 20000, epoch=1.8e9, **kw)


class PlanningTests(unittest.TestCase):
    def test_exact_repeatability_without_file_io(self):
        with patch('builtins.open', side_effect=AssertionError('disk I/O')), \
             patch.object(Path, 'open', side_effect=AssertionError('disk I/O')), \
             patch('tempfile.TemporaryDirectory', side_effect=AssertionError('disk I/O')), \
             patch.object(np, 'memmap', side_effect=AssertionError('disk I/O')):
            a, b = scenario(), scenario()
            self.assertEqual(a.digest, b.digest)
            self.assertEqual(a.describe(), b.describe())
            self.assertEqual([(e.uid, e.offset) for e in a.entries],
                             [(e.uid, e.offset) for e in b.entries])
            for x, y in zip(a.blocks(), b.blocks()):
                assert_array_equal(x, y)
        changed = scenario(t.validate_config(dict(cfg(), seed=2)))
        self.assertNotEqual(a.digest, changed.digest)
        self.assertTrue(all(not e.iq.flags.writeable for e in a.entries))

    def test_stream_boundaries_silence_duration_and_decoding(self):
        a = scenario()
        blocks = list(a.blocks())
        self.assertTrue(all(len(b) == dt.BLOCK for b in blocks[:-1]))
        iq = np.concatenate(blocks)
        self.assertEqual(len(iq), a.total_samples)
        reference = np.zeros(a.total_samples, np.complex64)
        for e in a.entries:
            reference[e.offset:e.offset + len(e.iq)] = e.iq
        assert_array_equal(iq, reference)
        decoded = m.Receiver().feed(iq, 1.)
        records = {f.uid: f for f in a.template.log}
        self.assertEqual([f.psdu for f in decoded], [records[e.uid].psdu for e in a.entries])
        # Force a frame to straddle a render boundary, independent of random phase.
        e = a.entries[0]
        custom = dataclasses.replace(a, entries=(dt.Entry(e.uid, dt.BLOCK - 10, e.iq),))
        rendered = np.concatenate(list(custom.blocks()))
        assert_array_equal(rendered[dt.BLOCK-10:dt.BLOCK-10+len(e.iq)], e.iq)

    def test_overload_queue_priority_and_drops_are_repeatable(self):
        config = t.validate_config({'queue_limit': 1, 'max_wait_ms': 1, 'groups': [
            dict(t.DEFAULT_GROUP, count=10, message='generic', model='periodic',
                 rate_hz=100, encoding=0, size_min=1448, size_max=1448, ac='AC_BK'),
            dict(t.DEFAULT_GROUP, count=1, model='periodic', rate_hz=100, ac='AC_VO')]})
        a, b = scenario(config), scenario(config)
        self.assertEqual(a.digest, b.digest)
        self.assertGreater(a.describe()['dropped'], 0)
        self.assertGreater(a.template.totals['dropped_queue'] + a.template.totals['expired'], 0)
        self.assertGreater(a.template.stations[-1].stats['generated'], 0)
        self.assertTrue(any(f.station == 10 and f.status == 'planned' for f in a.template.log))
        for left, right in zip(a.entries, a.entries[1:]):
            self.assertGreaterEqual(right.offset, left.offset + len(left.iq) + 1100)
        self.assertTrue(all(e.offset + len(e.iq) + 1000 <= a.total_samples for e in a.entries))
        self.assertEqual(a.template.totals['generated'], len(a.entries) + a.describe()['dropped'])
        self.assertEqual(len(a.template.ready), 0)
        self.assertEqual([f.status for f in a.template.log], [f.status for f in b.template.log])

    def test_budget_frame_cap_log_truncation_and_cancel(self):
        with self.assertRaisesRegex(ValueError, 'RAM budget'):
            scenario(ram_limit=dt.STREAM_RESERVE)
        with self.assertRaisesRegex(ValueError, 'maximum number'):
            dt.prepare(cfg(), None, .1, .15, m, 1, epoch=1.8e9)
        config = t.validate_config(dict(cfg(), log_limit=1))
        with self.assertRaisesRegex(ValueError, 'log limit'):
            scenario(config)
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(InterruptedError):
            scenario(cancel=cancel)
        a = scenario()
        with self.assertRaises(InterruptedError):
            next(a.blocks(cancel))

    def test_reported_1050_hz_load_fits_default_budget_for_ten_seconds(self):
        config = t.validate_config({'groups':[
            dict(t.DEFAULT_GROUP,name='vehicles',count=10,model='periodic',rate_hz=94),
            dict(t.DEFAULT_GROUP,name='RSU',count=1,model='periodic',rate_hz=100,station_type=15,speed_mps=0),
            dict(t.DEFAULT_GROUP,name='bus',count=1,model='periodic',rate_hz=10,station_type=6)]})
        a = dt.prepare(config,None,10,.3,m,20000,epoch=1.8e9)
        self.assertEqual(a.template.totals['generated'],10500)
        self.assertEqual(len(a.entries),10500)
        self.assertEqual(a.describe()['dropped'],0)
        self.assertLess(a.ram_bytes,256*1024**2)
        self.assertGreater(a.ram_bytes,sum(e.iq.nbytes for e in a.entries))

    def test_budget_message_breakdown_and_budget_does_not_change_waveform(self):
        with self.assertRaisesRegex(ValueError, 'at least .*limit .*IQ .*records .*buffers'):
            scenario(ram_limit=dt.STREAM_RESERVE)
        a = scenario(ram_limit=64*1024**2)
        b = scenario(ram_limit=1024*1024**2)
        self.assertEqual(a.digest,b.digest)
        self.assertEqual(a.ram_bytes,b.ram_bytes)

    def test_fractional_duration_and_arrivals_round_up_to_samples(self):
        a = scenario(seconds=.10000001)
        self.assertEqual(a.total_samples, 1_000_001)
        records = {f.uid: f for f in a.template.log}
        self.assertTrue(all((e.offset - 100) * 100 >= records[e.uid].gen_ns for e in a.entries))
        self.assertEqual(sum(len(x) for x in a.blocks()), a.total_samples)

    def test_sparse_silence_and_runtime_clone_are_bounded(self):
        a = scenario(t.validate_config({'groups': [
            dict(t.DEFAULT_GROUP, count=1, model='periodic', rate_hz=.01)]}), seconds=30)
        self.assertLess(a.ram_bytes, 16 * 1024**2)
        self.assertEqual(a.total_samples, 300_000_000)
        x, y = a.new_run(), a.new_run()
        x.totals['transmitted'] = 999
        self.assertEqual(y.totals['transmitted'], 0)
        self.assertEqual(a.template.totals['transmitted'], 0)


class StreamAPI:
    """Fake the C API, copying submitted samples and preserving metadata flags."""
    def __init__(self, event=0, short=False, ack=True, cancel=None):
        self.metadata = {}
        self.events = queue.Queue()
        self.sends = []
        self.event, self.short, self.ack = event, short, ack
        self.cancel = cancel
        self.next_id = 100
        self.freed = []

    def call(self, name, *a):
        if name == 'tx_metadata_make':
            out, timed, secs, frac, sob, eob = a
            self.next_id += 1
            self.metadata[self.next_id] = (timed, secs, frac, sob, eob)
            C.cast(out, C.POINTER(C.c_void_p))[0] = self.next_id
        elif name == 'tx_metadata_free':
            self.freed.append(C.cast(a[0], C.POINTER(C.c_void_p))[0])
        elif name == 'usrp_get_time_now':
            C.cast(a[-2], C.POINTER(C.c_int64))[0] = 100
            C.cast(a[-1], C.POINTER(C.c_double))[0] = .8
        elif name == 'tx_streamer_send':
            _, pointers, size, md, _, out = a
            handle = C.cast(md, C.POINTER(C.c_void_p))[0]
            meta = self.metadata[handle]
            raw = C.string_at(pointers[0], size * 8)
            self.sends.append((meta, np.frombuffer(raw, np.complex64).copy()))
            C.cast(out, C.POINTER(C.c_size_t))[0] = size // 2 if self.short and size else size
            if len(self.sends) == 1:
                if self.event:
                    self.events.put(self.event)
                if self.cancel:
                    self.cancel.set()
            if meta[-1] and self.ack:
                self.events.put(1)
        elif name == 'tx_streamer_recv_async_msg':
            try:
                self.current = self.events.get(timeout=a[-2])
                valid = True
            except queue.Empty:
                valid = False
            C.cast(a[-1], C.POINTER(C.c_bool))[0] = valid
        elif name == 'async_metadata_event_code':
            C.cast(a[-1], C.POINTER(C.c_int))[0] = self.current
        else:
            raise AssertionError(name)


def radio(api):
    r = object.__new__(m.Radio)
    r.api = api
    r.usrp, r.tx, r.asyncmd = C.c_void_p(1), C.c_void_p(2), C.c_void_p(3)
    return r


class StreamingTests(unittest.TestCase):
    def test_hardware_start_continuity_single_eob_and_final_ack(self):
        a, api = scenario(seconds=.3), StreamAPI()
        r = radio(api)
        scheduled = []
        start = r.transmit_scenario(a, lambda: False, lambda *x: scheduled.append(x))
        self.assertAlmostEqual(start, 101.3)
        self.assertEqual(scheduled[0][0], start)
        self.assertEqual(sum(bool(md[0]) for md, _ in api.sends), 1)
        self.assertEqual(sum(bool(md[3]) for md, _ in api.sends), 1)
        self.assertEqual(sum(bool(md[4]) for md, _ in api.sends), 1)
        self.assertTrue(api.sends[0][0][3])
        self.assertTrue(api.sends[-1][0][4])
        actual = np.concatenate([iq for _, iq in api.sends])
        assert_array_equal(actual, np.concatenate(list(a.blocks())))
        self.assertEqual(len(api.freed), len(api.metadata))
        self.assertTrue(all(not t.is_alive() for t in r.scenario_threads))
        # Same prepared scenario produces byte-identical samples on a second run.
        api.sends.clear()
        r.transmit_scenario(a, lambda: False)
        assert_array_equal(actual, np.concatenate([iq for _, iq in api.sends]))

    def test_tiny_single_block_has_timed_sob_and_eob(self):
        a = dataclasses.replace(scenario(), total_samples=100, entries=())
        api = StreamAPI()
        radio(api).transmit_scenario(a, lambda: False)
        self.assertEqual(len(api.sends), 1)
        self.assertEqual(api.sends[0][0], (True, 101, .30000000000000004, True, True))

    def test_async_errors_short_send_and_stop_invalidate_and_cleanup(self):
        a = scenario()
        for api in [StreamAPI(event=2), StreamAPI(event=4), StreamAPI(event=8),
                    StreamAPI(short=True)]:
            with self.subTest(event=api.event, short=api.short):
                r = radio(api)
                with self.assertRaises(RuntimeError):
                    r.transmit_scenario(a, lambda: False)
                self.assertTrue(all(not t.is_alive() for t in r.scenario_threads))
                self.assertTrue(any(md[-1] for md, _ in api.sends))
        cancel = threading.Event()
        api = StreamAPI(cancel=cancel)
        with self.assertRaises(InterruptedError):
            radio(api).transmit_scenario(a, cancel.is_set)
        self.assertTrue(api.sends[-1][0][-1])

    def test_missing_ack_latches_fault_and_blocks_subsequent_tx(self):
        a = dataclasses.replace(scenario(), total_samples=100, entries=())
        r = radio(StreamAPI(ack=False))
        with self.assertRaisesRegex(RuntimeError, 'ACK missing'):
            r.transmit_scenario(a, lambda: False)
        self.assertTrue(r.tx_fault)
        with self.assertRaisesRegex(RuntimeError, 'TX fault'):
            r.transmit_scenario(a, lambda: False)
        with self.assertRaisesRegex(RuntimeError, 'TX fault'):
            r.transmit(np.zeros(10, np.complex64))


class SessionTests(unittest.TestCase):
    def wait(self, c):
        c.thread.join(5)
        self.assertFalse(c.running())

    def controller(self):
        state = dict(running=True, ready=True, mode='tx', applied=dict(
            sample_rate=10e6, tx_gain=.5, amplitude=.15, freq=5860e6))
        c = t.TrafficController(m, lambda: state)
        c.configure(cfg())
        return c, state

    def test_prepare_offline_repeat_confirm_and_preserve_iq(self):
        c, state = self.controller()
        state['running'] = state['ready'] = False
        c.prepare(.1)
        self.wait(c)
        self.assertEqual(c.state, 'ready')
        a = c.scenario
        with self.assertRaises(ValueError):
            c.start(t.HW_ACK, .1, 'deterministic')
        state['running'] = state['ready'] = True
        for _ in range(2):
            c.start(t.HW_ACK, .1, 'deterministic')
            self.assertIs(c.next_scenario(), a)
            self.assertIsNone(c.next_scenario())
            self.assertIsNone(c.next_burst(.001))
            c.scenario_scheduled(123., time.monotonic())
            self.assertEqual(c.gen.totals['transmitted'], 0)
            with self.assertRaises(ValueError):
                c.configure(cfg())
            c.finish_scenario()
            self.wait(c)
            s = c.snapshot()
            self.assertTrue(s['run_valid'])
            self.assertEqual(s['summary']['transmitted'], len(a.entries))
            self.assertIs(c.scenario, a)
            self.assertTrue(all(f.status == 'planned' for f in a.template.log if f.uid in {e.uid for e in a.entries}))
            body = json.loads(c.export('summary.json')[0])
            self.assertEqual(body['scheduled_unix'], 123.)
            self.assertEqual(body['schedule'][0]['preamble_sample'], a.entries[0].offset)
        c.configure(cfg())
        self.assertIsNone(c.scenario)
        self.assertIsNone(c.snapshot()['scenario'])

    def test_amplitude_duration_pending_settings_and_failed_run(self):
        c, state = self.controller()
        c.prepare(.1)
        self.wait(c)
        with self.assertRaisesRegex(ValueError, 'Duration changed'):
            c.start(t.HW_ACK, .2, 'deterministic')
        state['applied']['amplitude'] = .2
        with self.assertRaisesRegex(ValueError, 'Amplitude changed'):
            c.start(t.HW_ACK, .1, 'deterministic')
        state['applied']['amplitude'] = .15
        state['settings_pending'] = True
        with self.assertRaisesRegex(ValueError, 'pending'):
            c.start(t.HW_ACK, .1, 'deterministic')
        state['settings_pending'] = False
        c.start(t.HW_ACK, .1, 'deterministic')
        c.next_scenario()
        c.finish_scenario(RuntimeError('underflow'))
        self.wait(c)
        self.assertFalse(c.run_valid)
        progress = c.snapshot()['progress']
        self.assertEqual(c.snapshot()['progress'], progress)
        self.assertEqual(c.gen.totals['transmitted'], 0)
        self.assertTrue(c.scenario)
        self.assertFalse(any(f.status == 'planned' for f in c.gen.log))

    def test_stop_before_claim_and_cancel_preparation(self):
        c, _ = self.controller()
        c.prepare(.1)
        self.wait(c)
        c.start(t.HW_ACK, .1, 'deterministic')
        c.stop()
        self.wait(c)
        self.assertFalse(c.active)
        self.assertFalse(c.run_valid)
        self.assertEqual(c.state, 'stopped')
        entered, release = threading.Event(), threading.Event()
        def blocked(*args, **kw):
            entered.set()
            release.wait(2)
            raise InterruptedError('cancelled')
        with patch.object(dt, 'prepare', blocked):
            c.prepare(.1)
            self.assertTrue(entered.wait(2))
            c.stop()
            release.set()
            self.wait(c)
            self.assertEqual(c.state, 'stopped')
            self.assertIsNone(c.scenario)

    def test_real_tx_worker_repeats_scenario_and_excludes_udp(self):
        c = gui.Control(hw_args(), m)
        captured = []
        entered, release, udp_seen = threading.Event(), threading.Event(), threading.Event()
        class FakeRadio:
            def __init__(self, _):
                self.rx, self.tx = None, True
            def transmit_scenario(self, prepared, cancelled, scheduled):
                scheduled(123., time.monotonic())
                entered.set()
                if not release.wait(2):
                    raise RuntimeError('test did not release TX')
                captured.append(np.concatenate(list(prepared.blocks())))
                return 123.
            def transmit(self, iq, padding=(100, 1000)):
                raise AssertionError('UDP interfered with scenario')
            def close(self):
                pass
        def recv(_):
            if entered.is_set() and not udp_seen.is_set():
                udp_seen.set()
                return b'UDP must not transmit', ('127.0.0.1', 42)
            time.sleep(.005)
            raise m.socket.timeout
        with patch.object(m, 'Radio', FakeRadio), patch.object(m.socket, 'socket') as sock:
            sock.return_value.recvfrom.side_effect = recv
            c.start()
            try:
                deadline = time.monotonic() + 3
                while not c.is_ready and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertTrue(c.is_ready)
                c.traffic.configure(cfg())
                c.traffic.prepare(.1)
                self.wait(c.traffic)
                for i in range(2):
                    entered.clear()
                    release.clear()
                    c.traffic.start(t.HW_ACK, .1, 'deterministic')
                    self.assertTrue(entered.wait(2))
                    if i == 0:
                        self.assertTrue(udp_seen.wait(2))
                    with self.assertRaises(ValueError):
                        c.configure({'freq': 5870e6})
                    release.set()
                    self.wait(c.traffic)
                    self.assertTrue(c.traffic.run_valid, c.traffic.error)
                assert_array_equal(captured[0], captured[1])
                self.assertEqual(c.traffic.gen.totals['transmitted'], len(c.traffic.scenario.entries))
                self.assertFalse(c.error)
            finally:
                release.set()
                c.close()

    def test_configurable_ram_budget_rejects_bad_values_and_active_changes(self):
        c, _ = self.controller()
        for value in (0,63,8193,True,128.5,float('nan'),'1024'):
            with self.subTest(value=value),self.assertRaises(ValueError):
                c.set_ram_budget(value)
        self.assertEqual(c.limits['ram_mib'],512)
        c.set_ram_budget(1024)
        self.assertEqual(c.snapshot()['limits']['ram_mib'],1024)
        c.prepare(.1)
        self.wait(c)
        prepared = c.scenario
        c.set_ram_budget(64)
        self.assertIs(c.scenario,prepared)
        c.start(t.HW_ACK,.1,'deterministic')
        c.next_scenario()
        with self.assertRaisesRegex(ValueError,'Stop'):
            c.set_ram_budget(128)
        c.finish_scenario()
        self.wait(c)
        self.assertTrue(c.run_valid)

    def test_lowering_budget_checks_reservation_before_cloning_a_run(self):
        c, _ = self.controller()
        c.prepare(.1)
        self.wait(c)
        c.scenario = dataclasses.replace(c.scenario,ram_bytes=65*1024**2)
        c.set_ram_budget(64)
        with self.assertRaisesRegex(ValueError,'RAM budget'):
            c.start(t.HW_ACK,.1,'deterministic')
        self.assertFalse(c.active)

    def test_control_rejects_radio_edits_during_scenario(self):
        c = gui.Control(hw_args(gui_demo=False), m)
        c.traffic.active = True
        c.traffic.mode = 'deterministic'
        with self.assertRaisesRegex(ValueError, 'Stop the deterministic'):
            c.configure({'tx_gain': .3})
        self.assertTrue(c.commands.empty())
        c.traffic.active = False
        c.close()


if __name__ == '__main__':
    unittest.main()
