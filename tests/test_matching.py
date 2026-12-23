"""İz eşleştirme: yapay düz güzergahlarla (gerçek veri gerekmez)."""
import unittest

from matching.departure import departures
from matching.match import MatchResult, match, moving_points
from matching.routes import Route, RouteIndex
from matching.score import FEATURES, Model, features, train


def straight(code, line, x0, y0, x1, y1, n=50):
    pts = [(x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n) for i in range(n + 1)]
    return Route(code, line, "GİDİŞ", code, pts)


class MatchTest(unittest.TestCase):
    def setUp(self):
        # A ve B aynı yolu paylaşıyor, 3 km'de B sağa ayrılıyor; C ters yönde aynı yol.
        a = straight("A_G_D0", "A", 0, 0, 6000, 0)
        b1 = Route("B_G_D0", "B", "GİDİŞ", "B", straight("x", "x", 0, 0, 3000, 0).pts[:-1]
                   + list(straight("x", "x", 3000, 0, 3000, 3000).pts))
        c = straight("C_D_D0", "C", 6000, 0, 0, 0)
        self.index = RouteIndex([a, b1, c], tol=60)

    def track(self, coords, t0=0.0, dt=60.0):
        return [(t0 + i * dt, x, y) for i, (x, y) in enumerate(coords)]

    def test_shared_corridor_is_ambiguous_then_resolved(self):
        shared = self.track([(i * 250, 10) for i in range(11)])  # 0–2500 m, ortak kısım
        r = match(self.index, moving_points(shared, 0, 1e9))
        self.assertEqual(set(r.lines), {"A", "B"})  # C ters yönde: elenir
        past_fork = self.track([(i * 250, 10) for i in range(11)] + [(3000 + i * 250, 5) for i in range(1, 8)])
        r = match(self.index, moving_points(past_fork, 0, 1e9))
        self.assertEqual(r.lines, ["A"])
        self.assertEqual(self.index.routes[r.routes["A"]].code, "A_G_D0")

    def test_single_gps_outlier_at_end_does_not_break(self):
        pts = [(i * 250, 10) for i in range(11)] + [(3000 + i * 250, 5) for i in range(1, 8)] + [(4800, 150)]
        r = match(self.index, moving_points(self.track(pts), 0, 1e9))
        self.assertEqual(r.lines, ["A"])

    def test_stationary_vehicle_has_no_candidates(self):
        r = match(self.index, moving_points(self.track([(100, 0)] * 10), 0, 1e9))
        self.assertEqual(r.status, "none")


class DepartureTest(unittest.TestCase):
    def setUp(self):
        # B, A'nın ortasından (2000 m) başlıyor: A'da geçen araç B'nin başından "kalkmış" görünmemeli.
        self.index = RouteIndex([straight("A_G_D0", "A", 0, 0, 6000, 0),
                                 straight("B_G_D0", "B", 2000, 0, 8000, 0)], tol=60)

    def deps(self, track):
        pts = moving_points(track, 0, 1e9)
        return [self.index.routes[ri].line for _, ri in departures(self.index, pts, [self.index.near(x, y) for _, x, y in pts])]

    def test_dwell_then_leave_is_departure(self):
        track = [(0, 2000, 5), (600, 2000, 5)] + [(600 + 60 * i, 2000 + 200 * i, 5) for i in range(1, 6)]
        self.assertIn("B", self.deps(track))

    def test_passing_through_is_not_departure(self):
        track = [(60 * i, 1000 + 200 * i, 5) for i in range(15)]
        self.assertEqual(self.deps(track), [])


class ScoreTest(unittest.TestCase):
    def test_features_and_veto(self):
        res = MatchResult(10, path_len=5000.0, scores={"A": 5000.0, "B": 4800.0})
        f = dict(features(res, ["A", "B"], {"A": 5}, today_line="A"))
        self.assertEqual(len(f["A"]), len(FEATURES))
        # A'yı ayıran özellik (geçmiş, bugünkü etiket) öğrenilir; B düşük olasılık alır.
        X = [f["A"], f["B"]] * 50
        y = [1.0, 0.0] * 50
        m = train(X, y, epochs=200)
        self.assertGreater(m.prob(f["A"]), 0.8)
        self.assertLess(m.prob(f["B"]), 0.2)
        self.assertEqual(m.choose(list(f.items()), 0.5)[0], "A")
        self.assertEqual(Model.load_dict(m.to_dict()).prob(f["A"]), m.prob(f["A"]))


if __name__ == "__main__":
    unittest.main()


class TaskWindowsTest(unittest.TestCase):
    def test_bad_start_missing_end_and_too_long(self):
        from matching.history import task_windows
        d = lambda s: f"/Date({int(s * 1000)})/"
        t = 1792170000
        rows = [
            {"SKAPINUMARA": "A", "SGOREVDURUM": "T", "DTBASLAMAZAMANI": d(t), "DTBITISZAMANI": d(t + 3600),
             "DTPLANLANANBASLANGICZAMANI": d(t)},  # sağlam
            {"SKAPINUMARA": "A", "SGOREVDURUM": "T", "DTBASLAMAZAMANI": d(t + 4000), "DTBITISZAMANI": None,
             "DTPLANLANANBASLANGICZAMANI": d(t + 3900)},  # bitiş yok: sonraki görevle kapanır
            {"SKAPINUMARA": "A", "SGOREVDURUM": "T", "DTBASLAMAZAMANI": "/Date(978296400000)/",
             "DTBITISZAMANI": d(t + 12000), "DTPLANLANANBASLANGICZAMANI": d(t + 8000)},  # 2001-01-01 başlangıç
            {"SKAPINUMARA": "B", "SGOREVDURUM": "T", "DTBASLAMAZAMANI": d(t), "DTBITISZAMANI": d(t + 6 * 3600),
             "DTPLANLANANBASLANGICZAMANI": d(t)},  # 6 saat: atılır
            {"SKAPINUMARA": "C", "SGOREVDURUM": "I", "DTBASLAMAZAMANI": d(t), "DTBITISZAMANI": d(t + 60),
             "DTPLANLANANBASLANGICZAMANI": d(t)},  # iptal
        ]
        got = sorted((r["SKAPINUMARA"], a - t, b - t, fix) for r, a, b, fix in task_windows(rows))
        self.assertEqual(got, [("A", 0, 3600, ""), ("A", 4000, 6200, "bitiş sonraki görevden"),
                               ("A", 6200, 12000, "başlangıç planlıdan")])
