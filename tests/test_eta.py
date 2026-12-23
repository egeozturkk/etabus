"""ETA Seviye 1–2: yapay seferlerle."""
import unittest

from eta.live import SOURCE_LAG, Live
from eta.segments import Table

T0 = 1792040400  # 2026-10-15 (Perşembe) 08:00 İstanbul


def trip(t0, durations, line="L", gap=60):
    p, t = [], t0
    for i in range(len(durations) + 1):
        p.append((i, f"S{i}", 500.0 * i, t, gap))
        if i < len(durations):
            t += durations[i]
    return {"line": line, "route": "R", "vehicle": "V", "p": p}


class EtaTest(unittest.TestCase):
    def test_segment_median_shared_across_lines(self):
        table = Table()
        table.add_trips({str(k): trip(T0 + 20 * k, [100, 100], line=f"L{k % 2}") for k in range(20)})
        table.finalize()
        v, src = table.seg_time("S0", "S1", 500, "L9", T0 + 120)  # başka hat da aynı segmenti kullanır
        self.assertEqual((v, src), (100, "15dk"))
        v, src = table.seg_time("S5", "S6", 500, "L0", T0)  # bilinmeyen segment: hattın o saatteki hızı
        self.assertEqual(src, "hat hızı")
        self.assertAlmostEqual(v, 100, delta=1)

    def test_weekend_falls_back_to_weekday(self):
        table = Table()
        table.add_trips({str(k): trip(T0 + 60 * k, [100, 100]) for k in range(5)})
        table.finalize()
        v, src = table.seg_time("S0", "S1", 500, "L", T0 + 2 * 86400)  # cumartesi, verisi yok
        self.assertEqual((v, src), (100, "15dk (hafta içi × oran)"))
        table.ratio[("L", "C", 8)] = 0.8  # arşivden: bu hat cumartesi 08'de hafta içinin %80'i
        self.assertAlmostEqual(table.seg_time("S0", "S1", 500, "L", T0 + 2 * 86400)[0], 80)

    def test_thin_slot_shrinks_to_hour(self):
        from eta.segments import EB_K
        table = Table()
        # 08:00–08:14 dilimi: 8 sefer 100 sn; 08:15–08:29 dilimi: tek sefer 200 sn → aynı saat
        table.add_trips({str(k): trip(T0 + 60 * k, [100]) for k in range(8)})
        table.add_trips({"x": trip(T0 + 1200, [200])})
        table.finalize()
        day = (9 * 100 + EB_K * 100) / (9 + EB_K)  # gün ve saat medyanı 100, n=9; tepe (hız) 100
        hour = (9 * 100 + EB_K * day) / (9 + EB_K)
        v, src = table.seg_time("S0", "S1", 500, "L", T0 + 1200)
        self.assertEqual(src, "15dk")
        self.assertAlmostEqual(v, (1 * 200 + EB_K * hour) / (1 + EB_K))  # tek gözlem tabloyu ezmez
        self.assertAlmostEqual(table.seg_time("S0", "S1", 500, "L", T0)[0], (8 * 100 + EB_K * hour) / (8 + EB_K))

    def test_weekend_shares_weekday(self):
        table = Table()
        table.add_trips({str(k): trip(T0 + 60 * k, [100]) for k in range(20)})
        table.add_trips({"c": trip(T0 + 2 * 86400, [300])})  # cumartesi 08:00 tek gözlem
        table.finalize()
        table.ratio[("L", "C", 8)] = 0.8
        v, src = table.seg_time("S0", "S1", 500, "L", T0 + 2 * 86400)
        from eta.segments import EB_K
        est = 100 * 0.8  # tepe: segmentin hafta içi tahmini × oran
        for _ in range(3):  # cumartesi gün, saat, 15 dk düzeyi: her birinde aynı tek gözlem (n=1)
            est = (300 + EB_K * est) / (1 + EB_K)
        self.assertEqual(src, "15dk")
        self.assertAlmostEqual(v, est)  # eski yöntem: 300 (n ≥ 3 yoksa) ya da 80 (cumartesi verisi yoksa)

    def test_save_load_and_old_format(self):
        import os
        import pickle
        import tempfile
        from eta.segments import MIN_N
        table = Table()
        table.add_trips({str(k): trip(T0 + 60 * k, [100, 120]) for k in range(5)})
        table.finalize()
        with tempfile.TemporaryDirectory() as d:
            table.save(os.path.join(d, "t.pkl"))
            t2 = Table.load(os.path.join(d, "t.pkl"))
            for a, b in (("S0", "S1"), ("S1", "S2")):
                self.assertEqual(t2.seg_time(a, b, 500, "L", T0), table.seg_time(a, b, 500, "L", T0))
            self.assertEqual(t2.counts(), table.counts())
            old = {"seg_id": table.seg_id, "med": {k: c[0] for k in table.cell if (c := table.cell_get(k))},
                   "line_speed": table.line_speed, "city_speed": table.city_speed}
            with open(os.path.join(d, "old.pkl"), "wb") as f:
                pickle.dump(old, f)
            t3 = Table.load(os.path.join(d, "old.pkl"))
            self.assertEqual(t3.cell_get(next(iter(t3.cell)))[1], MIN_N)
            v, src = t3.seg_time("S1", "S2", 500, "L", T0)
            self.assertEqual(src, "15dk")
            self.assertTrue(110 < v < 120)  # n = MIN_N varsayılır: hıza biraz çekilir

    def test_live_uses_only_known_observations(self):
        table = Table()
        table.add_trips({str(k): trip(T0 + 60 * k, [100, 100]) for k in range(5)})
        table.finalize()
        # Bugün S0→S1 200 sn sürüyor; gözlem ancak bitiş + aralık + gecikme sonra bilinir.
        today = {"x": trip(T0 + 3600, [200, 100])}
        live = Live(table, today)
        known = T0 + 3600 + 200 + 60 + SOURCE_LAG
        self.assertEqual(live.seg_time("S0", "S1", 500, "L", known - 1, known - 1, 1.0), 100)
        # Tek araçlık gözlem tabloyu ezmez: ağırlık n/(n+RECENT_K) = 1/3 (ufuk 0).
        self.assertAlmostEqual(live.seg_time("S0", "S1", 500, "L", known, known, 1.0), 100 + 100 / 3)

    def test_live_ratio_ramps_with_horizon(self):
        from eta.live import RATIO_RAMP, ramp
        table = Table()
        table.add_trips({str(k): trip(T0 + 60 * k, [100, 100]) for k in range(5)})
        table.finalize()
        live = Live(table, {})
        now = T0 + 7200
        self.assertAlmostEqual(live.seg_time("S0", "S1", 500, "L", now, now, 1.2), 100)  # yakında oran yok
        self.assertAlmostEqual(live.seg_time("S0", "S1", 500, "L", now + RATIO_RAMP / 2, now, 1.2), 110)
        self.assertAlmostEqual(live.seg_time("S0", "S1", 500, "L", now + 2 * RATIO_RAMP, now, 1.2), 120)
        self.assertEqual(ramp(0.9, -60), 1.0)

    def test_live_engine_matches_offline_level2(self):
        """Canlı servisin Seviye 2'si (live.engine.LiveObs) çevrimdışı ölçülenle (eta.live.Live) aynı formül."""
        from live.engine import LiveObs
        table = Table()
        table.add_trips({str(k): trip(T0 + 60 * k, [100, 100]) for k in range(5)})
        table.finalize()
        today = {"x": trip(T0 + 3600, [200, 100]), "y": trip(T0 + 3660, [160, 100])}
        live = Live(table, today)
        obs = LiveObs(table)
        for k, tr in today.items():
            (_, a, m1, t1, _), (_, b, m2, t2, _) = tr["p"][:2]
            obs.add(a, b, m2 - m1, "L", t1, t2 - t1, t2)
        obs.city = 1.2
        now = T0 + 3660 + 160 + 60 + SOURCE_LAG + 60
        for t in (now, now + 600, now + 3000):
            self.assertAlmostEqual(obs.seg_time("S0", "S1", 500, "L", t, now),
                                   live.seg_time("S0", "S1", 500, "L", t, now, 1.2))


