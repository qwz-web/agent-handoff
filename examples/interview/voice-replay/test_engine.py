import unittest

from engine import accepted


def receipt(event, session="S1", req=41, status="ok"):
    return dict(event=event, session=session, req=req, status=status, text="空调升高一度")


class Receipts(unittest.TestCase):
    def test_duplicate_success(self):
        self.assertEqual(accepted([receipt("a"), receipt("b")]), ["a"])

    def test_timeout_only(self):
        self.assertEqual(accepted([receipt("a", status="timeout")]), [])

    def test_same_text_different_requests(self):
        self.assertEqual(accepted([receipt("a"), receipt("b", req=42)]), ["a", "b"])
