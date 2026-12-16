"""IEEE 802.11p traffic generator: frames, traffic models, priority queue, replay, safeguards."""
import argparse
import json
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ieee80211p_native as m
import gui
import its_traffic as t

np = m.np
G = t.DEFAULT_GROUP


def config(groups, **extra):
    return t.validate_config(dict(groups=[dict(G, **g) for g in groups], **extra))


def generate(groups, seconds, trace=None, **extra):
    """Traffic processes only, no radio: frames generated in [0, seconds)."""
    gen = t.Generator(t.validate_config(dict(groups=[dict(G, **g) for g in groups], **extra), trace),
                      trace, epoch=1.8e9)
    gen.generate_until(int(seconds * 1e9) - 1)
    return gen


def radiotap_pcap(frames):
    out = struct.pack('<IHHIIII', 0xa1b2c3d4, 2, 4, 0, 0, 65535, 127)
    for ts, mpdu in frames:
        packet = struct.pack('<BBHIB', 0, 0, 9, 0x2, 0x10) + mpdu
        out += struct.pack('<IIII', int(ts), int(ts % 1 * 1e6), len(packet), len(packet)) + packet
    return out


class FrameTests(unittest.TestCase):
    def test_phy_tables_and_airtime_match_existing_encoder(self):
        self.assertEqual(t.DBPS, tuple(r[1] for r in m.RATES))
        for encoding in range(8):
            for length in (28, 127, 500, 1530):
                psdu = bytes(length - 4) + b'\0' * 4
                samples = len(m.encode(psdu, encoding))
                self.assertEqual(t.airtime_ns(length, encoding), samples * 100)

    def test_generated_frames_decode_through_existing_receiver(self):
        sim = generate([{'count': 2}, {'count': 1, 'message': 'generic', 'model': 'periodic',
                                       'rate_hz': 5, 'size_min': 700, 'size_max': 700, 'encoding': 7}], 2)
        frames = sim.log[:6] + [f for f in sim.log if len(f.psdu) > 700][:1]
        for frame in frames:
            iq = np.r_[np.zeros(300), m.encode(frame.psdu, frame.encoding, frame.seed), np.zeros(800)]
            decoded = m.Receiver().feed(iq.astype(np.complex64), 1.)
            self.assertEqual([d.psdu for d in decoded], [frame.psdu])
            self.assertTrue(m.check_fcs(frame.psdu))

    def test_frame_layers_identity_and_no_dcc_fields(self):
        sim = generate([{'count': 3}], 1.5)
        frame = sim.log[0]
        station = sim.stations[frame.station]
        psdu = frame.psdu
        self.assertEqual(psdu[:2], b'\x88\x00')                 # QoS Data
        self.assertEqual(psdu[4:10], t.BROADCAST)
        self.assertEqual(psdu[10:16], station.mac)
        self.assertEqual(psdu[16:22], t.BROADCAST)               # OCB wildcard BSSID
        self.assertEqual(psdu[24] & 7, t.AC_UP['AC_BE'])
        body = psdu[26:-4]
        self.assertEqual(body[:8], t.LLC_SNAP_GN)
        gn = body[8:48]
        self.assertEqual(gn[0], 0x11)
        self.assertEqual(gn[5], 0x50)                            # TSB / SHB
        self.assertEqual(gn[12 + 2:12 + 8], station.mac)         # GN_ADDR MID
        self.assertEqual(gn[36:40], b'\0' * 4)                   # SHB media-dependent: no DCC
        self.assertEqual(struct.unpack('>H', body[48:50])[0], 2001)
        self.assertEqual(struct.unpack('>I', body[54:58])[0], station.station_id)

    def test_station_mac_and_id_are_unique_and_locally_administered(self):
        sim = t.Generator(config([{'count': 300}, {'count': 200, 'model': 'periodic'}]))
        macs = [s.mac for s in sim.stations]
        self.assertEqual(len(set(macs)), 500)
        self.assertEqual(len({s.station_id for s in sim.stations}), 500)
        self.assertTrue(all(mac[0] & 2 and not mac[0] & 1 for mac in macs))

    @unittest.skipUnless(shutil.which('tshark'), 'tshark not installed')
    def test_wireshark_decodes_every_frame_without_warnings(self):
        sim = generate([{'count': 8}, {'count': 2, 'station_type': 15, 'model': 'periodic', 'rate_hz': 2,
                                       'speed_mps': 0},
                        {'count': 2, 'message': 'generic', 'model': 'poisson', 'rate_hz': 20,
                         'size_min': 0, 'size_max': 1448}], 6)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'x.pcap'
            path.write_bytes(t.pcap_bytes(sim, m, 'generated'))
            problems = subprocess.run(['tshark', '-r', str(path), '-Y',
                                       '_ws.malformed || _ws.expert.severity >= warning'],
                                      capture_output=True, text=True, check=True).stdout
            self.assertEqual(problems.strip(), '')
            fields = subprocess.run(['tshark', '-r', str(path), '-T', 'fields', '-e', 'wlan.fcs.status',
                                     '-e', 'btpb.dstport', '-e', 'its.stationId'],
                                    capture_output=True, text=True, check=True).stdout.splitlines()
        self.assertEqual(len(fields), sim.totals['generated'])
        cams = [f.split('\t') for f in fields if '\t2001\t' in f]
        self.assertTrue(cams)
        self.assertTrue(all(c[0] == '2' for c in (f.split('\t') for f in fields)))
        ids = {int(c[2]) for c in cams}
        self.assertEqual(ids, {s.station_id for s in sim.stations if s.message == 'cam'})


