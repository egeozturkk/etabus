"""Sefer eşleştirme ve GTFS-RT TripUpdate kurma: küçük yapay GTFS ile."""
import io
import os
import tempfile
import unittest
import zipfile
from datetime import datetime

import gzip
import json

from live.serve import arrivals, warm_start
from live.trips import Schedule, assign, publishable, same_trip, trip_update
from matching.fleet import IST


def gtfs(path):
    files = {
        "routes.txt": "route_id,route_code\nR1,A_G_D0\nR2,A_G_D1\n",
        "trips.txt": "trip_id,route_id,service_id\nA_G_D0_I_0800,R1,I\nA_G_D0_I_0810,R1,I\nA_G_D1_I_0805,R2,I\n",
        "stop_times.txt": "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
                          "A_G_D0_I_0800,s1,1,08:00:00,08:00:00\nA_G_D0_I_0810,s1,1,08:10:00,08:10:00\n"
                          "A_G_D1_I_0805,s1,1,08:05:00,08:05:00\n",
        "calendar.txt": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
                        "I,1,1,1,1,1,0,0,20261001,20261031\n",
        "calendar_dates.txt": "service_id,date,exception_type\nI,20261029,2\n",
    }
    with zipfile.ZipFile(path, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)


def at(hhmm, day="2026-10-15"):
    return datetime.fromisoformat(f"{day}T{hhmm}:00").replace(tzinfo=IST).timestamp()


class TripsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        gtfs(os.path.join(self.dir, "g.zip"))
        self.sch = Schedule(os.path.join(self.dir, "g.zip"), self.dir)

    def test_nearest_trip_one_vehicle_per_trip(self):
        m = assign(self.sch, {"v1": ("A_G_D0", [], at("08:01")), "v2": ("A_G_D0", [], at("08:02"))})
        self.assertEqual(m["v1"][0], "A_G_D0_I_0800")  # daha yakın araç alır
        self.assertEqual(m["v2"][0], "A_G_D0_I_0810")

    def test_other_variant_when_chosen_has_no_trip_nearby(self):
        m = assign(self.sch, {"v": ("A_G_D9", [("A_G_D1", 2)], at("08:05"))})
        self.assertEqual(m["v"][0], "A_G_D1_I_0805")
        self.assertEqual(m["v"][3], "A_G_D1")

    def test_holiday_exception_removes_service(self):
        self.assertEqual(self.sch.candidates("A_G_D0", at("08:00", "2026-10-29")), [])

    def test_same_trip_across_code_aliases(self):
        self.assertTrue(same_trip("131T_D_D6327", 1000, "131T_D_D0", 1060))
        self.assertTrue(same_trip("41C_G_D0( 9 - 54 )", 1000, "41C_G_D0", 1000))
        self.assertFalse(same_trip("131T_D_D6327", 1000, "131T_G_D0", 1000))  # ters yön
        self.assertFalse(same_trip("131T_D_D0", 1000, "131T_D_D0", 1300))

    def test_publishable(self):
        info = {"d1": 0, "d2": 0, "headway": 600}
        m = (None, None, at("08:00"), "A_G_D0", info)
        self.assertTrue(publishable(m, at("08:02"), "ilk duraklarda", "A_G_D0"))
        self.assertFalse(publishable(m, at("08:04"), "ilk duraklarda", "A_G_D0"))  # 3 dk'dan fazla
        self.assertFalse(publishable(m, at("08:00") + 30, "geriye hesap", "A_G_D0"))
        self.assertFalse(publishable(m, at("08:02"), "ilk duraklarda", "A_G_D1"))  # varyant değişti, fark ≥1 dk
        short = (None, None, at("08:00"), "A_G_D0", {"d1": 0, "d2": 0, "headway": 240})
        self.assertFalse(publishable(short, at("08:02"), "ilk duraklarda", "A_G_D0"))  # 4 dk aralıkta 2 dk fark

    def test_trip_update_loop_route_maps_forward(self):
        # Halka: X durağı başta ve sonda; başka varyanttan gelen tahmin ikinci X'e oturmalı.
        entry = {"stops": [["X", "", 0, 0, "sx", 1], ["Y", "", 500, 0, "sy", 2], ["X", "", 1000, 0, "sx", 3]]}
        tu = trip_update("t", "20261015", entry, [(5, "Y", 100), (6, "X", 200)], 50, same_variant=False)
        self.assertEqual([s.stop_sequence for s in tu.stop_time_updates], [2, 3])
        tu = trip_update("t", "20261015", entry, [(1, "Y", 100), (2, "X", 200)], 50)
        self.assertEqual([s.stop_sequence for s in tu.stop_time_updates], [2, 3])


