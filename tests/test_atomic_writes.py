"""Gece işi ürünlerini yazanlar: yarıda kalan yazım son adla yarım dosya bırakmaz; yarım ham gzip okumayı düşürmez."""
import collections
import gzip
import importlib
import json
import os
import pickle
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from eta import correction, evaluate_schedule, gbm_features, uncertainty
from live import selfcheck
from matching import fleet

pm = importlib.import_module("passing.__main__")


class Boom(RuntimeError):
    pass


class Tmp(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def p(self, *parts):
        return os.path.join(self.dir, *parts)

    def put(self, path, data=b"eski"):
        with open(path, "wb") as f:
            f.write(data)


class PassingRun(Tmp):
    def run_main(self, rows):
        c = collections.Counter({"geçiş": 1, "durak": 1})
        argv = ["passing", "run", "--date", "2026-11-12", "--out", self.p("out"), "--raw", self.p("raw"),
                "--cache", self.p("cache")]
        with mock.patch.object(pm, "load_routes", return_value=mock.Mock(routes=[])), \
                mock.patch.object(pm, "build", return_value={}), \
                mock.patch.object(pm, "load_tracks", return_value={}), \
                mock.patch.object(pm, "load_archive_day", return_value=[]), \
                mock.patch.object(pm, "archive_path", return_value="x"), \
                mock.patch.object(pm, "run_day", return_value=(rows, c)), \
                mock.patch.object(sys, "argv", argv), mock.patch("builtins.print"):
            pm.main()
        return self.p("out", "2026-11-12.csv.gz")

    def test_failure_leaves_no_file(self):
        def rows():
            for i in range(5000):
                yield ["t", "l", "r", "v", i, "s", 1.0, 2, 0]
            raise Boom

        with self.assertRaises(Boom):
            self.run_main(rows())
        self.assertEqual(os.listdir(self.p("out")), [])

    def test_success_complete(self):
        path = self.run_main([["t", "l", "r", "v", 1, "s", 1.0, 2, 0]])
        with gzip.open(path, "rt") as f:
            self.assertEqual(f.read().splitlines(), ["task,line,route,vehicle,seq,stop,m,t,gap", "t,l,r,v,1,s,1.0,2,0"])
        self.assertFalse(os.path.exists(path + ".tmp"))


class PickleSave(Tmp):
    def test_failed_dump_keeps_old(self):
        for mod in (uncertainty, correction):
            with self.subTest(mod=mod.__name__):
                path = self.p(mod.__name__ + ".pkl")
                self.put(path, b"eski icerik")
                with mock.patch.object(mod.pickle, "dump", side_effect=Boom), self.assertRaises(Boom):
                    mod.save({"a": 1}, path)
                with open(path, "rb") as f:
                    self.assertEqual(f.read(), b"eski icerik")
                self.assertFalse(os.path.exists(path + ".tmp"))
                mod.save({"a": 1}, path)
                self.assertEqual(mod.load(path), {"a": 1})
                self.assertFalse(os.path.exists(path + ".tmp"))


class GbmFeatures(Tmp):
    def test_write_day_failure(self):
        def rows(*a):
            for _ in range(3000):
                yield {"day": "2026-11-12"}
            raise Boom

        out = self.p("2026-11-12.csv.gz")
        with mock.patch.object(gbm_features, "rows_for_day", rows), self.assertRaises(Boom):
            gbm_features.write_day("2026-11-12", "p", "q", out)
        self.assertEqual(os.listdir(self.dir), [])

    def test_write_day_success(self):
        out = self.p("2026-11-12.csv.gz")
        with mock.patch.object(gbm_features, "rows_for_day", lambda *a: iter([{"day": "2026-11-12"}])):
            self.assertEqual(gbm_features.write_day("2026-11-12", "p", "q", out), 1)
        with gzip.open(out, "rt") as f:
            self.assertEqual(len(f.read().splitlines()), 2)
        self.assertEqual(os.listdir(self.dir), ["2026-11-12.csv.gz"])


class ReportWriters(Tmp):
    def test_write_atomic_keeps_old_on_failure(self):
        for mod in (selfcheck, evaluate_schedule):
            with self.subTest(mod=mod.__name__):
                path = self.p(mod.__name__ + "_daily.csv")
                self.put(path, b"date\n2026-11-01\n")

                def bad(f):
                    f.write("date\n")
                    raise Boom

                with self.assertRaises(Boom):
                    mod._write_atomic(path, bad)
                with open(path, "rb") as f:
                    self.assertEqual(f.read(), b"date\n2026-11-01\n")
                self.assertFalse(os.path.exists(path + ".tmp"))
                mod._write_atomic(path, lambda f: f.write("date\n2026-11-02\n"))
                with open(path) as f:
                    self.assertEqual(f.read(), "date\n2026-11-02\n")
                self.assertFalse(os.path.exists(path + ".tmp"))


class ReportBeforeSummary(Tmp):
    """Gece işi günlük .txt raporunu "adım tamam" sayıyor: özet CSV'den önce yayımlanmamalı (inceleme bulgusu 5).
    Gerçek yazıcılar küçük girdilerle çalıştırılır, ikinci yazım kesilir."""
    DAY = "2026-11-12"

    def inputs(self):
        for d in ("passings", "log", "archive"):
            os.makedirs(self.p(d))
        with gzip.open(self.p("passings", f"{self.DAY}.csv.gz"), "wt") as f:
            f.write("task,line,route,vehicle,seq,stop,m,t,gap\n")
        with gzip.open(self.p("log", f"{self.DAY}_preds.csv.gz"), "wt") as f:
            f.write(",".join(selfcheck.PRED_FIELDS) + "\n")
        with gzip.open(self.p("log", f"{self.DAY}_matches.csv.gz"), "wt") as f:
            f.write(",".join(selfcheck.MATCH_FIELDS) + "\n")
        with gzip.open(self.p("archive", "20261112.json.gz"), "wt") as f:
            json.dump([], f)

    @staticmethod
    def cut_second(mod):
        """İlk yazım gerçek, ikincisi süreç ölümü gibi kesilir; yazılan yolların sırası kaydedilir."""
        real, order = mod._write_atomic, []

        def write(path, fn):
            order.append(os.path.basename(path))
            if len(order) == 2:
                raise Boom
            real(path, fn)
        return write, order

    def test_selfcheck_summary_first(self):
        self.inputs()
        write, order = self.cut_second(selfcheck)
        with mock.patch.object(selfcheck, "_write_atomic", write), mock.patch("builtins.print"), \
                self.assertRaises(Boom):
            selfcheck.evaluate(self.DAY, self.p("log"), self.p("passings"), [self.p("archive")], self.p("rep"))
        self.assertEqual(order, ["daily.csv", f"{self.DAY}.txt"])
        self.assertFalse(os.path.exists(self.p("rep", f"{self.DAY}.txt")))  # adım tamam görünmüyor
        with open(self.p("rep", "daily.csv")) as f:
            self.assertIn(self.DAY, f.read())
        with mock.patch("builtins.print"):  # kesintisiz koşu: ikisi de (ve ek özetler daily_gap/daily_early) yazılır
            selfcheck.evaluate(self.DAY, self.p("log"), self.p("passings"), [self.p("archive")], self.p("rep"))
        self.assertEqual(sorted(os.listdir(self.p("rep"))), ["2026-11-12.txt", "daily.csv", "daily_early.csv",
                                                             "daily_gap.csv"])

    def test_evaluate_schedule_summary_first(self):
        import zipfile
        self.inputs()
        z = self.p("g.zip")
        with zipfile.ZipFile(z, "w") as zz:
            zz.writestr("stops.txt", "stop_id,stop_code\n")
            zz.writestr("stop_times.txt", "trip_id,stop_sequence,stop_id,departure_time\n")
        os.makedirs(self.p("rep"))
        rep, summ = self.p("rep", f"{self.DAY}_schedule.txt"), self.p("rep", "schedule_daily.csv")
        write, order = self.cut_second(evaluate_schedule)
        with mock.patch.object(evaluate_schedule, "_write_atomic", write), mock.patch("builtins.print"), \
                self.assertRaises(Boom):
            evaluate_schedule.evaluate([z], self.p("passings", f"{self.DAY}.csv.gz"), [self.p("archive")],
                                       report=rep, summary=summ, labels=["x"])
        self.assertEqual(order, ["schedule_daily.csv", f"{self.DAY}_schedule.txt"])
        self.assertFalse(os.path.exists(rep))
        with open(summ) as f:
            self.assertIn(self.DAY, f.read())


class PlannedTruncated(Tmp):
    def test_load_planned_keeps_complete_records(self):
        from gtfsprep.planned import load_planned
        path = self.p("2026-11-12.jsonl.gz")
        rec = json.dumps({"ok": True, "params": {"HatKodu": "500T"},
                          "payload": [{"SGUZERAH": "500T_D_D0", "SGUNTIPI": "I", "DT": "06:30"}]}) + "\n"
        with gzip.open(path, "at", encoding="utf-8") as f:
            f.write(rec)
        blob = gzip.compress(rec.replace("500T", "15F").encode() * 500)
        with open(path, "ab") as f:
            f.write(blob[:len(blob) // 2])  # toplayıcı hâlâ ekliyor
        self.assertEqual(load_planned(path)[0], ("500T_D_D0", "I", 6 * 3600 + 30 * 60))


class FleetTruncated(Tmp):
    @staticmethod
    def rec(kapino, saat):
        return json.dumps({"fetched_at_utc": "2026-11-12T10:00:30+00:00", "params": {}, "ok": True,
                           "payload": [{"KapiNo": kapino, "Saat": saat, "Boylam": "29.1", "Enlem": "40.9"}]}) + "\n"

    def test_truncated_last_member(self):
        path = self.p("2026-11-12.jsonl.gz")
        with gzip.open(path, "at", encoding="utf-8") as f:
            f.write(self.rec("A-1", "13:00:00"))
        blob = gzip.compress("".join(self.rec("B-2", f"13:{m:02d}:00") for m in range(60)).encode() * 20)
        with open(path, "ab") as f:
            f.write(blob[:len(blob) // 2])  # toplayıcı ekleme ortasında öldü
        with self.assertRaises(EOFError):  # eski davranış: okuma düşüyordu
            with gzip.open(path, "rt", encoding="utf-8") as f:
                for _ in f:
                    pass
        tracks = fleet.load_tracks(path)
        self.assertIn("A-1", tracks)
        self.assertEqual(len(tracks["A-1"]), 1)


if __name__ == "__main__":
    unittest.main()