class TrafficModelTests(unittest.TestCase):
    def test_periodic_and_poisson_rates(self):
        sim = generate([{'count': 4, 'model': 'periodic', 'rate_hz': 10, 'message': 'generic'},
                        {'count': 4, 'model': 'poisson', 'rate_hz': 10, 'message': 'generic'}], 60)
        rows = sim.station_rows()
        for row in rows[:4]:
            self.assertIn(row['generated'], (599, 600, 601))
        poisson = sum(r['generated'] for r in rows[4:])
        self.assertLess(abs(poisson - 2400), 5 * 2400 ** .5)

    def test_station_processes_are_independent_of_other_stations(self):
        a = generate([{'count': 2, 'model': 'poisson', 'message': 'generic'}], 5)
        b = generate([{'count': 2, 'model': 'poisson', 'message': 'generic'},
                      {'count': 20, 'model': 'poisson', 'rate_hz': 50, 'message': 'generic'}], 5)
        times = lambda sim, i: [f.gen_ns for f in sim.log if f.station == i]
        self.assertEqual(times(a, 0), times(b, 0))
        self.assertEqual(times(a, 1), times(b, 1))

    def test_etsi_cam_generation_intervals(self):
        sim = generate([{'count': 10, 'speed_mps': 14}, {'count': 2, 'station_type': 15, 'speed_mps': 0}], 30)
        for s in sim.stations:
            gen = [f.gen_ns for f in sim.log if f.station == s.idx]
            gaps = np.diff(gen) / 1e6
            self.assertTrue(np.all(gaps >= 100 - 1e-6) and np.all(gaps <= 1000 + 1e-6), s.idx)
            self.assertTrue(np.all(np.isclose(gaps % 100, 0) | np.isclose(gaps % 100, 100)))
            if s.group['station_type'] == 15:
                self.assertTrue(np.allclose(gaps, 1000))
        moving = [r['generation_rate_hz'] for r in sim.station_rows()[:10]]
        self.assertTrue(all(1.5 < rate <= 10 for rate in moving))

    def test_cam_low_frequency_container_every_500_ms(self):
        sim = generate([{'count': 1, 'model': 'periodic', 'rate_hz': 10}], 3)
        sizes = [len(f.psdu) for f in sim.log]
        self.assertEqual(len(sizes), 30)
        large = [i for i, size in enumerate(sizes) if size > min(sizes)]
        self.assertEqual(np.diff(large).tolist(), [5] * (len(large) - 1))

    def test_workload_levels(self):
        w = t.Workload({'kind': 'step', 'target': 'stations', 'steps': [[0, .25], [10, 1.]],
                        'start': 0, 'end': 1, 'ramp_s': 1}, 8)
        self.assertEqual((w.active(5e9), w.active(10e9)), (2, 8))
        r = t.Workload({'kind': 'ramp', 'target': 'rate', 'steps': [[0, 1]], 'start': 1, 'end': 3,
                        'ramp_s': 10}, 4)
        self.assertEqual((r.level(0), r.level(5e9), r.level(20e9)), (1, 2, 3))
        self.assertEqual(r.active(5e9), 4)

    def test_step_workload_scales_generation(self):
        sim = generate([{'count': 20, 'model': 'periodic', 'rate_hz': 10, 'message': 'generic'}], 20,
                       workload={'kind': 'step', 'target': 'rate', 'steps': [[0, 1], [10, 3]]})
        rows = sim.series_rows(2)
        self.assertAlmostEqual(rows[0]['generation_rate_hz'], 200, delta=4)
        self.assertAlmostEqual(rows[1]['generation_rate_hz'], 600, delta=25)


