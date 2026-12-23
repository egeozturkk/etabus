"""eta.bench: sabit günlerde Seviye 1/2 karnesi ve eşli karşılaştırma (yapay geçişlerle)."""
import csv
import gzip
import json
import os
import tempfile
import unittest

from eta import bench
from eta.segments import Table

DAY0 = 1791838800  # 2026-10-13 (Salı) 00:00 İstanbul


def write_day(path, day_start, dur=120, n_trips=40, stops=25, slow_from=None):
    """Her 15 dk'da bir sefer; segment süresi sabit (slow_from'dan sonra iki katı)."""
    with gzip.open(path, "wt", newline="") as f:
        w = csv.writer(f)
        w.writerow(["task", "line", "route", "vehicle", "seq", "stop", "m", "t", "gap"])
        for k in range(n_trips):
            t = day_start + 7 * 3600 + k * 900
            for i in range(stops):
                w.writerow([f"{day_start}-{k}", "L1", "R1", f"V{k % 5}", i, f"S{i}", 400 * i, t, 60])
                t += dur * (2 if slow_from and t >= day_start + slow_from else 1)


class BenchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.passings = os.path.join(self.tmp.name, "passings")
        os.makedirs(self.passings)
        for i, d in enumerate(("2026-10-13", "2026-10-14", "2026-10-15")):
            write_day(os.path.join(self.passings, f"{d}.csv.gz"), DAY0 + i * 86400)
        self.cfg = os.path.join(self.tmp.name, "cfg.json")
        with open(self.cfg, "w") as f:
            json.dump({"tune": ["2026-10-15"], "holdout": ["2026-10-14", "2026-09-01"], "exclude": {}}, f)

    def tearDown(self):
        self.tmp.cleanup()

    def run_bench(self, label):
        return bench.bench(self.passings, label, os.path.join(self.tmp.name, f"{label}.json"), ("tune",),
                           table_days=2, sample=1.0, jobs=1, cache=os.path.join(self.tmp.name, "cache"),
                           config=self.cfg)

    def test_steady_day_is_exact_and_table_excludes_test_day(self):
        card = self.run_bench("base")
        day = card["days"]["2026-10-15"]
        self.assertEqual(day["table_days"], ["2026-10-13", "2026-10-14"])
        self.assertEqual(day["dtype"], "H")
        for m in ("seviye 1", "seviye 2"):
            for bk in ("00-05", "05-10", "10-20", "20-40"):
                r = day["results"][m][bk]
                self.assertGreater(r["n"], 0)
                self.assertAlmostEqual(r["mae"], 0, delta=0.05, msg=(m, bk))
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "base.json")))
        self.assertEqual(len(os.listdir(os.path.join(self.tmp.name, "cache"))), 1)
        self.run_bench("again")  # önbellekten aynı sonuç
        with open(os.path.join(self.tmp.name, "again.json")) as f:
            self.assertEqual(json.load(f)["days"], json.loads(json.dumps(card["days"])))

    def test_live_correction_helps_on_slow_day(self):
        write_day(os.path.join(self.passings, "2026-10-15.csv.gz"), DAY0 + 2 * 86400, slow_from=9 * 3600)
        day = self.run_bench("slow")["days"]["2026-10-15"]["results"]
        self.assertLess(day["seviye 2"]["10-20"]["mae"], day["seviye 1"]["10-20"]["mae"])
        self.assertLess(day["seviye 1"]["10-20"]["bias"], 0)  # tablo hızlı sanıyor: erken söyler
        self.assertGreater(day["seviye 1"]["10-20"]["late"], 0)

    def test_select_days_skips_missing_and_rolling(self):
        with open(self.cfg) as f:
            cfg = json.load(f)
        cfg["tune"], cfg["holdout"] = ["2026-10-13"], ["2026-10-14", "2026-09-01"]
        got = bench.select_days(cfg, self.passings, ("tune", "holdout", "new"), rolling=5)
        self.assertEqual(got, [("2026-10-13", "tune"), ("2026-10-14", "holdout"), ("2026-10-15", "new")])

    def test_compare_paired_verdict(self):
        self.assertEqual(bench.verdict([-0.1, -0.02, -0.3]), "İYİ (her gün)")
        self.assertEqual(bench.verdict([0.1, 0.02]), "KÖTÜ (her gün)")
        self.assertEqual(bench.verdict([-0.1, 0.05]), "karışık")
        self.assertEqual(bench.verdict([0.001, -0.002]), "aynı")
        a = self.run_bench("a")
        b = json.loads(json.dumps(a))
        b["label"] = "b"
        b["days"]["2026-10-15"]["results"]["seviye 2"]["10-20"]["mae"] += 0.5
        pb = os.path.join(self.tmp.name, "b.json")
        with open(pb, "w") as f:
            json.dump(b, f)
        text = bench.compare(os.path.join(self.tmp.name, "a.json"), pb)
        self.assertIn("10-20 dk  ort. +0.500", text)
        self.assertIn("KÖTÜ (her gün)", text)

    def test_long_gap_passings_are_not_targets(self):
        table = Table()
        trips = {"t": {"line": "L", "route": "R", "vehicle": "V",
                       "p": [(i, f"S{i}", 400.0 * i, DAY0 + 8 * 3600 + 120 * i, 600 if i == 3 else 60)
                             for i in range(8)]}}
        table.add_trips(trips)
        table.finalize()
        res = bench.evaluate_day(table, trips, share=1.0)
        n = sum(r["n"] for r in res["seviye 1"].values())
        self.assertEqual(n, 8)  # başlangıç S0 → 7 hedeften S3 (aralık 10 dk) çıkar: 6; başlangıç S5 → 2


if __name__ == "__main__":
    unittest.main()
