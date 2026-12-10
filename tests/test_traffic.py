"""IEEE 802.11p traffic generator: frames, traffic models, EDCA, replay, safeguards."""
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


def simulate(groups, seconds, **extra):
    sim = t.Simulation(config(groups, duration_s=seconds, **extra), epoch=1.8e9)
    sim.finish(int(seconds * 1e9))
    return sim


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
        sim = simulate([{'count': 2}, {'count': 1, 'message': 'generic', 'model': 'periodic',
                                       'rate_hz': 5, 'size_min': 700, 'size_max': 700, 'encoding': 7}], 2)
        frames = sim.log[:6] + [f for f in sim.log if len(f.psdu) > 700][:1]
        for frame in frames:
            iq = np.r_[np.zeros(300), m.encode(frame.psdu, frame.encoding, frame.seed), np.zeros(800)]
            decoded = m.Receiver().feed(iq.astype(np.complex64), 1.)
            self.assertEqual([d.psdu for d in decoded], [frame.psdu])
            self.assertTrue(m.check_fcs(frame.psdu))

    def test_frame_layers_identity_and_no_dcc_fields(self):
        sim = simulate([{'count': 3}], 1.5)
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
        sim = t.Simulation(config([{'count': 300}, {'count': 200, 'model': 'periodic'}]))
        macs = [s.mac for s in sim.stations]
        self.assertEqual(len(set(macs)), 500)
        self.assertEqual(len({s.station_id for s in sim.stations}), 500)
        self.assertTrue(all(mac[0] & 2 and not mac[0] & 1 for mac in macs))

    @unittest.skipUnless(shutil.which('tshark'), 'tshark not installed')
    def test_wireshark_decodes_every_frame_without_warnings(self):
        sim = simulate([{'count': 8}, {'count': 2, 'station_type': 15, 'model': 'periodic', 'rate_hz': 2,
                                       'speed_mps': 0},
                        {'count': 2, 'message': 'generic', 'model': 'poisson', 'rate_hz': 20,
                         'size_min': 0, 'size_max': 1448}], 6)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'x.pcap'
            path.write_bytes(t.pcap_bytes(sim, m, 'scheduled'))
            problems = subprocess.run(['tshark', '-r', str(path), '-Y',
                                       '_ws.malformed || _ws.expert.severity >= warning'],
                                      capture_output=True, text=True, check=True).stdout
            self.assertEqual(problems.strip(), '')
            fields = subprocess.run(['tshark', '-r', str(path), '-T', 'fields', '-e', 'wlan.fcs.status',
                                     '-e', 'btpb.dstport', '-e', 'its.stationId'],
                                    capture_output=True, text=True, check=True).stdout.splitlines()
        self.assertEqual(len(fields), sim.totals['scheduled'])
        cams = [f.split('\t') for f in fields if '\t2001\t' in f]
        self.assertTrue(cams)
        self.assertTrue(all(c[0] == '2' for c in (f.split('\t') for f in fields)))
        ids = {int(c[2]) for c in cams}
        self.assertEqual(ids, {s.station_id for s in sim.stations if s.message == 'cam'})