class QueueTests(unittest.TestCase):
    def test_access_category_priority_then_generation_order(self):
        gen = generate([{'count': 2, 'message': 'generic', 'model': 'periodic', 'rate_hz': 20, 'ac': ac}
                        for ac in ('AC_BK', 'AC_BE', 'AC_VI', 'AC_VO')], 1)
        out = []
        while (frame := gen.pop_ready(gen.now, 10**12)) is not None:
            out.append((t.AC_RANK[gen.stations[frame.station].ac], frame.gen_ns, frame.uid))
        self.assertEqual(len(out), gen.totals['generated'])
        self.assertEqual(out, sorted(out))
        self.assertTrue(all(len(s.queue) == 0 for s in gen.stations))

    def test_frames_waiting_longer_than_max_wait_expire(self):
        gen = generate([{'count': 1, 'message': 'generic', 'model': 'periodic', 'rate_hz': 10}], 1)
        n = gen.totals['generated']
        frame = gen.pop_ready(gen.now, 250_000_000)
        self.assertGreaterEqual(gen.now - frame.gen_ns, 0)
        self.assertLessEqual(gen.now - frame.gen_ns, 250_000_000)
        self.assertEqual(gen.totals['expired'], sum(1 for f in gen.log if gen.now - f.gen_ns > 250_000_000))
        self.assertEqual(gen.station_rows()[0]['expired'], gen.totals['expired'])
        gen.flush()
        self.assertEqual(gen.totals['expired'] + gen.totals['not_sent'] + 1, n)

    def test_queue_limit_drops_and_counts_add_up(self):
        gen = generate([{'count': 3, 'message': 'generic', 'model': 'periodic', 'rate_hz': 50}], 1, queue_limit=4)
        self.assertEqual(gen.totals['dropped_queue'], gen.totals['generated'] - 12)
        self.assertEqual(max(r['queued'] for r in gen.station_rows()), 4)
        gen.flush()
        summary = gen.summary()
        self.assertEqual(summary['generated'], summary['dropped'] + summary['transmitted'])
        self.assertEqual(sum(row['dropped'] for row in gen.series_rows()), summary['dropped'])


class ReplayTests(unittest.TestCase):
    def test_pcap_roundtrip_and_trace_replay_preserves_timing_and_payloads(self):
        sim = generate([{'count': 3}], 4)
        data = t.pcap_bytes(sim, m, 'generated')
        frames, info = t.read_trace(data)
        self.assertEqual(len(frames), len(sim.log))
        self.assertEqual(frames[0].msdu, sim.log[0].psdu[26:-4])
        trace = t.Trace(data)
        mac = t.format_mac(sim.stations[1].mac)
        replay = generate([dict(message='pcap', model='trace', trace_source=mac, mac=mac)], 4, trace,
                          trace_loop=False)
        original = [f for f in sim.log if f.station == 1]
        self.assertEqual([f.psdu[26:-4] for f in replay.log], [f.psdu[26:-4] for f in original])
        offsets = lambda fs: [round((f.gen_ns - fs[0].gen_ns) / 1e3) for f in fs]
        self.assertEqual(offsets(replay.log), offsets(original))
        self.assertTrue(all(f.psdu[10:16] == sim.stations[1].mac for f in replay.log))

    def test_trace_speed_and_loop(self):
        mpdus = [t.qos_data_mpdu(b'\x02' + bytes(5), i, 0, t.LLC_SNAP_GN + bytes(20)) for i in range(4)]
        trace = t.Trace(radiotap_pcap([(100 + .1 * i, mp) for i, mp in enumerate(mpdus)]))
        sim = generate([dict(message='pcap', model='trace')], 1, trace, trace_speed=2., trace_loop=True)
        gaps = np.diff([f.gen_ns for f in sim.log]) / 1e6
        self.assertTrue(np.allclose(gaps, 50, atol=.01))
        self.assertGreaterEqual(len(sim.log), 20)

    def test_pcapng_ethernet_geonetworking_and_skips(self):
        def block(kind, body):
            body += b'\0' * (-len(body) % 4)
            return struct.pack('<II', kind, len(body) + 12) + body + struct.pack('<I', len(body) + 12)
        shb = block(0x0a0d0d0a, struct.pack('<IHHq', 0x1a2b3c4d, 1, 0, -1))
        idb = block(1, struct.pack('<HHI', 1, 0, 0) + struct.pack('<HHB', 9, 1, 3) + b'\0' * 3 + b'\0' * 4)
        eth = bytes(6) + b'\x02\x00\x00\x00\x00\x07' + b'\x89\x47' + b'GN-payload'
        ip = bytes(6) + b'\x02\x00\x00\x00\x00\x08' + b'\x08\x00' + b'ip'
        def epb(ms, packet):
            return block(6, struct.pack('<IIIII', 0, 0, ms, len(packet), len(packet)) + packet)
        frames, info = t.read_trace(shb + idb + epb(1000, eth) + epb(1500, ip) + epb(2250, eth))
        self.assertEqual(len(frames), 2)
        self.assertAlmostEqual(frames[1].time_s - frames[0].time_s, 1.25)
        self.assertEqual(frames[0].msdu, t.LLC_SNAP_GN + b'GN-payload')
        self.assertEqual(info['skipped'], {'Ethernet frame is not GeoNetworking': 1})


