"""Canlı motorun filo kaydı ayrıştırması: bozuk kayıt yalnız kendisi atlanır, görüntünün kalanı işlenir."""
import logging
import pickle
import unittest
from datetime import datetime, timedelta, timezone

from live import engine as E
from live.engine import Engine

T0 = datetime(2026, 11, 13, 7, 0, 30, tzinfo=timezone.utc)  # İstanbul 10:00:30


class Index:
    routes = []

    def near_compact(self, x, y):
        return ()


def eng():
    return Engine(Index(), {}, None, {})


def rec(k, saat="10:00:00", lon="29.05", lat="41.05"):
    return {"KapiNo": k, "Saat": saat, "Boylam": lon, "Enlem": lat, "Hiz": "0"}


def good(minute=0):
    return [rec("A-001", f"10:{minute:02d}:00", f"{29.05 + minute / 100:.4f}", "41.0500"),
            rec("B-002", f"10:{minute:02d}:10", "29.1000", f"{40.99 + minute / 100:.4f}")]


class IngestTest(unittest.TestCase):
    def assert_skips(self, bad_recs):
        """Her bozuk kayıt tek başına atlanır, aynı görüntüdeki geçerli araçlar güncellenir, istisna çıkmaz."""
        for b in bad_recs:
            with self.subTest(rec=b):
                e = eng()
                with self.assertLogs("live", logging.WARNING):
                    e.ingest(T0, good()[:1] + [b] + good()[1:])
                self.assertEqual(sorted(e.v), ["A-001", "B-002"])
                self.assertEqual(e.stats["atlanan filo kaydı"], 1)

    def test_hour_24_and_above(self):
        self.assert_skips([rec("X", "24:00:00"), rec("X", "25:00:00"), rec("X", "10:60:00"), rec("X", "10:00:61"),
                           rec("X", "-1:00:00"), rec("X", "9" * 30 + ":00:00")])

    def test_empty_or_malformed_time(self):
        x = rec("X")
        del x["Saat"]
        self.assert_skips([rec("X", ""), rec("X", "10:00"), rec("X", "10:00:00:00"), rec("X", "ab:cd:ef"),
                           rec("X", None), rec("X", 1000), rec("X", " "), x])

    def test_bad_coordinates(self):
        x = rec("X")
        del x["Enlem"]
        self.assert_skips([rec("X", lon="abc"), rec("X", lon=""), rec("X", lat=None), rec("X", lon="nan"),
                           rec("X", lat="inf"), rec("X", lon="-inf"), rec("X", lat="41,05"), rec("X", lon=[1]), x])

    def test_bad_door_number_or_record(self):
        x = rec("X")
        del x["KapiNo"]
        self.assert_skips([rec(None), rec(""), rec(["X"]), rec({"a": 1}), x, None, "kayıt", 5, ["X"]])

    def test_mixed_snapshot_same_state_as_clean(self):
        bad = [rec("X", "25:00:00"), rec("Y", lon="nan"), rec(""), None, rec("Z", "10:00")]
        clean, mixed = eng(), eng()
        for minute in range(6):
            fetched = T0 + timedelta(minutes=minute)
            clean.ingest(fetched, good(minute))
            payload = good(minute)
            payload[1:1] = bad
            with self.assertLogs("live", logging.WARNING) if minute == 0 else _no_logs(self, "live"):
                mixed.ingest(fetched, payload)
        self.assertEqual(pickle.dumps(mixed.v), pickle.dumps(clean.v))  # geçerli kayıtlar için aynı durum
        self.assertEqual(len(mixed.v["A-001"].pts), 6)
        self.assertEqual(mixed.stats["atlanan filo kaydı"], 6 * len(bad))
        self.assertNotIn("atlanan filo kaydı", clean.stats)  # temiz görüntüde istatistik değişmez

    def test_clean_snapshot_no_log_no_counter(self):
        e = eng()
        with _no_logs(self, "live"):
            e.ingest(T0, good())
        self.assertEqual(dict(e.stats), {})

    def test_summary_log_sparse(self):
        e = eng()
        bad = [rec("X", "25:00:00"), rec("Y", "26:00:00"), rec("Z", lon="x")]
        with self.assertLogs("live", logging.WARNING) as cm:
            e.ingest(T0, good() + bad)
        self.assertEqual(len(cm.records), 1)  # görüntü başına tek özet satırı
        msg = cm.records[0].getMessage()
        self.assertIn("bu görüntüde 3", msg)
        self.assertIn("25:00:00", msg)  # örnek kayıt
        for minute in range(1, E.SKIP_LOG_EVERY // 60):
            with _no_logs(self, "live"):
                e.ingest(T0 + timedelta(minutes=minute), good(minute) + bad)
        with self.assertLogs("live", logging.WARNING) as cm:
            e.ingest(T0 + timedelta(seconds=E.SKIP_LOG_EVERY), good(10) + bad)
        self.assertEqual(len(cm.records), 1)
        n = E.SKIP_LOG_EVERY // 60
        self.assertIn(f"son özetten beri {3 * n}", cm.records[0].getMessage())
        self.assertIn(f"toplam {3 * (n + 1)}", cm.records[0].getMessage())
        self.assertEqual(e.stats["atlanan filo kaydı"], 3 * (n + 1))

    def test_last_ingest_counts(self):
        e = eng()
        self.assertIsNone(e.last_ingest)
        e.ingest(T0, good())
        self.assertEqual(e.last_ingest, (T0.timestamp(), 2, 0))
        with self.assertLogs("live", logging.WARNING):
            e.ingest(T0 + timedelta(minutes=1), good(1) + [rec("X", "25:00:00"), None, rec("")])
        self.assertEqual(e.last_ingest, ((T0 + timedelta(minutes=1)).timestamp(), 5, 3))
        e.ingest(T0 + timedelta(minutes=2), [])  # boş görüntü
        self.assertEqual(e.last_ingest, ((T0 + timedelta(minutes=2)).timestamp(), 0, 0))
        e.ingest(T0 + timedelta(minutes=3), iter(good(3)))  # uzunluğu olmayan yineleyici: kayıt sayısı bilinmiyor
        self.assertEqual(e.last_ingest, ((T0 + timedelta(minutes=3)).timestamp(), None, 0))
        self.assertEqual(len(e.v["A-001"].pts), 3)
        self.assertEqual(e.stats["atlanan filo kaydı"], 3)

    def test_long_example_truncated(self):
        e = eng()
        with self.assertLogs("live", logging.WARNING) as cm:
            e.ingest(T0, [rec("X" * 1000, "25:00:00")])
        self.assertLess(len(cm.records[0].getMessage()), 500)

    def test_step_survives_bad_record(self):
        e = eng()
        with self.assertLogs("live", logging.WARNING):
            out = e.step(T0, good() + [rec("X", "25:00:00")])
        self.assertEqual(out, {})
        self.assertEqual(sorted(e.v), ["A-001", "B-002"])


class _no_logs:
    """assertNoLogs (3.10+) yerine: blokta logger'a WARNING ve üstü yazılmadığını doğrular."""

    def __init__(self, tc, name):
        self.tc, self.logger, self.records = tc, logging.getLogger(name), []

    def __enter__(self):
        self.h = logging.Handler(logging.WARNING)
        self.h.emit = self.records.append
        self.logger.addHandler(self.h)

    def __exit__(self, *exc):
        self.logger.removeHandler(self.h)
        if exc[0] is None:
            self.tc.assertEqual([r.getMessage() for r in self.records], [])


if __name__ == "__main__":
    unittest.main()
