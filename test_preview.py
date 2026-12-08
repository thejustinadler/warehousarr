import json
from pathlib import Path
import unittest

import warehouse

class PreviewTest(unittest.TestCase):
    def test_two_misses_require_24_hours(self):
        now = 1700000000
        first = warehouse.record_miss({}, now)
        self.assertEqual(first['status'], 'unknown')
        self.assertEqual(warehouse.record_miss(first, now + 86399)['status'], 'unknown')
        self.assertEqual(warehouse.record_miss(first, now + 86400)['status'], 'candidate')

    def test_demo_is_explicit_and_covers_each_state(self):
        report = json.loads((Path(__file__).parent / 'demo.json').read_text())
        self.assertTrue(report['sample'])
        self.assertEqual({r['status'] for r in report['files']}, {'verified', 'candidate', 'unknown'})

    def test_public_server_has_no_media_transfer_path(self):
        self.assertFalse(hasattr(warehouse.Source, 'open_part'))
        self.assertFalse(hasattr(warehouse, 'copy_one'))