class ValidationTests(unittest.TestCase):
    def test_invalid_configurations_are_rejected(self):
        bad = [{'groups': [dict(G, message='generic', model='etsi_cam')]},
               {'groups': [dict(G, count=400), dict(G, count=200)]},
               {'mac_prefix': '03:00:00'}, {'mac_prefix': '00:11:00'},
               {'groups': [dict(G, mac='02:00:00:00:00:01'), dict(G, mac='02:00:00:00:00:01')]},
               {'groups': [dict(G, count=2, mac='02:00:00:00:00:01')]},
               {'groups': [dict(G, message='pcap', model='trace')]},
               {'workload': {'kind': 'step', 'steps': [[0, 1], [0, 2]]}},
               {'workload': {'kind': 'ramp', 'target': 'stations', 'end': 2}},
               {'unknown': 1}, {'groups': [dict(G, rate_hz=float('nan'))]},
               {'groups': [dict(G, size_min=10, size_max=5)]}, {'max_wait_ms': 0},
               {'groups': [dict(G, ac='AC_XX')]}]
        for item in bad:
            with self.assertRaises(ValueError, msg=item):
                t.validate_config(item)

    def test_defaults_are_valid_and_need_a_running_radio(self):
        cfg = t.validate_config({})
        self.assertEqual(cfg['workload']['kind'], 'static')
        self.assertNotIn('duration_s', cfg)
        controller = t.TrafficController(m)
        self.assertIn('Start the radio first', controller.refusal())
        with self.assertRaisesRegex(ValueError, 'radio'):
            controller.start(t.HW_ACK, 1.)
        self.assertIn('--traffic-no-hw-tx', t.TrafficController(m, enabled=False).refusal())
        for removed in ('duration_s', 'eifs_after_collision', 'hw_collision_policy', 'synthetic_noise_dbfs'):
            with self.assertRaises(ValueError):
                t.validate_config({removed: 1})


class OccupancyTests(unittest.TestCase):
    def test_energy_detection_duty_cycle(self):
        rng = np.random.default_rng(1)
        iq = (rng.normal(size=200000) + 1j * rng.normal(size=200000)) * 1e-4
        iq[:60000] += .1
        meter = t.OccupancyMeter()
        meter.feed(iq.astype(np.complex64), 10e6, now=0)
        self.assertAlmostEqual(meter.snapshot(now=0)['occupancy'], .3, places=2)


