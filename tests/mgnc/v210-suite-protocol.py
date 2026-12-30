#!/usr/bin/env python3
"""Reject ambiguous suite identities and native failure provenance."""
from pathlib import Path
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.runner.events import Events, Outcome, ProtocolError, NO_SITE
from tools.selfhost.client import WorkerError
from tools.selfhost.testplan import cases_from


def record(sequence, tag, stage=0, kind=0, site=NO_SITE, version=5):
    return struct.pack('<4sHHQQIIQ', b'MGNT', version, tag, 0, sequence, stage, kind, site)


class EventTests(unittest.TestCase):
    def terminal(self, kind, site, *, stage=2, masks=(2, 4, 24), status=None):
        result = Outcome(0, len(masks), masks)
        events = Events(result)
        events.feed(record(0, 1))
        result.state = 'running'
        events.feed(record(1, 2, 1))
        if stage == 2:
            events.feed(record(2, 2, 2))
        events.feed(record(stage + 1, 3, stage, kind, site))
        events.eof = True
        events.commit({0: 0, 1: 5}.get(kind, 4) if status is None else status)
        return result

    def test_valid_failure_kinds(self):
        for kind, site in ((1, 0), (2, 1), (3, 2), (4, 2)):
            result = self.terminal(kind, site)
            self.assertEqual(result.site, site)
        self.assertIsNone(self.terminal(0, NO_SITE).site)
        self.assertEqual(self.terminal(11, NO_SITE, stage=1).kind, 'allocation-failed')

    def test_reject_invalid_sites_kinds_and_status(self):
        for kind, site in ((0, 0), (1, NO_SITE), (2, 0), (3, NO_SITE), (4, 3),
                           (5, NO_SITE), (6, NO_SITE), (9, NO_SITE), (11, NO_SITE), (4, NO_SITE - 1)):
            with self.subTest(kind=kind, site=site), self.assertRaises(ProtocolError):
                self.terminal(kind, site)
        with self.assertRaises(ProtocolError):
            self.terminal(4, 2, status=0)
        with self.assertRaises(ProtocolError):
            Events(Outcome(0, 0)).feed(record(0, 1, version=4))

    def test_incomplete_evidence_never_assigns_site(self):
        result = Outcome(0, 1, (16,), state='running')
        events = Events(result)
        events.eof = True
        events.commit(-9)
        self.assertEqual((result.kind, result.site), ('abnormal', None))


class MetadataTests(unittest.TestCase):
    def fields(self):
        return ['stage', '1', '2', '2', 'F', '0', 'src/a.mgn', 'F', '1', 'src/z.mgn',
                '0', '0', 'App', 'check', '0', '1', '1', '1',
                '16', '1', '0', '1', '1', '1', '4', '0', '0', '1', '1', '1']

    def parse(self, fields):
        return cases_from(fields, ['/app/mognitio.toml', '/app/src/z.mgn', '/app/src/a.mgn'],
                          {'src/a.mgn': b'a', 'src/z.mgn': b'z'})

    def test_sites_keep_event_order(self):
        case = self.parse(self.fields())[0]
        self.assertEqual([site.path for site in case.sites], ['src/z.mgn', 'src/a.mgn'])
        self.assertEqual(case.site_masks, (16, 4))
        self.assertEqual(cases_from(('', '0', '0', '0')), [])

    def test_reject_corrupt_tables(self):
        for index, value in ((5, '1'), (6, 'src/z.mgn'), (11, '2'), (14, '00'),
                             (18, '0'), (18, '6'), (18, '18'), (19, '2'), (22, '2')):
            fields = self.fields()
            fields[index] = value
            with self.subTest(index=index, value=value), self.assertRaises(WorkerError):
                self.parse(fields)
        with self.assertRaises(WorkerError):
            self.parse(self.fields()[:-1])

    def test_utf8_and_crlf_positions(self):
        data = '\U0001f600\r\nx'.encode()
        from tools.selfhost.testplan import span
        self.assertEqual(span('src/a.mgn', ['6', '7', '2', '1'], {'src/a.mgn': data}).line, 2)
        for values in (['1', '4', '1', '1'], ['6', '8', '2', '1'], ['6', '7', '1', '7']):
            with self.assertRaises(WorkerError):
                span('src/a.mgn', values, {'src/a.mgn': data})


if __name__ == '__main__':
    unittest.main()
