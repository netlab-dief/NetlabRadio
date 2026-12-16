"""Saved scenarios are data-only and restore the exact prepared waveform."""
import hashlib
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import deterministic_tx as dt
import ieee80211p_native as m
import its_traffic as t
import scenario_archive as sa
from test_deterministic import cfg, scenario
from test_traffic import generate


def encoded(s):
    a = sa.Archive(s)
    data = b''.join(a.chunks())
    assert len(data) == a.size
    return data


def rewrite(data, change):
    size = struct.unpack_from('<I', data, len(sa.MAGIC))[0]
    offset = len(sa.MAGIC) + 4
    manifest = json.loads(data[offset:offset+size])
    change(manifest)
    header = json.dumps(manifest, separators=(',', ':')).encode()
    body = sa.MAGIC + struct.pack('<I', len(header)) + header + data[offset+size:-32]
    return body + hashlib.sha256(body).digest()


class ArchiveTests(unittest.TestCase):
    def test_custom_spacing_schedule_and_archive(self):
        for gap in (0, 0.15, 50, 5000):
            with self.subTest(gap=gap):
                config = t.validate_config(dict(cfg(message='generic'),
                    spacing_mode='custom', frame_gap_us=gap))
                config['groups'][0]['count'] = 40
                a = scenario(config)
                leading, trailing = t.tx_padding(config)
                self.assertEqual(leading, 0)
                self.assertEqual(trailing, __import__('math').ceil(gap * 10))
                self.assertGreater(len(a.entries), 1)
                gaps = [y.offset - x.offset - len(x.iq)
                        for x, y in zip(a.entries, a.entries[1:])]
                self.assertTrue(all(g >= trailing for g in gaps))
                self.assertIn(trailing, gaps)  # Queued frames use exactly the requested gap.
                data = encoded(a)
                b = sa.load(io.BytesIO(data), len(data))
                self.assertEqual(a.digest, b.digest)
                self.assertEqual(encoded(a), encoded(b))

    def test_spacing_defaults_validation_and_legacy_archive(self):
        self.assertEqual(t.tx_padding(t.validate_config({})), (100, 1000))
        for settings in ({'spacing_mode':'invalid'}, {'frame_gap_us':-1},
                         {'frame_gap_us':float('nan')}, {'frame_gap_us':True},
                         {'frame_gap_us':1000001}):
            with self.assertRaises(ValueError):
                t.validate_config(settings)
        a = scenario()
        def legacy(manifest):
            manifest['config'].pop('spacing_mode')
            manifest['config'].pop('frame_gap_us')
        data = rewrite(encoded(a), legacy)
        b = sa.load(io.BytesIO(data), len(data))
        self.assertEqual(a.digest, b.digest)

    def test_save_reload_without_encoder_and_same_waveform_and_reports(self):
        a = scenario()
        archive = sa.Archive(a)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'repeat.n80211s'
            with path.open('wb') as out:
                for chunk in archive.chunks():
                    out.write(chunk)
            with patch.object(m, 'encode', side_effect=AssertionError('re-encoding')), \
                 patch.object(t.Generator, 'generate_until', side_effect=AssertionError('regenerating')):
                with path.open('rb') as source:
                    b = sa.load(source, path.stat().st_size)
        self.assertEqual(a.describe(), b.describe())
        self.assertEqual(a.digest, b.digest)
        self.assertEqual(a.template.summary(), b.template.summary())
        self.assertEqual(a.template.series, b.template.series)
        self.assertEqual(a.template.station_rows(), b.template.station_rows())
        self.assertEqual(encoded(a), encoded(b))
        for left, right in zip(a.blocks(), b.blocks()):
            self.assertEqual(left.tobytes(), right.tobytes())
        self.assertTrue(all(not e.iq.flags.writeable for e in b.entries))

    def test_overload_and_workload_counters_roundtrip(self):
        config = t.validate_config({'queue_limit':1,'max_wait_ms':1,
            'workload':{'kind':'step','steps':[[0,1],[.05,2]]},
            'groups':[dict(t.DEFAULT_GROUP,count=12,message='generic',model='periodic',
                           rate_hz=100,encoding=0,size_min=1448,size_max=1448)]})
        a = scenario(config)
        self.assertGreater(a.describe()['dropped'], 0)
        data = encoded(a)
        b = sa.load(io.BytesIO(data), len(data))
        self.assertEqual(a.template.series, b.template.series)
        self.assertEqual(a.template.station_rows(), b.template.station_rows())
        self.assertEqual(a.describe(), b.describe())

    def test_trace_scenario_reloads_without_original_pcap(self):
        trace = t.Trace(t.pcap_bytes(generate([{'count':1}], 1), m, 'generated'), 'source.pcap')
        config = t.validate_config({'groups':[dict(t.DEFAULT_GROUP, count=1,
            message='pcap',model='trace')]}, trace)
        a = dt.prepare(config, trace, .1, .15, m, 20000, epoch=1.8e9)
        data = encoded(a)
        b = sa.load(io.BytesIO(data), len(data))
        self.assertIsNone(b.template.trace)
        self.assertEqual(a.digest, b.digest)
        self.assertEqual(a.template.summary(), b.template.summary())
        self.assertGreater(len(b.entries), 0)
        self.assertEqual(encoded(a), encoded(b))

    def test_empty_and_fractional_duration_roundtrip(self):
        for a in [scenario(t.validate_config({'groups':[dict(t.DEFAULT_GROUP,
                    count=1,model='periodic',rate_hz=.01)]})), scenario(seconds=.10000001)]:
            with self.subTest(samples=a.total_samples):
                data = encoded(a)
                b = sa.load(io.BytesIO(data), len(data))
                self.assertEqual(a.describe(), b.describe())

    def test_reject_corruption_truncation_wrong_format_and_extra_bytes(self):
        data = encoded(scenario())
        length = struct.unpack_from('<I', data, len(sa.MAGIC))[0]
        payload_start = len(sa.MAGIC) + 4 + length
        broken = bytearray(data)
        broken[payload_start] ^= 1
        for raw in [bytes(broken), data[:-1], data+b'x', b'BADMAGIC'+data[8:],
                    data[:-1]+bytes([data[-1]^1])]:
            with self.subTest(length=len(raw)):
                with self.assertRaises(ValueError):
                    sa.load(io.BytesIO(raw), len(raw))
        with self.assertRaisesRegex(ValueError, 'Truncated'):
            sa.load(io.BytesIO(data[:-40]), len(data))

    def test_reject_semantically_invalid_archive_even_with_valid_checksum(self):
        data = encoded(scenario())
        def overlap(x):x['schedule'][1][1]=x['schedule'][0][1]
        def duplicate(x):x['schedule'][1][0]=x['schedule'][0][0]
        def bad_crc(x):x['frames'][0][3]='00'*28
        def bad_status(x):x['frames'][0][-1]='transmitted'
        def wrong_drops(x):x['drop_bins'][0]+=1
        def missing_entry(x):x['schedule'].pop()
        changes = [lambda x:x.update(version=99), lambda x:x.update(sample_rate=20e6),
                   lambda x:x.update(sample_format='pickle'), lambda x:x.update(amplitude=float('nan')),
                   lambda x:x.update(scenario_id='0'*64), lambda x:x.update(total_samples=1),
                   overlap, duplicate, bad_crc, bad_status, wrong_drops, missing_entry]
        for change in changes:
            with self.subTest(change=change):
                raw = rewrite(data, change)
                with self.assertRaises(ValueError):
                    sa.load(io.BytesIO(raw), len(raw))

    def test_file_limits_checked_before_allocation(self):
        data = encoded(scenario())
        for limits in [dict(max_duration=.05),dict(max_frames=0),dict(ram_limit=dt.STREAM_RESERVE)]:
            with self.subTest(limits=limits),self.assertRaises(ValueError):
                sa.load(io.BytesIO(data), len(data), **limits)
        stream = io.BytesIO(data)
        with self.assertRaises(ValueError):
            sa.load(stream, sa.MAX_ARCHIVE+1)
        self.assertEqual(stream.tell(), 0)
        header = sa.MAGIC+struct.pack('<I',sa.MAX_METADATA+1)+bytes(32)
        with self.assertRaisesRegex(ValueError, 'metadata'):
            sa.load(io.BytesIO(header), len(header))

    def test_invalid_iq_rejected(self):
        data = encoded(scenario())
        header_size = len(sa.MAGIC)+4+struct.unpack_from('<I',data,len(sa.MAGIC))[0]
        for value in [float('nan'), 2.]:
            body = data[:header_size]+struct.pack('<f',value)+data[header_size+4:-32]
            raw = body+hashlib.sha256(body).digest()
            with self.assertRaisesRegex(ValueError, 'IQ'):
                sa.load(io.BytesIO(raw), len(raw))