def hw_args(**extra):
    a = argparse.Namespace(tx_gain=.3, rx_gain=.75, sample_rate=10e6, lo_offset=0, freq=5860e6, encoding=3,
                           chan_est=0, gui_demo=False, tx_host='127.0.0.1',
                           tx_port=52001, rx_host='127.0.0.1', rx_port=51001, pcap='unused.pcap',
                           src=bytes.fromhex('04e548203bc8'), dst=b'\xff' * 6, bssid=b'\xff' * 6,
                           amplitude=.15, threshold=.72, mode='tx', queue_blocks=4, block_size=4096,
                           rx_payload_only=False, traffic_max_duration=5.,
                           traffic_max_tx_gain=.5, traffic_max_frames=1000)
    for k, v in extra.items():
        setattr(a, k, v)
    return a


class HardwareTests(unittest.TestCase):
    def run_radio(self, a, body, burst_s=.001):
        bursts = []
        class FakeRadio:
            def __init__(self, _):
                self.rx = None
                self.tx = True
            def transmit(self, iq, padding=(100, 1000)):
                time.sleep(burst_s)
                bursts.append(np.asarray(iq).copy())
            def reconfigure(self, args, changed):
                pass
            def close(self):
                pass
        def recv(_):
            time.sleep(.05)
            raise m.socket.timeout
        c = gui.Control(a, m)
        with patch.object(m, 'Radio', FakeRadio), patch.object(m.socket, 'socket') as sock:
            sock.return_value.recvfrom.side_effect = recv
            c.start()
            try:
                deadline = time.monotonic() + 3
                while not c.snapshot()['ready'] and time.monotonic() < deadline:
                    time.sleep(.01)
                body(c)
            finally:
                c.close()
        return c, bursts

    def wait(self, c, seconds=6):
        deadline = time.monotonic() + seconds
        while c.traffic.running() and time.monotonic() < deadline:
            time.sleep(.02)

    def test_session_transmits_frames_at_generation_time_through_existing_phy(self):
        def body(c):
            with self.assertRaisesRegex(ValueError, 'Confirmation'):
                c.traffic.start('yes', 1)
            with self.assertRaisesRegex(ValueError, 'duration'):
                c.traffic.start(t.HW_ACK, 60)
            c.traffic.configure({'groups': [dict(G, count=3, model='periodic', rate_hz=10)]})
            c.traffic.start(t.HW_ACK, 1.)
            self.wait(c)
        c, bursts = self.run_radio(hw_args(), body)
        s = c.traffic.snapshot()
        sent = [f for f in c.traffic.gen.log if f.status == 'transmitted']
        self.assertEqual(s['state'], 'completed')
        self.assertGreaterEqual(len(sent), 27)
        self.assertEqual(len(bursts), len(sent))
        self.assertEqual(s['summary']['transmitted'], len(sent))
        self.assertEqual(s['summary']['generated'], len(sent) + s['summary']['dropped'])
        decoded = m.Receiver().feed(np.r_[np.zeros(200), bursts[0], np.zeros(800)].astype(np.complex64), 1.)
        self.assertEqual(decoded[0].psdu, sent[0].psdu)
        self.assertTrue(all(0 <= f.delay_ms < 50 for f in sent), max(f.delay_ms for f in sent))
        self.assertEqual(c.counters.get('traffic_tx'), len(sent))
        self.assertEqual(c.counters.get('tx'), 0)
        pcap = c.traffic.export('transmitted.pcap')[0]
        frames, _ = t.read_trace(pcap)
        self.assertEqual([f.msdu for f in frames], [f.psdu[26:-4] for f in sorted(sent, key=lambda f: f.tx_unix)])
        self.assertEqual(sum(r['transmitted'] for r in s['stations']), len(sent))

    def test_busy_radio_serves_higher_access_category_first(self):
        # 20 ms per burst: at most ~50 bursts/s for 20 VO + 60 BK frames/s offered.
        def body(c):
            c.traffic.configure({'max_wait_ms': 10000, 'queue_limit': 1024, 'groups': [
                dict(G, count=3, message='generic', model='periodic', rate_hz=20, ac='AC_BK'),
                dict(G, count=1, message='generic', model='periodic', rate_hz=20, ac='AC_VO')]})
            c.traffic.start(t.HW_ACK, 2.)
            self.wait(c)
        c, bursts = self.run_radio(hw_args(), body, burst_s=.02)
        rows = c.traffic.snapshot()['stations']
        bk, vo = rows[:3], rows[3]
        self.assertGreaterEqual(vo['transmitted'], vo['generated'] - 1)
        self.assertLess(vo['max_delay_ms'], 60)
        self.assertLess(sum(r['transmitted'] for r in bk), .8 * sum(r['generated'] for r in bk))
        self.assertGreater(max(r['max_delay_ms'] for r in bk), 2 * vo['max_delay_ms'])

    def test_step_workload_changes_the_transmitted_rate(self):
        def body(c):
            c.traffic.configure({'groups': [dict(G, count=10, message='generic', model='periodic', rate_hz=10)],
                                 'workload': {'kind': 'step', 'target': 'rate', 'steps': [[0, 1], [1, 3]]}})
            c.traffic.start(t.HW_ACK, 2.)
            self.wait(c)
        c, bursts = self.run_radio(hw_args(), body)
        rows = c.traffic.gen.series_rows()
        first = sum(r['transmitted'] for r in rows[:10])
        second = sum(r['transmitted'] for r in rows[10:20])
        self.assertAlmostEqual(first, 100, delta=8)
        self.assertAlmostEqual(second, 300, delta=20)
        self.assertEqual(c.traffic.snapshot()['state'], 'completed')

    def test_gain_above_limit_is_refused_before_and_during_a_session(self):
        def body(c):
            with self.assertRaisesRegex(ValueError, 'tx_gain'):
                c.traffic.start(t.HW_ACK, 1.)
        self.run_radio(hw_args(tx_gain=.9), body)

        def during(c):
            c.traffic.configure({'groups': [dict(G, count=5, model='periodic', rate_hz=20)]})
            c.traffic.start(t.HW_ACK, 3.)
            time.sleep(.4)
            c.configure({'tx_gain': .8})
            self.wait(c)
        c, bursts = self.run_radio(hw_args(), during)
        s = c.traffic.snapshot()
        self.assertEqual(s['state'], 'error')
        self.assertIn('tx_gain', s['error'])
        self.assertLess(len(bursts), s['summary']['generated'])
        self.assertGreater(s['summary']['refused'], 0)

    def test_frame_cap_and_radio_stop_end_the_session(self):
        def capped(c):
            c.traffic.configure({'groups': [dict(G, count=5, message='generic', model='periodic', rate_hz=50)]})
            c.traffic.start(t.HW_ACK, 3.)
            self.wait(c)
        c, bursts = self.run_radio(hw_args(traffic_max_frames=40), capped)
        self.assertEqual(len(bursts), 40)
        self.assertIn('maximum number', c.traffic.snapshot()['error'])

        def body(c):
            c.traffic.start(t.HW_ACK, 3.)
            time.sleep(.3)
            c.stop()
            self.wait(c)
        c, bursts = self.run_radio(hw_args(), body)
        s = c.traffic.snapshot()
        self.assertEqual(s['state'], 'error')
        self.assertIn('Radio stopped', s['error'])
        self.assertFalse(s['limits']['active'])
        self.assertLess(s['summary']['elapsed_s'], 1.5)

    def test_rx_only_radio_demo_and_cli_disable_are_refused(self):
        def body(c):
            self.assertIn('rx', c.traffic.refusal())
            with self.assertRaises(ValueError):
                c.traffic.start(t.HW_ACK, 1.)
        self.run_radio(hw_args(mode='rx'), body)
        c = gui.Control(hw_args(traffic_no_hw_tx=True), m)
        self.assertIn('--traffic-no-hw-tx', c.traffic.refusal(t.HW_ACK, 1.))
        demo = gui.Control(hw_args(gui_demo=True), m)
        self.assertFalse(demo.traffic.limits['enabled'])