class ArrivalsTest(unittest.TestCase):
    def test_unmatched_vehicles_still_listed_by_stop(self):
        out = {"v1": ("16D", "R", [(3, "S3", 1100), (4, "S4", 1300)], 0, 0, [], "", []),
               "v2": ("16D", "R", [(3, "S3", 1050)], 0, 0, [], "", [])}
        res = arrivals(out, {"v1": ("trip1", "20261015", 0, "R")}, {"v1"}, now=1000, horizon=200)
        self.assertEqual([x["vehicle"] for x in res["S3"]], ["v2", "v1"])  # en yakın önce
        self.assertIsNone(res["S3"][0]["trip"])  # seferi belirsiz araç da var
        self.assertNotIn("S4", res)  # ufuk dışında
        res = arrivals(out, {}, set(), now=1000, horizon=200, unc={("*", 0): (-20, 3, 60)})
        self.assertEqual((res["S3"][0]["eta_lo"], res["S3"][0]["eta_hi"]), (1030, 1110))


if __name__ == "__main__":
    unittest.main()


class WarmStartTest(unittest.TestCase):
    def test_history_ingested_last_steps_full(self):
        class Eng:
            def __init__(self):
                self.calls = []

            def ingest(self, fetched, payload):
                self.calls.append(("ingest", payload[0]["i"]))

            def step(self, fetched, payload):
                self.calls.append(("step", payload[0]["i"]))
        with tempfile.TemporaryDirectory() as d:
            t0 = at("08:00")
            with gzip.open(os.path.join(d, "2026-10-15.jsonl.gz"), "at") as f:
                for i in range(10):
                    rec = {"fetched_at_utc": datetime.fromtimestamp(t0 + 60 * i, IST).isoformat(), "ok": True,
                           "payload": [{"i": i}]}
                    f.write(json.dumps(rec) + "\n")
            with open(os.path.join(d, "2026-10-15.jsonl.gz"), "ab") as f:
                f.write(b"\x1f\x8b\x08\x00yarim")  # toplayıcının yarım yazdığı son üye
            eng = Eng()
            warm_start(eng, d, t0 + 60 * 8, history=300, steps=2)  # 03..08
        self.assertEqual(eng.calls, [("ingest", 3), ("ingest", 4), ("ingest", 5), ("ingest", 6),
                                     ("step", 7), ("step", 8)])