class ControllerArchiveTests(unittest.TestCase):
    def controller(self):
        state=dict(running=True,ready=True,mode='tx',applied=dict(sample_rate=10e6,tx_gain=.5,amplitude=.1))
        return t.TrafficController(m, lambda:state)

    def test_import_offline_then_repeat_without_current_amplitude_changing_iq(self):
        a = scenario()
        data = encoded(a)
        c = self.controller()
        with patch.object(m, 'encode', side_effect=AssertionError('re-encoding')):
            c.load_scenario(io.BytesIO(data), len(data))
            self.assertEqual(c.state, 'ready')
            self.assertFalse(c.active)
            self.assertTrue(c.scenario_imported)
            self.assertEqual(c.config, a.template.cfg)
            for _ in range(2):
                c.start(t.HW_ACK, a.duration, 'deterministic')
                loaded = c.next_scenario()
                self.assertEqual(loaded.digest, a.digest)
                self.assertEqual(c.run_radio['amplitude'], .15)
                c.finish_scenario()
                c.thread.join(2)
                self.assertTrue(c.run_valid)
                self.assertEqual(encoded(c.scenario), data)
        self.assertEqual(b''.join(c.scenario_archive().chunks()), data)
        c.close()

    def test_failed_load_preserves_existing_scenario_and_active_run_refuses_io(self):
        c = self.controller()
        data = encoded(scenario())
        c.load_scenario(io.BytesIO(data), len(data))
        original = c.scenario
        with self.assertRaises(ValueError):
            c.load_scenario(io.BytesIO(b'broken'), 6)
        self.assertIs(c.scenario, original)
        self.assertEqual(c.state, 'ready')
        c.start(t.HW_ACK, original.duration, 'deterministic')
        c.next_scenario()
        with self.assertRaisesRegex(ValueError, 'Stop'):
            c.load_scenario(io.BytesIO(data), len(data))
        with self.assertRaisesRegex(ValueError, 'Stop'):
            c.scenario_archive()
        c.finish_scenario()
        c.thread.join(2)
        c.close()

    def test_loaded_trace_can_transmit_but_requires_source_to_regenerate(self):
        trace = t.Trace(t.pcap_bytes(generate([{'count':1}], 1), m, 'generated'), 'source.pcap')
        config = t.validate_config({'groups':[dict(t.DEFAULT_GROUP,count=1,
            message='pcap',model='trace')]},trace)
        a = dt.prepare(config,trace,.1,.15,m,20000,epoch=1.8e9)
        data = encoded(a)
        c = self.controller()
        c.load_scenario(io.BytesIO(data),len(data))
        with self.assertRaisesRegex(ValueError, 'upload a PCAP'):
            c.prepare(.1)
        self.assertIsNotNone(c.scenario)
        with self.assertRaisesRegex(ValueError, 'upload a PCAP'):
            c.start(t.HW_ACK,.1,'live')
        c.start(t.HW_ACK,.1,'deterministic')
        c.next_scenario()
        c.finish_scenario()
        c.thread.join(2)
        c.close()


if __name__ == '__main__':
    unittest.main()