class HTTPTrafficTests(unittest.TestCase):
    def setUp(self):
        self.control = gui.Control(hw_args(gui_demo=True), m)
        self.server = gui.make_server(self.control)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        with urllib.request.urlopen(self.url) as r:
            self.token = re.search(r'"token": "([^"]+)"', r.read().decode())[1]

    def tearDown(self):
        self.control.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def post(self, path, body, content_type='application/json', token=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data, {'Content-Type': content_type,
                                                                 'X-Control-Token': token or self.token})
        with urllib.request.urlopen(request) as r:
            return json.load(r)

    def get(self, path):
        with urllib.request.urlopen(self.url + path) as r:
            return r.read(), r.headers

    def test_configure_exports_and_trace_upload(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get('/api/traffic/export?kind=stations.csv')
        self.assertEqual(ctx.exception.code, 400)
        self.post('/api/action', {'action': 'traffic_configure', 'settings': {'groups': [dict(G, count=4)]}})
        state = json.loads(self.get('/api/traffic')[0])
        self.assertEqual(state['config']['groups'][0]['count'], 4)
        self.assertEqual(state['state'], 'idle')
        self.assertIn('demo', state['limits']['refusal'])
        self.assertEqual(json.loads(self.get('/api/traffic/waterfall?after=0')[0])['rows'], [])
        pcap = t.pcap_bytes(generate([{'count': 2}], 2), m, 'generated')
        uploaded = self.post('/api/traffic/trace', pcap, 'application/octet-stream')
        self.assertGreater(uploaded['trace']['frames'], 10)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post('/api/action', {'action': 'traffic_configure', 'settings': {'duration_s': 5}})
        self.assertEqual(ctx.exception.code, 400)

    def test_prepare_ram_scenario_offline_and_invalidate(self):
        self.post('/api/action', {'action': 'traffic_prepare', 'settings': {'duration_s': .1}})
        self.control.traffic.thread.join(3)
        state = json.loads(self.get('/api/traffic')[0])
        self.assertEqual(state['state'], 'ready')
        self.assertEqual(len(state['scenario']['id']), 64)
        self.assertFalse(state['limits']['active'])
        self.post('/api/action', {'action': 'traffic_cancel_prepare'})
        self.post('/api/action', {'action': 'traffic_configure', 'settings': {}})
        self.assertIsNone(json.loads(self.get('/api/traffic')[0])['scenario'])

    def test_scenario_download_and_upload_restore_exact_id_without_radio(self):
        self.post('/api/action', {'action': 'traffic_prepare', 'settings': {'duration_s': .1}})
        self.control.traffic.thread.join(3)
        original = self.control.traffic.scenario
        data, headers = self.get('/api/traffic/scenario')
        self.assertIn('.n80211s', headers['Content-Disposition'])
        self.assertEqual(len(data), int(headers['Content-Length']))
        self.post('/api/action', {'action': 'traffic_configure', 'settings': {'seed': 123}})
        self.assertIsNone(self.control.traffic.scenario)
        result = self.post('/api/traffic/scenario', data, 'application/octet-stream')
        self.assertEqual(result['scenario']['id'], original.digest)
        state = json.loads(self.get('/api/traffic')[0])
        self.assertTrue(state['scenario_imported'])
        self.assertEqual(state['state'], 'ready')
        self.assertFalse(state['limits']['active'])
        self.assertEqual(state['config'], original.template.cfg)
        self.assertEqual(self.get('/api/traffic/scenario')[0], data)

    def test_ram_budget_endpoint_and_cli_default_reach_controller(self):
        import scenario_archive
        self.post('/api/action', {'action':'traffic_ram_budget','settings':{'ram_mib':1024}})
        state = json.loads(self.get('/api/traffic')[0])
        self.assertEqual(state['limits']['ram_mib'],1024)
        self.assertGreater(self.control.traffic.scenario_file_limit(),scenario_archive.MAX_ARCHIVE)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post('/api/action', {'action':'traffic_ram_budget','settings':{'ram_mib':0}})
        self.assertEqual(ctx.exception.code,400)
        custom = gui.Control(hw_args(gui_demo=True,traffic_ram_mib=256),m)
        self.assertEqual(custom.traffic.limits['ram_mib'],256)
        custom.close()

    def test_scenario_io_refuses_invalid_files_and_requires_request_token(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get('/api/traffic/scenario')
        self.assertEqual(ctx.exception.code, 400)
        for raw, token, code in [(b'broken',None,400),(b'broken','wrong',403)]:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.post('/api/traffic/scenario',raw,'application/octet-stream',token)
            self.assertEqual(ctx.exception.code, code)

    def test_start_without_radio_and_cross_origin_requests_are_refused(self):
        for body, token, code in [({'action': 'traffic_start', 'settings': {
                                       'acknowledge': t.HW_ACK, 'duration_s': 1}}, None, 400),
                                  ({'action': 'traffic_stop'}, 'bad', 403)]:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.post('/api/action', body, token=token)
            self.assertEqual(ctx.exception.code, code)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post('/api/traffic/trace', b'not a capture', 'application/octet-stream', 'bad')
        self.assertEqual(ctx.exception.code, 403)


if __name__ == '__main__':
    unittest.main()
