import unittest

from audit import connect, report


class Report(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)

    def test_south_store(self):
        self.assertIn(("南门店", 6300, 1200, 5100), report(self.db))

    def test_no_successful_payments(self):
        self.db.execute("UPDATE payments SET state = 'failed'")
        self.assertEqual(report(self.db), [])