class BlockDepartureTest(unittest.TestCase):
    """Blok: A (500T_G_D0 08:00) bitince aynı araç B'ye (500T_D_D0 09:00) çıkar."""

    def setUp(self):
        from live.departures import DeparturePredictor
        t9 = at("09:00")

        class Sched:
            def between(self, code, a, b):
                return [(t9, "B", "20261015")] if code == "500T_D_D0" and a <= t9 <= b else []
        rs = {"500T_G_D0": {"line": "500T", "stops": [["s1"], ["s2"]]},
              "500T_D_D0": {"line": "500T", "stops": [["s2"], ["s1"]]}}
        nxt = {("500T_G_D0", "08:00"): ("500T_D_D0", "09:00")}
        self.dp = DeparturePredictor(Sched(), rs, nxt, {"500T": (60, 300)}, 180)
        self.match = {"v1": ("A", "20261015", at("08:00"), "500T_G_D0", {})}

    def out(self, arrive):
        return {"v1": ("500T", "500T_G_D0", [(1, "s2", arrive)], 0, 0, [], "ilk durak görüldü", [])}

    def test_late_block_shifts_only_when_held_rate_high(self):
        now = at("08:40")
        late = self.out(at("09:20"))
        r = self.dp.predict(late, self.match, now)
        p, dep, veh, sd, code, raw = r["B"]
        self.assertEqual((veh, raw), ("v1", at("09:25")))  # varış + 5 dk mola
        self.assertEqual(dep, at("09:01"))  # öncül oran 0,5 < 0,6: planlı + medyan
        for _ in range(10):
            self.dp.city_held.append(True)
        dep = self.dp.predict(late, self.match, now)["B"][1]
        self.assertEqual(dep, at("09:25"))

    def test_arrival_not_pushed_once_due(self):
        for _ in range(10):
            self.dp.city_held.append(True)
        self.dp.predict(self.out(at("08:50")), self.match, at("08:40"))
        # 08:55: motor hâlâ "varmadı" diyor (terminalde bekliyor), varış 08:58'e itilmiş görünüyor
        r = self.dp.predict(self.out(at("08:58")), self.match, at("08:55"))
        self.assertEqual(self.dp.mem["v1"][1], at("08:50"))
        self.assertEqual(r["B"][1], at("09:01"))  # 08:50 + 5 dk mola < planlı + medyan

    def test_untrusted_match_does_not_pair(self):
        r = self.dp.predict(self.out(at("09:20")), self.match, at("08:40"), trusted=set())
        self.assertIsNone(r["B"][2])

    def test_held_recorded_when_trip_departs(self):
        self.dp.predict(self.out(at("09:20")), self.match, at("08:40"))
        self.dp.predict({}, {"v2": ("B", "20261015", at("09:00"), "500T_D_D0", {})}, at("09:02"))
        self.assertEqual(list(self.dp.city_held), [False])  # B'ye yedek araç çıktı

    def test_spare_vehicle_at_terminal_blocks_shift(self):
        class V:
            def __init__(self, xy, t, trip=None):
                self.pts, self.trip = [(t, *xy)], trip
        now = at("08:40")
        self.dp.xy = {"s2": (1000.0, 0.0)}
        for _ in range(10):
            self.dp.city_held.append(True)
        late = self.out(at("09:20"))
        self.assertEqual(self.dp.predict(late, self.match, now, {"v9": V((5000.0, 0.0), now)})["B"][1], at("09:25"))
        self.assertEqual(self.dp.predict(late, self.match, now, {"v9": V((1100.0, 50.0), now)})["B"][1], at("09:01"))

    def test_not_held_when_block_vehicle_takes_other_trip(self):
        self.dp.predict(self.out(at("09:20")), self.match, at("08:40"))
        self.dp.predict({}, {"v1": ("C", "20261015", at("09:30"), "500T_D_D0", {})}, at("09:32"))
        self.assertEqual(list(self.dp.city_held), [False])