if __name__ == "__main__":
    unittest.main()


class CorrectionTest(unittest.TestCase):
    def test_build_factor_apply(self):
        from datetime import datetime
        from eta import correction as C
        from matching.fleet import IST
        now = datetime(2026, 10, 20, 17, 0, tzinfo=IST).timestamp()  # salı 17:00
        rows = [(now, 1800, 1800 * 1.2)] * 100 + [(now + 6 * 3600, 1800, 1800 * 1.0)] * 100  # 17:00 geç, 23:00 değil
        tab = C.build(rows)
        self.assertEqual(C.factor(tab, 120, now), 1.0)  # 5 dk'dan kısa: dokunma
        f17, f23 = C.factor(tab, 1800, now), C.factor(tab, 1800, now + 6 * 3600)
        self.assertGreater(f17, 1.1)
        self.assertLess(f23, f17)
        self.assertAlmostEqual(C.factor(tab, 1800, now + 3600), C.factor(tab, 1800, now + 3 * 3600))  # veri yok: genel
        pred = [(0, "a", now + 280), (1, "b", now + 320), (2, "c", now + 1800)]
        out = C.apply(tab, pred, now)
        self.assertEqual(out[0][2], now + 280)
        self.assertTrue(all(x[2] <= y[2] for x, y in zip(out, out[1:])))
        self.assertGreater(out[2][2], now + 1800)


