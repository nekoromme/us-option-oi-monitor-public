"""実際のOCCの行形式と架空の増減で検証する。外部送信はしない。"""
import datetime as dt
import json
import unittest
from unittest.mock import patch
import monitor_oi as m

TODAY = dt.date(2026, 12, 11)
NOW = dt.datetime(2026, 12, 11, 7, tzinfo=m.ET)
KEY = "2026-12-11|PUT|13"
TEXT = """Series Search Results for SOXL
Series/contract Strike Open Interest
ProductSymbol year Month Day Integer Dec C/P Call Put Position Limit
SOXL    2026 12 11 13 000 C P 2 8470 25000000
SOXL    2026 12 11 14 000 C P 2 2106 25000000
SOXL    2026 12 18 40 500 C P 9 1850 25000000
SOXL1   2026 12 11 13 000 C P 0 0 25000000
"""


class TestOI(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads(m.CONFIG.read_text())
        self.cfg["categories"] = {"test": ["SOXL"]}
        self.state = {"tickers": {}, "pending": []}
        self.book = m.parse(TEXT, "SOXL", TODAY, self.cfg)

    def test_occ(self):
        self.assertEqual(self.book[KEY], 8470)
        self.assertEqual(self.book["2026-12-18|CALL|40.5"], 9)
        self.assertNotIn(KEY, m.parse(TEXT, "SOXL", TODAY + dt.timedelta(days=1), self.cfg))

    def test_threshold(self):
        self.cfg["ticker_overrides"]["SOXL"] = dict(min_prev_oi=3000, min_drop_contracts=1500, min_drop_pct=30)
        def check(before, after):
            return m.compare("SOXL", {KEY: before}, {KEY: after}, self.cfg)
        self.assertTrue(check(5000, 3500))
        self.assertFalse(check(5000, 3501))
        self.assertFalse(check(2999, 0))
        self.assertFalse(check(3000, 1600))
        self.assertFalse(check(3000, 9000))

    def test_update_and_replay(self):
        def run(data):
            m.collect(self.cfg, self.state, NOW, lambda *args: data.copy())
        run(self.book)
        self.assertEqual(len(self.state["pending"]), 1)
        self.state["pending"].clear()
        missing = self.book.copy()
        del missing[KEY]
        run(missing)
        self.assertFalse(self.state["pending"])
        self.assertEqual(self.state["tickers"]["SOXL"][KEY], 8470)
        run({**self.book, KEY: 0})
        run({**self.book, KEY: 0})
        self.assertEqual(len(self.state["pending"]), 1)
        self.assertIn("8,470 → 0", self.state["pending"][0])

    def test_failure(self):
        for invalid in ("", "<html>Error</html>", TEXT.replace("SOXL", "SOXL1")):
            with self.assertRaises(ValueError):
                m.parse(invalid, "SOXL", TODAY, self.cfg)
        with self.assertRaises(RuntimeError):
            m.collect(self.cfg, self.state, NOW, lambda *args: None)
        self.assertFalse(self.state["pending"])

    def test_partial_failure(self):
        self.cfg["tickers"] = ["MU"]
        self.state["tickers"] = {"SOXL": self.book.copy(), "MU": {KEY: 5000}}
        bad = m.collect(self.cfg, self.state, NOW,
                        lambda t, *_: {**self.book, KEY: 500} if t == "SOXL" else None)
        self.assertEqual(bad, ["MU"])
        self.assertEqual(self.state["tickers"]["MU"][KEY], 5000)
        self.assertEqual(len(self.state["pending"]), 1)

    def test_temporary_zero_side(self):
        self.state["tickers"] = {"SOXL": self.book.copy()}
        empty = {k: (0 if "|PUT|" in k else v) for k, v in self.book.items()}
        m.collect(self.cfg, self.state, NOW, lambda *args: empty)
        self.assertEqual(self.state["tickers"]["SOXL"][KEY], 8470)
        self.assertFalse(self.state["pending"])

    def test_dry_run(self):
        with patch.object(m.sys, "argv", ["monitor_oi.py", "--dry-run"]), \
                patch.object(m, "save") as save, patch.object(m, "send") as send, \
                patch.object(m, "collect", return_value=[]) as collect:
            m.main()
        collect.assert_called_once()
        save.assert_not_called()
        send.assert_not_called()

    def test_retry_queue(self):
        self.state["pending"] = ["one", "two"]
        with patch.object(m, "save"), patch.object(m, "send", side_effect=[None, RuntimeError()]):
            with self.assertRaises(RuntimeError):
                m.deliver(self.state)
        self.assertEqual(self.state["pending"], ["two"])

    def test_secret_required(self):
        with patch.dict(m.os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                m.webhook()

    def test_mobile_directions(self):
        rows = []
        for ticker, key, old, new in [
            ("SOXX", "2026-12-31|PUT|135", 15354, 4068),
            ("META", "2026-12-18|CALL|410", 2548, 8),
            ("MU", "2026-12-18|PUT|510", 3972, 2433),
        ]:
            rows.extend(m.compare(ticker, {key: old}, {key: new}, self.cfg))
        pages = m.format_alerts(rows, "2026-12-12 14:10 JST")
        self.assertEqual(len(pages), 1)
        msg = pages[0]
        self.assertIn("方向保留", msg)
        self.assertIn("プット減｜2件", msg)
        self.assertIn("■■■ **-73.5%**（-11,286枚）", msg)
        self.assertIn("■□□ **-38.7%**", msg)
        self.assertLess(msg.index("SOXX"), msg.index("MU"))
        self.assertLess(msg.index("コール減"), msg.index("META"))
        self.assertEqual(msg.count("🟢"), 2)
        self.assertEqual(msg.count("🔴"), 2)

    def test_long_message(self):
        rows = [(5000, "PUT", False, "ABC", "2027-01-15", str(n), 10000, 5000)
                for n in range(200)]
        pages = m.format_alerts(rows, "2026-12-12 14:10 JST")
        self.assertGreater(len(pages), 1)
        self.assertEqual(sum(s.count("■■□") for s in pages), 200)
        for msg in pages:
            self.assertIn("プット減", msg)
            self.assertIn("2027-01-15", msg)
            self.assertLessEqual(len(msg.encode("utf-16-le")) // 2, 1850)

    def test_surge_opt_in(self):
        self.cfg["alert_on_surge"] = True
        rows = m.compare("SOXL", {KEY: 0}, {KEY: 5000}, self.cfg)
        page = m.format_alerts(rows, "2026-12-12")[0]
        self.assertIn("プット増", page)
        self.assertIn("0枚から増加", page)
        self.assertNotIn("OI急減", page)


class TestWatch(unittest.TestCase):
    def setUp(self):
        self.key = "2026-12-18|PUT|60"
        self.cfg = json.loads(m.CONFIG.read_text())["put_watch"]
        self.now = NOW.replace(hour=15)
        self.row = dict(ticker="SOXL", day=str(self.now.date()), key=self.key,
                        volume=2000, price=10, strike=60, spot=50, time="14:36")
        self.before = {self.key: 5000, "a|CALL|1": 3, "a|CALL|2": 2, "a|CALL|3": 8}
        self.state = {"tickers":{"SOXL": self.before}, "pending":[]}

    def test_filters(self):
        for override in (dict(volume=100), dict(spot=58), dict(time="13:59"), dict(day="2026-12-10")):
            self.assertEqual(m.watch.ingest(self.state, [{**self.row, **override}], self.cfg, self.now), 0)

    def test_tracking(self):
        early = {**self.row, "time":"13:15", "volume":400}
        m.watch.ingest(self.state, [early], self.cfg, self.now.replace(hour=13))
        for count in [1, 0]:
            self.assertEqual(m.watch.ingest(self.state, [self.row], self.cfg, self.now), count)
        tomorrow = self.now + dt.timedelta(days=1)
        m.watch.reconcile(self.state, "SOXL", self.before, self.before, tomorrow)
        self.assertEqual(len(self.state["pending"]), 1)
        changed = {k: v+1 for k,v in self.before.items()}
        changed[self.key] = 5000
        for _ in range(2):
            m.watch.reconcile(self.state, "SOXL", self.before, changed, tomorrow)
        self.assertEqual(len(self.state["pending"]), 2)
        self.assertIn("積み増しなし", self.state["pending"][1])

    def test_roll(self):
        other = "2026-12-24|PUT|60"
        moved = m.watch.other_leg(self.key, 2000, {other: 120}, {other: 2100})
        self.assertIn("乗り換え", m.watch.verdict(-2000, 2400, moved))
        self.assertIn("不整合", m.watch.verdict(-2000, 100, moved))
        self.assertIn("持ち越し", m.watch.verdict(1200, 2000, None))

    def test_cap_and_slow_volume(self):
        first = {**self.row, "volume": 14000}
        m.watch.ingest(self.state, [first], self.cfg, self.now.replace(hour=13))
        self.assertEqual(m.watch.ingest(self.state, [{**first, "volume":15000}], self.cfg, self.now), 0)
        items = []
        for i in range(20):
            key = "2026-12-18|PUT|" + str(70+i)
            self.before[key] = 2000
            items.append({**first, "key":key, "strike":70+i})
        self.assertEqual(m.watch.ingest(self.state, items, self.cfg, self.now), 2)
        self.assertEqual(m.watch.ingest(self.state, items, self.cfg, self.now), 0)
        self.assertEqual(len(self.state["pending"]), 1)


class TestFastPoll(unittest.TestCase):
    def test_focus_and_expand(self):
        cfg = json.loads(m.CONFIG.read_text())
        cfg["categories"] = {"test": ["SOXL", "AMD"]}
        state = {"tickers": {"SOXL": {KEY: 5000}, "AMD": {KEY: 6000}}, "pending": []}
        calls = []
        fresh = 5000

        def read(ticker, *_):
            calls.append(ticker)
            return {KEY: fresh if ticker == "SOXL" else 6000}

        m.collect(cfg, state, NOW, read, fast=True)
        self.assertEqual(calls, ["SOXL"])
        self.assertEqual(state["tickers"]["AMD"][KEY], 6000)
        fresh = 2500
        calls.clear()
        m.collect(cfg, state, NOW, read, fast=True)
        self.assertEqual(calls, ["SOXL", "AMD"])
        self.assertEqual(len(state["pending"]), 1)
        calls.clear()
        m.collect(cfg, state, NOW, read, fast=True)
        self.assertEqual(len(state["pending"]), 1)
        self.assertEqual(calls, ["SOXL"])