class EngineStateTest(unittest.TestCase):
    def setUp(self):
        from live.engine import LAZY, LiveObs, Vehicle

        class Index:
            routes = [0, 1, 2]

        class Eng:
            pass
        self.LAZY = LAZY
        self.eng = Eng()
        self.eng.index, self.eng.preferred, self.eng.now = Index(), {"v1": "500T_G_D0"}, at("08:00")
        self.eng.obs = LiveObs(table=None)
        self.eng.obs.city = 1.2
        veh = Vehicle()
        veh.pts, veh.near, veh.label = [(at("07:59"), 1.0, 2.0)], [LAZY], "500T"
        self.eng.v = {"v1": veh}

    def fresh(self):
        from live.engine import LiveObs
        e = type(self.eng)()
        e.index, e.v, e.preferred, e.now, e.obs = self.eng.index, {}, {}, None, LiveObs(table=None)
        return e

    def test_roundtrip_keeps_lazy_marker(self):
        from live.serve import load_state, save_state
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.pkl")
            save_state(self.eng, None, path)
            e = self.fresh()
            self.assertTrue(load_state(e, None, path, at("08:05")))
        self.assertIs(e.v["v1"].near[0], self.LAZY)
        self.assertEqual((e.v["v1"].label, e.obs.city, e.preferred["v1"]), ("500T", 1.2, "500T_G_D0"))

    def test_departure_memory_saved_per_predictor_type(self):
        from live.serve import load_state, save_state

        class Block:
            STATE = ("mem", "pending")

        class Model:
            STATE = ("mem", "end_of")
        b, m = Block(), Model()
        b.mem, b.pending, m.mem, m.end_of = {"v1": 1}, {}, {"v2": 2}, {"A": 3}
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.pkl")
            save_state(self.eng, b, path, m)
            b2, m2 = Block(), Model()
            self.assertTrue(load_state(self.fresh(), b2, path, at("08:05"), m2))
            self.assertEqual((b2.mem, m2.end_of), ({"v1": 1}, {"A": 3}))
            m3 = Model()  # yayın moduna geçildi: kayıttaki blok hafızası modele yazılmaz
            self.assertTrue(load_state(self.fresh(), m3, path, at("08:05")))
            self.assertFalse(hasattr(m3, "mem"))

    def test_stale_or_other_index_rejected(self):
        from live.serve import load_state, save_state
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.pkl")
            save_state(self.eng, None, path)
            self.assertFalse(load_state(self.fresh(), None, path, at("08:30")))  # 30 dk eski
            e = self.fresh()
            e.index = type("I", (), {"routes": [0]})()
            self.assertFalse(load_state(e, None, path, at("08:05")))  # güzergah dizini değişmiş


class MetrobusCommonAheadTest(unittest.TestCase):
    def test_prediction_cut_at_branch(self):
        """Ortak koridor 0–3 km; A varyantı 5 km'ye düz devam eder, B 3 km'den sonra sapar. İkisi de aday iken
        tahmin ayrım noktasından sonra kesilir."""
        from live.engine import Engine, Vehicle
        from matching.routes import Route
        ra = Route("34G_G_D0", "34G", "G", "", [(0, 0), (5000, 0)])
        rb = Route("34BZ_G_D0", "34BZ", "G", "", [(0, 0), (3000, 0), (3000, 2000)])
        eng = Engine.__new__(Engine)
        eng.index = type("I", (), {"routes": [ra, rb]})()
        eng.code_ri = {"34G_G_D0": 0, "34BZ_G_D0": 1}
        eng.route_stops = {"34G_G_D0": {"stops": [["s1", "", 1000.0], ["s2", "", 2500.0], ["s3", "", 4000.0]]},
                           "34BZ_G_D0": {"stops": [["s1", "", 1000.0], ["s2", "", 2500.0], ["s9", "", 4000.0]]}}
        veh = Vehicle()
        veh.pts = [(0, 500.0, 0.0)]
        veh.variants = [("34G_G_D0", 0), ("34BZ_G_D0", 0)]
        trip = type("T", (), {"code": "34G_G_D0"})()
        pred = [(0, "s1", 60), (1, "s2", 200), (2, "s3", 400)]
        self.assertEqual(eng.common_ahead(veh, trip, pred), pred[:2])
        veh.pts = [(0, 3800.0, 0.0)]  # 34BZ ayrıldı: aday düşer, tahmin kesilmez
        self.assertEqual(eng.common_ahead(veh, trip, pred[2:]), pred[2:])

    def test_is_metrobus_with_shared_corridor_line(self):
        from live.engine import Engine
        from matching.match import MatchResult
        res = MatchResult(n_points=20)
        res.lines, res.scores = ["34G", "AVR1", "34BZ"], {"34G": 9000, "AVR1": 9000, "34BZ": 8800}
        self.assertTrue(Engine.is_metrobus(res, {"34G": 3, "34C": 2}, {"34G", "34BZ", "AVR1"}))
        self.assertFalse(Engine.is_metrobus(res, {"AVR1": 4}, {"34G", "34BZ", "AVR1"}))  # AVR1 aracı
        self.assertFalse(Engine.is_metrobus(res, {}, {"34G", "34BZ", "AVR1"}))  # geçmiş yok, AVR1 olabilir
        self.assertTrue(Engine.is_metrobus(res, {}, {"34G", "34BZ"}))  # AVR1 çalışmıyor