class TrafficModelTests(unittest.TestCase):
    def test_periodic_and_poisson_rates(self):
        sim = simulate([{'count': 4, 'model': 'periodic', 'rate_hz': 10, 'message': 'generic'},
                        {'count': 4, 'model': 'poisson', 'rate_hz': 10, 'message': 'generic'}], 60)
        rows = sim.station_rows()
        for row in rows[:4]:
            self.assertIn(row['generated'], (599, 600, 601))
        poisson = sum(r['generated'] for r in rows[4:])
        self.assertLess(abs(poisson - 2400), 5 * 2400 ** .5)

    def test_station_processes_are_independent_of_other_stations(self):
        a = simulate([{'count': 2, 'model': 'poisson', 'message': 'generic'}], 5)
        b = simulate([{'count': 2, 'model': 'poisson', 'message': 'generic'},
                      {'count': 20, 'model': 'poisson', 'rate_hz': 50, 'message': 'generic'}], 5)
        times = lambda sim, i: [f.gen_ns for f in sim.log if f.station == i]
        self.assertEqual(times(a, 0), times(b, 0))
        self.assertEqual(times(a, 1), times(b, 1))

    def test_etsi_cam_generation_intervals(self):
        sim = simulate([{'count': 10, 'speed_mps': 14}, {'count': 2, 'station_type': 15, 'speed_mps': 0}], 30)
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
        sim = simulate([{'count': 1, 'model': 'periodic', 'rate_hz': 10}], 3)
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
        sim = simulate([{'count': 20, 'model': 'periodic', 'rate_hz': 10, 'message': 'generic'}], 20,
                       workload={'kind': 'step', 'target': 'rate', 'steps': [[0, 1], [10, 3]]})
        rows = sim.series_rows(2)
        self.assertAlmostEqual(rows[0]['generation_rate_hz'], 200, delta=4)
        self.assertAlmostEqual(rows[1]['generation_rate_hz'], 600, delta=25)


