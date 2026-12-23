"""Durak geçiş zamanları: yapay güzergahla (gerçek veri gerekmez)."""
import unittest

from matching.routes import Route
from passing.compute import passings, project_track
from passing.stops import project_first


def out_and_back():
    # 0→3000 m doğuya, sonra aynı yoldan geri (güzergah kendi üstünden geçiyor).
    pts = [(x, 0.0) for x in range(0, 3001, 100)] + [(x, 5.0) for x in range(2900, -1, -100)]
    return Route("R_G_D0", "R", "GİDİŞ", "R", pts)


class PassingTest(unittest.TestCase):
    def test_stop_projects_to_first_pass_not_return_leg(self):
        r = out_and_back()
        d, m = project_first(r, 1000, 3, 0, r.length, 60)
        self.assertAlmostEqual(m, 1000, delta=5)
        d, m = project_first(r, 1000, 3, 3000, r.length, 60)  # dönüş kolunda aranırsa dönüşte bulunur
        self.assertAlmostEqual(m, 5000, delta=10)

    def test_passing_time_is_interpolated_and_track_does_not_jump_to_return_leg(self):
        r = out_and_back()
        # 60 sn'de bir 500 m; 1000 m'de 2 dk bekleme.
        track = [(0, 0, 0), (60, 500, 0), (120, 1000, 0), (240, 1000, 0), (300, 1500, 0), (360, 2000, 0)]
        tr = project_track(r, track)
        self.assertLess(max(m for _, m in tr), 2100)
        stops = [("A", "A", 250.0, 0), ("B", "B", 1000.0, 0), ("C", "C", 1750.0, 0)]
        got = {code: t for _, code, _, t, _ in passings(tr, stops)}
        self.assertEqual(got["A"], 30)
        self.assertEqual(got["B"], 240)  # beklediği duraktan ayrılış
        self.assertEqual(got["C"], 330)


if __name__ == "__main__":
    unittest.main()