class LineEvidenceTest(unittest.TestCase):
    def test_map_ages_and_metrobus(self):
        from live.evidence import LineEvidence
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "vmap.json")
            with open(path, "w") as f:
                json.dump({"C-1": {"hatkodu": "15B", "guzergahkodu": "15B_D_D0", "son_konum_zamani": "2026-10-15 08:00:00",
                                   "seen_at_utc": "2026-10-15T05:00:30+00:00"},
                           "M-1": {"hatkodu": "34G", "guzergahkodu": "34G_G_D0", "son_konum_zamani": "2026-10-15 08:00:00",
                                   "seen_at_utc": "2026-10-15T05:00:30+00:00"},
                           "C-2": {"hatkodu": "500T", "guzergahkodu": "500T_G_D0", "son_konum_zamani": "2026-10-15 07:00:00",
                                   "seen_at_utc": "2026-10-15T05:00:30+00:00"}}, f)  # çağrı anında 1 saat bayat
            ev = LineEvidence(map_path=path, metrobus_lines={"34G"})
            ev.refresh(at("08:01"))
        self.assertEqual(ev.line("C-1", at("10:30")), "15B")
        self.assertIsNone(ev.line("C-1", at("11:30")))  # 3 saati geçti
        self.assertEqual(ev.variant("C-1", at("08:10")), "15B_D_D0")
        self.assertIsNone(ev.variant("C-1", at("08:30")))
        self.assertEqual(ev.line("M-1", at("08:15")), "34G")
        self.assertIsNone(ev.line("M-1", at("08:30")))  # Metrobüs: 20 dk
        self.assertIsNone(ev.line("C-2", at("08:05")))

    def test_old_state_without_new_slots(self):
        from live.engine import Vehicle
        from live.serve import fill_new_slots
        veh = Vehicle()
        del veh.cands  # eski koddan kalan nesne
        fill_new_slots({"v1": veh})
        self.assertIsNone(veh.cands)