class EdcaTests(unittest.TestCase):
    def busy_periods(self, sim):
        periods = {}
        for f in sim.log:
            if f.status == 'scheduled':
                periods.setdefault(f.tx_start_ns // 1, []).append(f)
        return periods

    def test_invariants_under_load(self):
        sim = simulate([{'count': 60, 'model': 'poisson', 'rate_hz': 30, 'message': 'generic',
                         'size_min': 200, 'size_max': 600, 'ac': ac} for ac in ('AC_VO', 'AC_BE')], 10)
        frames = sorted((f for f in sim.log if f.status == 'scheduled'), key=lambda f: f.tx_start_ns)
        self.assertGreater(sim.totals['collided'], 0)
        busy_end, group_start = -1, None
        union = 0
        for f in frames:
            self.assertGreaterEqual(f.tx_start_ns, f.gen_ns)
            if group_start is not None and f.tx_start_ns < group_start + t.CCA_WINDOW_NS:
                self.assertTrue(f.collided)
                union += max(0, f.tx_end_ns - busy_end)
                busy_end = max(busy_end, f.tx_end_ns)
                continue
            aifs = sim.stations[f.station].aifs_ns
            self.assertGreaterEqual(f.tx_start_ns - busy_end, aifs if busy_end >= 0 else 0)
            union += f.tx_end_ns - f.tx_start_ns
            group_start, busy_end = f.tx_start_ns, f.tx_end_ns
        self.assertEqual(union, sim.totals['busy_ns'])
        self.assertEqual(sim.totals['generated'], sim.totals['scheduled'] + sim.totals['dropped_queue'] +
                         sim.totals['unsent_at_end'])

    def test_idle_medium_gives_immediate_access(self):
        sim = simulate([{'count': 1, 'model': 'periodic', 'rate_hz': 5, 'message': 'generic'}], 3)
        self.assertTrue(all(f.tx_start_ns == f.gen_ns for f in sim.log))

    def test_higher_priority_access_category_waits_less(self):
        sim = simulate([{'count': 30, 'model': 'poisson', 'rate_hz': 40, 'message': 'generic',
                         'size_min': 300, 'size_max': 300, 'ac': ac} for ac in ('AC_VO', 'AC_BK')], 10)
        rows = sim.station_rows()
        vo = np.mean([r['mean_access_delay_ms'] for r in rows[:30]])
        bk = np.mean([r['mean_access_delay_ms'] for r in rows[30:]])
        self.assertLess(vo, bk)

    def test_queue_limit_drops(self):
        sim = simulate([{'count': 60, 'model': 'periodic', 'rate_hz': 100, 'message': 'generic',
                         'size_min': 1448, 'size_max': 1448, 'encoding': 0}], 2, queue_limit=2)
        self.assertGreater(sim.totals['dropped_queue'], 0)
        self.assertLessEqual(max(r['queued'] for r in sim.station_rows()), 2)

    def test_incremental_advance_matches_batch(self):
        groups = [{'count': 15, 'model': 'poisson', 'rate_hz': 30, 'message': 'generic'}, {'count': 10}]
        batch = simulate(groups, 5)
        paced = t.Simulation(config(groups, duration_s=5), epoch=1.8e9)
        for step in range(1, 101):
            paced.advance(step * 50_000_000)
        paced.finish(5_000_000_000)
        key = lambda sim: [(f.station, f.gen_ns, f.tx_start_ns, f.collided, f.psdu) for f in sim.log]
        self.assertEqual(key(batch), key(paced))


class ReplayTests(unittest.TestCase):
    def test_pcap_roundtrip_and_trace_replay_preserves_timing_and_payloads(self):
        sim = simulate([{'count': 3}], 4)
        data = t.pcap_bytes(sim, m, 'generated')
        frames, info = t.read_trace(data)
        self.assertEqual(len(frames), len(sim.log))
        self.assertEqual(frames[0].msdu, sim.log[0].psdu[26:-4])
        trace = t.Trace(data)
        mac = t.format_mac(sim.stations[1].mac)
        replay_cfg = t.validate_config({'duration_s': 4, 'trace_loop': False, 'groups': [
            dict(G, message='pcap', model='trace', trace_source=mac, mac=mac)]}, trace)
        replay = t.Simulation(replay_cfg, trace, epoch=2e9)
        replay.finish(4_000_000_000)
        original = [f for f in sim.log if f.station == 1]
        self.assertEqual([f.psdu[26:-4] for f in replay.log], [f.psdu[26:-4] for f in original])
        offsets = lambda fs: [round((f.gen_ns - fs[0].gen_ns) / 1e3) for f in fs]
        self.assertEqual(offsets(replay.log), offsets(original))
        self.assertTrue(all(f.psdu[10:16] == sim.stations[1].mac for f in replay.log))

    def test_trace_speed_and_loop(self):
        mpdus = [t.qos_data_mpdu(b'\x02' + bytes(5), i, 0, t.LLC_SNAP_GN + bytes(20)) for i in range(4)]
        trace = t.Trace(radiotap_pcap([(100 + .1 * i, mp) for i, mp in enumerate(mpdus)]))
        cfg = t.validate_config({'trace_speed': 2., 'trace_loop': True, 'groups': [
            dict(G, message='pcap', model='trace')]}, trace)
        sim = t.Simulation(cfg, trace)
        sim.finish(1_000_000_000)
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
        self.assertEqual(info['skipped'], {'Ethernet non GeoNetworking': 1})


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
               {'groups': [dict(G, size_min=10, size_max=5)]}]
        for item in bad:
            with self.assertRaises(ValueError, msg=item):
                t.validate_config(item)

    def test_defaults_are_offline_and_valid(self):
        cfg = t.validate_config({})
        self.assertEqual(cfg['workload']['kind'], 'static')
        controller = t.TrafficController(m, lambda: gui.SignalMonitor(np))
        self.assertFalse(controller.hw_limits['enabled'])
        self.assertIn('--traffic-hw-tx', controller.hardware_refusal())


class OccupancyTests(unittest.TestCase):
    def test_energy_detection_duty_cycle(self):
        rng = np.random.default_rng(1)
        iq = (rng.normal(size=200000) + 1j * rng.normal(size=200000)) * 1e-4
        iq[:60000] += .1
        meter = t.OccupancyMeter()
        meter.feed(iq.astype(np.complex64), 10e6, now=0)
        self.assertAlmostEqual(meter.snapshot(now=0)['occupancy'], .3, places=2)

    def test_synthetic_baseband_matches_simulated_busy_time(self):
        sim = simulate([{'count': 20, 'model': 'poisson', 'rate_hz': 20, 'message': 'generic',
                         'size_min': 400, 'size_max': 400}], 2)
        synth = t.Synthesizer(m, sim.cfg, sim.stations)
        meter = t.OccupancyMeter()
        frames = [f for f in sim.log if f.status == 'scheduled']
        meter.feed(synth.render(frames, 0, 2_000_000_000), 10e6, now=0)
        expected = sim.totals['busy_ns'] / 2e9
        self.assertAlmostEqual(meter.snapshot(now=0)['occupancy'], expected, delta=.02)