class TreesTest(unittest.TestCase):
    MODEL = """tree
version=v4
feature_names=a b

Tree=0
num_leaves=3
num_cat=0
split_feature=0 1
threshold=5 2
decision_type=10 2
left_child=1 -1
right_child=-2 -3
leaf_value=1 2 3


Tree=1
num_leaves=1
num_cat=0
leaf_value=0.5


end of trees
"""

    def test_predict_with_missing(self):
        import math
        import tempfile
        from eta.trees import Model
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write(self.MODEL)
        m = Model(f.name)
        self.assertEqual(m.features, ["a", "b"])
        self.assertEqual(m.predict({"a": 6, "b": 0}), 2.5)
        self.assertEqual(m.predict({"a": 3, "b": 1}), 1.5)
        self.assertEqual(m.predict({"a": 3, "b": 5}), 3.5)
        self.assertEqual(m.predict({"a": math.nan}), 1.5)  # a eksik: varsayılan sol; b eksik ve tür "yok": 0


class GbmLiveTest(unittest.TestCase):
    MODEL = """tree
version=v4
feature_names=shown recent_ratio n_ahead

Tree=0
num_leaves=2
num_cat=0
split_feature=1
threshold=1.5
decision_type=10
left_child=-1
right_child=-2
leaf_value=0 600


end of trees
"""

    def test_features_from_engine_state(self):
        import math
        import tempfile
        from datetime import datetime
        from eta.gbm_live import LiveGBM
        from matching.fleet import IST
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write(self.MODEL)
        g = LiveGBM(f.name)
        now = datetime(2026, 10, 15, 8, 0, tzinfo=IST).timestamp()

        class Table:
            def seg_time(self, a, b, dm, line, t):
                return 100.0, 0

        class Obs:
            last = {("b", "c"): (now - 100, 300.0), ("c", "d"): (now - 4000, 50.0)}  # ikincisi 30 dk'dan eski
            table = Table()
        stops = [("a", 0, 0.0), ("b", 0, 1000.0), ("c", 0, 3000.0), ("d", 0, 4000.0)]
        passed = [(0, "a", now - 400), (1, "b", now - 200)]
        v = ("L", "R", [(2, "c", now + 400), (3, "d", now + 700)], 0, 0, [], "", passed)
        rows = g.rows(v, stops, Obs(), now)
        self.assertEqual([r[0] for r in rows], [2, 3])
        f2 = rows[0][4]
        self.assertEqual((f2["own_ratio"], f2["own_ratio_10"]), (2.0, 2.0))  # a→b 200 sn, tabloda 100
        # b→c 2000 m 300 sn'de: kalan 2000 m bu hızla 300 sn, gösterilen 400 → 0,75
        self.assertEqual((f2["n_ahead"], f2["recent_ratio"]), (1, 0.75))
        self.assertEqual(rows[0][3], now + 400)  # oran < 1,5: düzeltme 0
        f3 = rows[1][4]
        self.assertEqual(f3["recent_ratio"], round(3000 / (2000 / 300) / 700, 3))  # c→d kapsanmadı
        pub = g.apply(("L", "R", [(2, "c", now + 400), (3, "d", now + 700)], 0, 0, [], "", passed), stops, Obs(), now)
        self.assertEqual([x[2] for x in pub], [r[3] for r in rows])  # yayın modu: LightGBM varışı, sıra korunur
        v2 = ("L", "R", [(2, "c", now + 400)], 0, 0, [], "", [(1, "b", now - 30)])  # geçiş henüz bilinmiyor
        self.assertTrue(math.isnan(g.rows(v2, stops, Obs(), now)[0][4]["n_ahead"]))
        # toplu yayın: araç araç yayınla aynı; güzergahı bilinmeyen araç olduğu gibi kalır
        Obs.last[("c", "d")] = (now - 100, 10.0)  # d'de recent_ratio < 1,5 olsun, c'de değil → sıra koruması
        v3 = ("L", "R", [(2, "c", now + 400), (3, "d", now + 700)], 0, 0, [], "", [(0, "a", now - 300)])
        out = {"x": v, "y": v3, "z": ("L", "Q", [(0, "a", now + 60)], 0, 0, [], "", [])}
        res = g.apply_all(out, {"R": {"stops": stops}}, Obs(), now)
        self.assertEqual(res["z"], out["z"])
        for k in ("x", "y"):
            self.assertEqual(res[k][2], g.apply(out[k], stops, Obs(), now))
            self.assertEqual(res[k][3:], out[k][3:])
        if g.booster is not None:  # lightgbm kurulu ise: saf Python ağaçlarla aynı sonuç
            pure = LiveGBM(f.name)
            pure.booster = None
            self.assertEqual(pure.apply_all(out, {"R": {"stops": stops}}, Obs(), now), res)