class ShadowDepartureTest(unittest.TestCase):
    """Gölge kalkış modeli: blokta önceki sefer (A) bitince B için girdiler, kayıt, ölçüm ve eğitim etiketi."""

    def setUp(self):
        from live.departures import ModelDeparturePredictor
        t8, t9 = at("08:00"), at("09:00")

        class Sched:
            by_code = {"500T_G_D0": {}, "500T_D_D0": {}}

            def between(self, code, a, b):
                x = {"500T_G_D0": (t8, "A"), "500T_D_D0": (t9, "B")}.get(code)
                return [(x[0], x[1], "20261015")] if x and a <= x[0] <= b else []

        class Model:
            def predict(self, x):
                return 300.0 if x["blk_state"] == 3 and x["blk_slack"] > 0 else 0.0
        rs = {"500T_G_D0": {"line": "500T", "stops": [["s1"], ["s2"]]},
              "500T_D_D0": {"line": "500T", "stops": [["s2"], ["s1"]]}}
        nxt = {("500T_G_D0", "08:00"): ("500T_D_D0", "09:00")}
        self.mp = ModelDeparturePredictor(Sched(), rs, nxt, Model(), {})

    def run_day(self):
        class Trip:
            done, track = True, [(at("08:59"), 0, 0)]

        class V:
            trip = Trip()
        match = {"v1": ("A", "20261015", at("08:00"), "500T_G_D0", {})}
        self.mp.observe({"v1": (0, 0, 0, 0, at("08:02"))}, match, at("08:03"), {}, {"v1"})
        self.mp.observe({}, {}, at("08:59"), {"v1": V()}, set())

    def test_shadow_rows_use_block_end(self):
        from live.departures import FEATURES
        from live.serve import shadow_rows
        self.run_day()
        self.assertEqual(self.mp.end_of["A"], at("08:59"))
        rows = shadow_rows(self.mp, {}, at("09:00"), [("B", "500T_D_D0", at("09:00"), at("09:03"), None)])
        self.assertEqual(len(rows), 1)
        now, tid, code, p, md, pd, *x = rows[0]
        self.assertEqual((tid, md, pd), ("B", 300, 180))
        f = dict(zip(FEATURES, x))
        self.assertEqual((f["blk_state"], f["blk_slack"], f["lead"]), (3, 120, 0))  # 08:59 + 3 dk mola − 09:00

    def test_state_roundtrip_and_label(self):
        import csv
        from eta.depgbm import FIELDS, label_shadow
        from live.departures import ModelDeparturePredictor
        from live.selfcheck import LiveLog, shadow_report
        from live.replay import actual_departures
        from live.serve import shadow_rows
        self.run_day()
        with tempfile.TemporaryDirectory() as d:
            mp2 = ModelDeparturePredictor(self.mp.schedule, self.mp.rs, {}, self.mp.model, {})
            for k in self.mp.STATE:
                setattr(mp2, k, getattr(self.mp, k))
            self.assertEqual(mp2.end_of, {"A": at("08:59")})
            log = LiveLog(d)
            for t in ("08:45", "09:00"):
                log.write_shadow(at(t), shadow_rows(self.mp, {}, at(t), []))
            arch = os.path.join(d, "20261015.json.gz")
            ms = lambda t: f"/Date({int(at(t) * 1000)})/"  # noqa: E731
            with gzip.open(arch, "wt") as f:
                json.dump([{"SGUZERGAHKODU": "500T_D_D0", "SGOREVDURUM": "T", "DTPLANLANANBASLANGICZAMANI": ms("09:00"),
                            "DTBASLAMAZAMANI": ms("09:04"), "SKAPINUMARA": "v1"}], f)
            shadow = os.path.join(d, "2026-10-15_depshadow.csv.gz")
            lines, summary = shadow_report(shadow, actual_departures(arch))
            self.assertEqual(summary["depm_n"], 2)
            out = os.path.join(d, "lab.csv.gz")
            label_shadow(shadow, arch, out)
            with gzip.open(out, "rt", newline="") as f:
                rows = list(csv.DictReader(f))
        self.assertEqual([r["actual_delay"] for r in rows], ["240", "240"])
        self.assertEqual([r["blk_state"] for r in rows], ["2", "3"])  # 08:45 A izleniyor ve sürüyor, 09:00 bitti
        self.assertTrue(set(FIELDS) <= set(rows[0]))


class SelfcheckTasksTest(unittest.TestCase):
    def test_open_and_previous_day_tasks(self):
        from live.selfcheck import day_tasks, current_task
        ms = lambda t, d="2026-10-15": f"/Date({int(at(t, d) * 1000)})/"  # noqa: E731
        rec = lambda v, code, p, a, b=None, st="T", d="2026-10-15": {  # noqa: E731
            "SKAPINUMARA": v, "SGUZERGAHKODU": code, "SGOREVDURUM": st, "DTPLANLANANBASLANGICZAMANI": ms(p, d),
            "DTBASLAMAZAMANI": ms(a, d), "DTBITISZAMANI": ms(b, d) if b else None}
        with tempfile.TemporaryDirectory() as d:
            for day, rows in (("20261014", [rec("v1", "X_G_D0", "23:30", "23:31", None, d="2026-10-14")]),
                              ("20261015", [rec("v1", "X_D_D0", "01:00", "01:00", "01:40"),
                                            rec("v2", "Y_G_D0", "10:00", "10:02", None, "YK"),
                                            rec("v2", "Y_G_D0", "12:00", "12:00", None, "I")])):
                with gzip.open(os.path.join(d, day + ".json.gz"), "wt") as f:
                    json.dump(rows, f)
            tasks, opens = day_tasks([d], "2026-10-15")
        self.assertEqual(current_task(tasks, opens, "v1", at("00:10"))[2], "X_G_D0")  # önceki günden, bitişsiz
        self.assertEqual(current_task(tasks, opens, "v1", at("01:20"))[2], "X_D_D0")  # sonraki görev başladı
        self.assertEqual(current_task(tasks, opens, "v2", at("11:00"))[2], "Y_G_D0")  # YK, bitişsiz
        self.assertIsNone(current_task(tasks, opens, "v2", at("14:00")))  # 3 saatten uzun sürmüş sayılmaz