def hw_args(**extra):
    a = argparse.Namespace(tx_gain=.3, rx_gain=.75, sample_rate=10e6, lo_offset=0, freq=5860e6, encoding=3,
                           chan_est=0, pdu_length=500, interval=1000, gui_demo=False, tx_host='127.0.0.1',
                           tx_port=52001, rx_host='127.0.0.1', rx_port=51001, pcap='unused.pcap',
                           src=bytes.fromhex('04e548203bc8'), dst=b'\xff' * 6, bssid=b'\xff' * 6,
                           amplitude=.15, threshold=.72, mode='tx', queue_blocks=4, block_size=4096,
                           rx_payload_only=False, traffic_hw_tx=True, traffic_max_duration=5.,
                           traffic_max_tx_gain=.5, traffic_max_frames=1000)
    for k, v in extra.items():
        setattr(a, k, v)
    return a


class HardwareTests(unittest.TestCase):
    def run_radio(self, a, body):
        bursts = []
        class FakeRadio:
            def __init__(self, _):
                self.rx = None
                self.tx = True
            def transmit(self, iq):
                time.sleep(.001)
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

    def test_armed_session_transmits_scheduled_frames_through_existing_phy(self):
        def body(c):
            with self.assertRaisesRegex(ValueError, 'Conferma'):
                c.traffic.start('hardware', 'yes', 1)
            with self.assertRaisesRegex(ValueError, 'Durata'):
                c.traffic.start('hardware', t.HW_ACK, 60)
            c.traffic.configure({'groups': [dict(G, count=3, model='periodic', rate_hz=10)]})
            c.traffic.start('hardware', t.HW_ACK, 1.)
            self.wait(c)
        c, bursts = self.run_radio(hw_args(), body)
        s = c.traffic.snapshot()
        sent = [f for f in c.traffic.sim.log if f.hw_status == 'transmitted']
        self.assertEqual(s['state'], 'completed')
        self.assertGreater(len(sent), 20)
        self.assertEqual(len(bursts), len(sent))
        self.assertEqual(s['hardware']['counts'].get('transmitted'), len(sent))
        self.assertLessEqual(len(sent), s['summary']['scheduled'])
        decoded = m.Receiver().feed(np.r_[np.zeros(200), bursts[0], np.zeros(800)].astype(np.complex64), 1.)
        self.assertEqual(decoded[0].psdu, sent[0].psdu)
        self.assertTrue(all(abs(f.hw_late_ms) < 60 for f in sent))
        self.assertEqual(c.counters.get('traffic_tx'), len(sent))
        self.assertEqual(c.counters.get('tx'), 0)

    def test_gain_above_limit_is_refused_before_and_during_a_session(self):
        def body(c):
            with self.assertRaisesRegex(ValueError, 'tx_gain'):
                c.traffic.start('hardware', t.HW_ACK, 1.)
        self.run_radio(hw_args(tx_gain=.9), body)

        def during(c):
            c.traffic.configure({'groups': [dict(G, count=5, model='periodic', rate_hz=20)]})
            c.traffic.start('hardware', t.HW_ACK, 3.)
            time.sleep(.4)
            c.configure({'tx_gain': .8})
            self.wait(c)
        c, bursts = self.run_radio(hw_args(), during)
        s = c.traffic.snapshot()
        self.assertEqual(s['state'], 'error')
        self.assertIn('tx_gain', s['error'])
        self.assertLess(len(bursts), s['summary']['scheduled'])

    def test_radio_stop_aborts_session_and_unsent_bursts_are_reported(self):
        def body(c):
            c.traffic.start('hardware', t.HW_ACK, 3.)
            time.sleep(.3)
            c.stop()
            self.wait(c)
        c, bursts = self.run_radio(hw_args(), body)
        s = c.traffic.snapshot()
        self.assertEqual(s['state'], 'error')
        self.assertIn('Radio fermata', s['error'])
        self.assertFalse(s['hardware']['active'])

    def test_hardware_requires_static_workload_and_cli_enable(self):
        def body(c):
            c.traffic.configure({'workload': {'kind': 'ramp'}})
            with self.assertRaisesRegex(ValueError, 'statico'):
                c.traffic.start('hardware', t.HW_ACK, 1.)
        self.run_radio(hw_args(), body)
        c = gui.Control(hw_args(traffic_hw_tx=False), m)
        self.assertIn('--traffic-hw-tx', c.traffic.hardware_refusal(t.HW_ACK, 1.))
        demo = gui.Control(hw_args(gui_demo=True), m)
        self.assertFalse(demo.traffic.hw_limits['enabled'])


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

    def test_configure_batch_run_and_exports(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get('/api/traffic/export?kind=stations.csv')
        self.assertEqual(ctx.exception.code, 400)
        self.post('/api/action', {'action': 'traffic_configure', 'settings': {
            'duration_s': 5, 'groups': [dict(G, count=4)]}})
        self.post('/api/action', {'action': 'traffic_start', 'settings': {'mode': 'batch'}})
        deadline = time.monotonic() + 5
        while json.loads(self.get('/api/traffic')[0])['running'] and time.monotonic() < deadline:
            time.sleep(.02)
        state = json.loads(self.get('/api/traffic')[0])
        self.assertEqual(state['state'], 'completed')
        self.assertEqual(len(state['stations']), 4)
        body, headers = self.get('/api/traffic/export?kind=stations.csv')
        self.assertTrue(body.startswith(b'index,group,mac,station_id'))
        self.assertIn('attachment', headers['Content-Disposition'])
        pcap, _ = self.get('/api/traffic/export?kind=scheduled.pcap')
        self.assertEqual(len(t.read_trace(pcap)[0]), state['summary']['scheduled'])
        uploaded = self.post('/api/traffic/trace', pcap, 'application/octet-stream')
        self.assertEqual(uploaded['trace']['frames'], state['summary']['scheduled'])

    def test_hardware_and_cross_origin_requests_are_refused(self):
        for body, token, code in [({'action': 'traffic_start', 'settings': {'mode': 'hardware',
                                    'acknowledge': t.HW_ACK, 'duration_s': 1}}, None, 400),
                                  ({'action': 'traffic_start', 'settings': {'mode': 'batch'}}, 'bad', 403)]:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.post('/api/action', body, token=token)
            self.assertEqual(ctx.exception.code, code)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post('/api/traffic/trace', b'not a capture', 'application/octet-stream', 'bad')
        self.assertEqual(ctx.exception.code, 403)


class HeadlessTests(unittest.TestCase):
    def test_offline_batch_writes_results_without_radio(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = Path(folder) / 'c.json'
            cfg.write_text(json.dumps({'groups': [dict(G, count=3)]}))
            with patch.object(m, 'Radio', side_effect=AssertionError('radio opened')):
                summary = t.run_headless(cfg, Path(folder) / 'out', m, duration=3)
            names = sorted(p.name for p in (Path(folder) / 'out').iterdir())
        self.assertEqual(names, ['frames.csv', 'generated.pcap', 'scheduled.pcap', 'stations.csv',
                                 'summary.json', 'timeseries.csv'])
        self.assertGreater(summary['generated'], 0)


if __name__ == '__main__':
    unittest.main()
