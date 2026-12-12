import unittest
import timing
import json


class TestTiming(unittest.TestCase):
    def setUp(self):
        self.state = {"latest": {}, "events": []}
        self.book = {f"2026-12-18|PUT|{i}": 987654321 for i in range(30)}
        self.add(self.book, 0)

    def add(self, book, minute):
        return timing.observe(self.state, "XYZ", book, f"2026-12-15T07:{minute:02d}:00+09:00")

    def test_missing_zero_repeat(self):
        self.add(self.book, 10)
        self.add(None, 20)
        self.add(dict.fromkeys(self.book, 0), 30)
        new = {**self.book, "2026-12-18|PUT|5": 12345}
        self.add(new, 40)
        self.add(new, 41)
        self.add(self.book, 50)
        self.assertEqual(len(self.state["events"]), 2)
        self.assertNotIn("987654321", json.dumps(self.state))
        self.assertIn("07:10:00", self.state["events"][0][1])
        self.assertIn("07:41:00", self.state["events"][1][1])
        self.assertIn("30.0", timing.report(self.state, [["", "2026-12-15", "", "", ""]]))

    def test_strike_rollover(self):
        self.book.popitem()
        self.assertEqual(self.add(self.book, 5), (0, 1, False))
        self.assertEqual(self.add(self.book, 6), (1, 0, False))