class ServiceDayTest(unittest.TestCase):
    def test_holiday_timetable_and_block_reference(self):
        from datetime import date
        from gtfsprep.service_day import service_type
        from live.departures import reference_day
        self.assertEqual(service_type(date(2026, 10, 29)), "C")  # Cumhuriyet Bayramı (perşembe): cumartesi tarifesi
        self.assertEqual(service_type(date(2026, 5, 27)), "P")  # Kurban 1. gün
        self.assertEqual(service_type(date(2026, 10, 27)), "I")
        self.assertEqual(reference_day(date(2026, 10, 29)), date(2026, 10, 24))  # önceki cumartesi tarifeli gün
        self.assertEqual(reference_day(date(2026, 10, 30)), date(2026, 10, 28))  # tatilden sonraki cuma: çarşamba
        self.assertEqual(reference_day(date(2026, 10, 31)), date(2026, 10, 29))  # cumartesi: bayram günü (C)
        self.assertEqual(reference_day(date(2026, 11, 2)), date(2026, 10, 30))  # pazartesi: cuma


class BenchmarkTest(unittest.TestCase):
    def test_asymmetric_windows_and_score(self):
        from live.selfcheck import bench
        pairs = [(60, 20), (60, -80), (60, 40), (60, -100),  # 0–3: erken 30, geç 90
                 (240, 0), (420, 0), (700, 0), (1200, -300)]
        res, score = bench(pairs)
        self.assertEqual(res[(0, 3)], (4, 0.5, 0.25))  # 40 sn erken gelen kaçırtır; 100 sn geç sınır dışı
        self.assertAlmostEqual(score, (0.5 + 1 + 1 + 1) / 4)
        self.assertEqual(res[(15, 30)][1], 1.0)  # uzantı: 5 dk geç içinde
        self.assertIsNone(bench([(60, 0)])[1])  # dört kova dolmadan puan yok


class HoldRateTest(unittest.TestCase):
    def test_line_habit_gates_late_shift(self):
        from live.departures import DeparturePredictor, HOLD_MIN_N
        t9 = at("09:00")

        class Sched:
            def between(self, code, a, b):
                return [(t9, "B", "20261015")] if code == "500T_D_D0" and a <= t9 <= b else []
        rs = {"500T_G_D0": {"line": "500T", "stops": [["s1"], ["s2"]]},
              "500T_D_D0": {"line": "500T", "stops": [["s2"], ["s1"]]}}
        nxt = {("500T_G_D0", "08:00"): ("500T_D_D0", "09:00")}
        match = {"v1": ("A", "20261015", at("08:00"), "500T_G_D0", {})}
        late = {"v1": ("500T", "500T_G_D0", [(1, "s2", at("09:20"))], 0, 0, [], "ilk durak görüldü", [])}
        keeps = DeparturePredictor(Sched(), rs, nxt, {"500T": (60, 300)}, 180, hold={"500T": [40, 39]})
        self.assertEqual(keeps.predict(late, match, at("08:40"))["B"][1], at("09:25"))  # canlı oran öncülü düşük olsa da
        swaps = DeparturePredictor(Sched(), rs, nxt, {"500T": (60, 300)}, 180, hold={"500T": [40, 30]})
        self.assertEqual(swaps.predict(late, match, at("08:40"))["B"][1], at("09:01"))  # sık yedek: kaydırma yok
        few = DeparturePredictor(Sched(), rs, nxt, {"500T": (60, 300)}, 180, hold={"500T": [HOLD_MIN_N - 1, 9]})
        self.assertEqual(few.predict(late, match, at("08:40"))["B"][1], at("09:01"))  # az veri: canlı orana düş