class AsymTest(unittest.TestCase):
    def test_cap_and_monotone_apply(self):
        import random
        import tempfile
        from eta import asym
        random.seed(3)
        rows = []
        for _ in range(4000):
            s = random.uniform(300, 600)
            rows.append((0, s, s + random.gauss(-60, 90)))  # otobüs çoğu zaman 1 dk erken geliyor
        tab = asym.build(rows)
        b = next(x for x in tab["buckets"] if x["lo"] == 300)
        self.assertLessEqual(b["early"], asym.CAP)
        self.assertTrue(b["f"] < 1 or b["c"] > 0)
        with tempfile.TemporaryDirectory() as d:
            asym.save(tab, d + "/a.json")
            t = asym.load(d + "/a.json")
        out = asym.apply(t, [(1, "a", 400.0), (2, "b", 450.0), (3, "c", 900.0)], 0.0)
        ts = [x[2] for x in out]
        self.assertEqual(ts, sorted(ts))
        self.assertLess(ts[0], 400.0)


class GapTest(unittest.TestCase):
    def test_long_gap_passings_not_segments(self):
        from eta.segments import MAX_GAP, segments
        self.assertEqual(len(list(segments(trip(0, [60, 60, 60])))), 3)
        self.assertEqual(list(segments(trip(0, [60, 60, 60], gap=MAX_GAP + 1))), [])  # İBB engeli boşluğundan uydurma
