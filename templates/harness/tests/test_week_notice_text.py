"""Test week_notice.text(n): one line, the expected figures, never the word 'free'."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import week_notice  # noqa: E402


class WeekNoticeTextTest(unittest.TestCase):
    def test_text_one_line(self):
        now = 1_000_000.0
        with_fc = {'used': 80.0, 'line': 90,
                   'forecast': {'rate_per_h': 4.0, 'eta_line': now + 2.5 * 3600,
                                'eta_100': now + 5.0 * 3600},
                   'neon_share': 0.25}
        no_fc = {'used': 80.0, 'line': 90, 'forecast': None, 'neon_share': 0.25}

        out = week_notice.text(with_fc)
        self.assertIsInstance(out, str)
        self.assertNotIn('\n', out)
        self.assertIn('80%', out)        # used percent
        self.assertIn('90%', out)        # pause line percent
        self.assertIn('~2.5 h', out)     # hours to the line
        self.assertIn('~5.0 h', out)     # hours to 100%
        self.assertIn('100%', out)
        self.assertIn('25%', out)        # Neon share percent
        self.assertIn('neon_paused', out)
        self.assertNotIn('free', out.lower())

        out = week_notice.text(no_fc)
        self.assertIsInstance(out, str)
        self.assertNotIn('\n', out)
        self.assertIn('no forecast', out)
        self.assertNotIn('free', out.lower())


if __name__ == '__main__':
    unittest.main()