class CoverageTest(unittest.TestCase):
    def test_in_service_vs_predicted_and_published(self):
        from live.selfcheck import coverage
        tasks = {"v1": [(at("08:00"), at("09:00"), "A_G_D0", at("08:00"))],
                 "v2": [(at("08:00"), at("09:00"), "B_G_D0", at("08:00"))],
                 "v3": [(at("10:00"), at("11:00"), "C_G_D0", at("10:00"))]}  # o an seferde değil
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "m.csv.gz")
            with gzip.open(path, "wt") as f:
                f.write("now,vehicle,published\n")
                f.write(f"{int(at('08:30'))},v1,1\n{int(at('08:30'))},v3,0\n")
            hours = coverage(tasks, {}, path)
        self.assertEqual(hours[8], [2, 1, 1])  # v1, v2 seferde; v1 tahminli ve yayınlı; v3 sayılmaz


class OnTimeDepartureTest(unittest.TestCase):
    def test_tracked_inbound_published_on_time(self):
        from live.serve import departure_updates
        now, p = at("08:50"), at("09:00")

        class Pred:
            def predict(self, out, matched, now, vehicles, trusted):
                return {"B": (p, p + 60, "v1", "20261015", "R1", p + 60),  # aracı izleniyor, zamanında
                        "C": (p, p + 60, None, "20261015", "R1", p + 60),  # aracı bilinmiyor
                        "D": (p, p + 900, "v2", "20261015", "R1", p + 900)}  # 15 dk geç

        class Eng:
            v = {}
            route_stops = {"R1": {"stops": [("s1", 0, 0.0, 0, "s1", 1)]}}
        ups, rows = departure_updates(Pred(), Eng(), {}, {}, set(), now)
        got = {r[0]: r[3] - r[2] for r in rows}
        self.assertEqual(got, {"B": 0, "D": 900 - 180})  # D'de 3 dk pay düşülür; C yayınlanmaz
        self.assertEqual(len(ups), 2)


class BlockConfirmTest(unittest.TestCase):
    def test_agree_opens_conflict_holds(self):
        from live.trips import BlockConfirm
        t8, t9 = at("08:00"), at("09:00")
        bc = BlockConfirm(lambda c, p: ("X_D_D0", t9) if (c, p) == ("X_G_D0", t8) else None)
        a = ("X_G_D0_I_0800", "20261015", t8, "X_G_D0")
        self.assertIsNone(bc.judge("v1", a, t8, "X_G_D0"))  # önceki yayın yok
        bc.published("v1", a)
        self.assertIsNone(bc.judge("v1", a, t8 + 60, "X_G_D0"))  # hâlâ aynı sefer
        b = ("X_D_D0_I_0900", "20261015", t9, "X_D_D0")
        self.assertEqual(bc.judge("v1", b, t9 + 600, "X_D_D0"), "agree")  # 10 dk geç ama blok doğruluyor
        self.assertEqual(bc.judge("v1", b, t9 + 700, "X_D_D0"), "agree")  # sefer boyunca sürer
        c = ("X_D_D0_I_0915", "20261015", at("09:15"), "X_D_D0")
        bc2 = BlockConfirm(bc.next_of)
        bc2.published("v2", a)
        self.assertEqual(bc2.judge("v2", c, t9 + 600, "X_D_D0"), "conflict")  # blok 09:00 diyor, eşleşme 09:15
