"""LightGBM eğitimi (eta.gbm): satır örneklemesi ve yayın girdileri. numpy/lightgbm yoksa atlanır (ML ortamında koşar:
~/ml-venv/bin/python -m unittest tests.test_gbm)."""
import csv
import gzip
import importlib.util
import os
import random
import tempfile
import unittest

from eta.gbm_live import LOG_FEATURES
from eta import gbm

HAS_NP = importlib.util.find_spec("numpy") is not None
HAS_LGB = HAS_NP and importlib.util.find_spec("lightgbm") is not None


def write_day(folder, day, n, seed=0):
    """Gerçek süre = gösterilen × aracın kendi temposu: kazanç yalnız own_ratio'dan öğrenilebilir."""
    rnd = random.Random(seed)
    path = os.path.join(folder, f"{day}.csv.gz")
    with gzip.open(path, "wt", newline="") as f:
        w = csv.DictWriter(f, fieldnames=gbm.FIELDS, restval="nan")
        w.writeheader()
        for i in range(n):
            shown, ratio = rnd.uniform(300, 3000), rnd.choice((0.8, 1.2))
            w.writerow({"day": day, "now": 1_797_000_000 + i, "vehicle": "X-1", "line": "D1", "shown": shown, "hour": 10,
                        "dtype": 0, "weekday": 0, "own_ratio": ratio, "own_ratio_10": ratio, "actual": shown * ratio})
    return path


class FeatureTest(unittest.TestCase):
    def test_published_features_are_logged_live(self):
        self.assertEqual(set(gbm.FEATURES) - set(LOG_FEATURES), set())
        self.assertIn("own_ratio", gbm.FEATURES)


@unittest.skipUnless(HAS_NP, "numpy yok")
class SampleTest(unittest.TestCase):
    def test_sample_is_a_repeatable_share_of_every_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [write_day(tmp, d, 2000, i) for i, d in enumerate(("2026-12-01", "2026-12-02"))]
            full, days = gbm.load(paths, gbm.FEATURES)
            self.assertEqual(len(days), 4000)
            a, da = gbm.load(paths, gbm.FEATURES, sample=0.25)
            b, _ = gbm.load(paths, gbm.FEATURES, sample=0.25)
            self.assertEqual(a["shown"].tolist(), b["shown"].tolist())
            for d in ("2026-12-01", "2026-12-02"):
                self.assertAlmostEqual((da == d).sum() / 2000, 0.25, delta=0.05)
            self.assertTrue(set(zip(a["shown"], a["actual"])) <= set(zip(full["shown"], full["actual"])))


@unittest.skipUnless(HAS_LGB, "lightgbm yok")
class TrainTest(unittest.TestCase):
    def test_model_learns_from_own_pace_and_live_reader_accepts_it(self):
        from eta.trees import Model
        with tempfile.TemporaryDirectory() as tmp:
            for i, d in enumerate(("2026-12-01", "2026-12-02")):
                write_day(tmp, d, 4000, i)
            out = os.path.join(tmp, "m.txt")
            gbm.evaluate(tmp, test_days=0, out=out, days=2, sample=0.9)
            m = Model(out)
            self.assertEqual(list(m.features), gbm.FEATURES)
            fn = m.compile()
            row = {"shown": 1500.0, "hour": 10.0, "dtype": 0.0, "weekday": 0.0}
            for ratio in (0.8, 1.2):
                x = [dict(row, own_ratio=ratio, own_ratio_10=ratio).get(k, float("nan")) for k in m.features]
                self.assertAlmostEqual(1500 + fn(x), 1500 * ratio, delta=60)


if __name__ == "__main__":
    unittest.main()
