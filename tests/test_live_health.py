"""Gece işi ürünlerinin yaş izlemesi (live.health): sahte dosyalar (tmp dizin + os.utime), ağ yok."""
import argparse
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

from tests._env import scale
from live import health
from live.health import (CLOCK_SKEW, DAY, HOUR, THRESHOLDS, Monitor, assess, load_with_mtime, loaded_mtime,
                         serve_products, table_ages)
from live.serve import Feed, http_server

NOW = 1_800_000_000.0
FILES = {"segment_table": "segment_table.pkl", "asym": "asym_gbm.json", "priors": "priors.pkl", "gbm": "gbm_live.txt"}


class Files:
    """tmp dizinde dört ürün dosyası; yaşlar sn cinsinden (NOW'a göre)."""

    def __init__(self, test):
        self.dir = tempfile.mkdtemp()
        test.addCleanup(shutil.rmtree, self.dir, True)

    def path(self, name):
        return os.path.join(self.dir, FILES[name])

    def put(self, name, age):
        p = self.path(name)
        with open(p, "wb") as f:
            f.write(b"x")
        os.utime(p, (NOW - age, NOW - age))
        return NOW - age

    def products(self, ages, loaded_ages=None):
        """ages: ad → disk yaşı (None: dosya yok); loaded_ages: ad → yüklenen sürümün yaşı (varsayılan disk yaşı)."""
        out = {}
        for name in THRESHOLDS:
            age = ages.get(name)
            if age is not None:
                self.put(name, age)
            la = (loaded_ages or {}).get(name, age)
            out[name] = (self.path(name), NOW - la if la is not None and name != "priors" else None)
        return out


def by_name(tables):
    return {t["name"]: t for t in tables}


class AssessTest(unittest.TestCase):
    def test_pure_with_now(self):
        r = assess("segment_table", "x.pkl", NOW - 10 * HOUR, NOW - 10 * HOUR, NOW)
        self.assertEqual(r["status"], "fresh")
        self.assertEqual(r["age_s"], 10 * HOUR)
        self.assertEqual(r["threshold_s"], 36 * HOUR)
        self.assertEqual(r["loaded_mtime"], int(NOW - 10 * HOUR))
        self.assertTrue(r["loaded_mtime_ist"].endswith("+03:00"))
        for k in ("name", "status", "age_s", "threshold_s", "loaded_mtime", "disk_mtime", "reload_pending"):
            self.assertIn(k, r)
        # aynı girdi, sonraki an: bayat
        self.assertEqual(assess("segment_table", "x.pkl", NOW - 10 * HOUR, NOW - 10 * HOUR, NOW + 30 * HOUR)["status"],
                         "stale")

    def test_thresholds(self):
        self.assertEqual(THRESHOLDS, {"segment_table": 36 * HOUR, "asym": 36 * HOUR, "priors": 9 * DAY,
                                      "gbm": 9 * DAY})

    def test_boundary(self):
        f = Files(self)
        for name, thr in THRESHOLDS.items():
            with self.subTest(name=name):
                young = by_name(table_ages(f.products({name: thr - 1}), NOW))[name]
                self.assertEqual(young["status"], "fresh")
                self.assertIsNone(young["message"])
                old = by_name(table_ages(f.products({name: thr + 1}), NOW))[name]
                self.assertEqual(old["status"], "stale")
                self.assertEqual(old["age_s"], thr + 1)
                self.assertIn("bayat", old["message"])

    def test_daily_and_weekly_separate(self):
        f = Files(self)
        t = by_name(table_ages(f.products({n: 2 * DAY for n in THRESHOLDS}), NOW))
        self.assertEqual(t["segment_table"]["status"], "stale")
        self.assertEqual(t["asym"]["status"], "stale")
        self.assertEqual(t["priors"]["status"], "fresh")
        self.assertEqual(t["gbm"]["status"], "fresh")

    def test_loaded_stale_disk_newer(self):
        f = Files(self)
        t = by_name(table_ages(f.products({"segment_table": 2 * HOUR, "gbm": DAY},
                                          {"segment_table": 4 * DAY, "gbm": 10 * DAY}), NOW))
        for name in ("segment_table", "gbm"):
            self.assertEqual(t[name]["status"], "stale")
            self.assertTrue(t[name]["reload_pending"])
            self.assertIn("yeniden başlatılmamış", t[name]["message"])
            self.assertIn("systemctl restart istmap-live", t[name]["message"])
        self.assertEqual(t["segment_table"]["age_s"], 4 * DAY)  # yaş yüklü sürümün

    def test_loaded_fresh_disk_newer_no_warning(self):
        f = Files(self)
        t = by_name(table_ages(f.products({"segment_table": HOUR}, {"segment_table": 20 * HOUR}), NOW))
        self.assertEqual(t["segment_table"]["status"], "fresh")
        self.assertTrue(t["segment_table"]["reload_pending"])
        self.assertIsNone(t["segment_table"]["message"])

    def test_stale_without_newer_disk(self):
        f = Files(self)
        r = by_name(table_ages(f.products({"segment_table": 3 * DAY}), NOW))["segment_table"]
        self.assertEqual(r["status"], "stale")
        self.assertFalse(r["reload_pending"])
        self.assertIn("gece işini kontrol", r["message"])

    def test_priors_disk_age_only(self):
        f = Files(self)
        f.put("priors", 10 * DAY)
        r = assess("priors", f.path("priors"), NOW - HOUR, health.file_mtime(f.path("priors")), NOW)
        self.assertEqual(r["status"], "stale")
        self.assertEqual(r["age_s"], 10 * DAY)
        self.assertIsNone(r["loaded_mtime"])
        self.assertFalse(r["reload_pending"])
        self.assertEqual(r["age_basis"], "disk")

    def test_missing_and_not_used(self):
        f = Files(self)
        products = f.products({"segment_table": HOUR, "priors": DAY})
        products["gbm"] = (None, None)  # LightGBM kapalı
        t = by_name(table_ages(products, NOW))
        self.assertEqual(t["asym"]["status"], "missing")
        self.assertIn("dosyası yok", t["asym"]["message"])
        self.assertIsNone(t["asym"]["age_s"])
        self.assertEqual(t["gbm"]["status"], "not_used")
        self.assertIsNone(t["gbm"]["message"])

    def test_missing_at_load_present_now(self):
        f = Files(self)
        f.put("asym", HOUR)
        r = by_name(table_ages({"asym": (f.path("asym"), None)}, NOW))["asym"]
        self.assertEqual(r["status"], "missing")
        self.assertTrue(r["reload_pending"])
        self.assertIn("systemctl restart istmap-live", r["message"])


class ClockSkewTest(unittest.TestCase):
    def test_future_mtime_warns(self):
        f = Files(self)
        for name in THRESHOLDS:
            with self.subTest(name=name):
                r = by_name(table_ages(f.products({name: -30 * DAY}), NOW))[name]
                self.assertEqual(r["status"], "clock_skew")
                self.assertIn("saat tutarsızlığı", r["message"])
                self.assertIn("gelecekte", r["message"])
                self.assertEqual(r["age_s"], -30 * DAY)

    def test_tolerance_boundary(self):
        f = Files(self)
        for name in THRESHOLDS:
            with self.subTest(name=name):
                r = by_name(table_ages(f.products({name: -(CLOCK_SKEW - 1)}), NOW))[name]
                self.assertEqual(r["status"], "fresh")
                self.assertEqual(r["age_s"], 0)
                self.assertIsNone(r["message"])
                r = by_name(table_ages(f.products({name: -(CLOCK_SKEW + 1)}), NOW))[name]
                self.assertEqual(r["status"], "clock_skew")

    def test_loaded_version_decides(self):  # yüklü sürüm gelecekte, disk normal: yine clock_skew
        r = assess("segment_table", "x.pkl", NOW + 2 * DAY, NOW - HOUR, NOW)
        self.assertEqual(r["status"], "clock_skew")

    def test_warning_logged(self):
        f = Files(self)
        m = Monitor(f.products({"segment_table": HOUR, "asym": HOUR, "priors": -30 * DAY, "gbm": DAY}), None)
        with self.assertLogs("live", "WARNING") as cm:
            st = m.check(NOW)
        self.assertEqual(len(st["warnings"]), 1)
        self.assertTrue(any("saat tutarsızlığı" in o and o.startswith("WARNING") for o in cm.output))
        f.put("priors", HOUR)  # saat düzeldi / dosya yeniden yazıldı: INFO
        with self.assertLogs("live", "INFO") as cm:
            m.check(NOW + 60)
        self.assertEqual([r.levelname for r in cm.records], ["INFO"])


class LoadedMtimeTest(unittest.TestCase):
    def test_choice(self):
        self.assertEqual(loaded_mtime(10.0, 10.0), 10.0)
        self.assertEqual(loaded_mtime(10.0, 20.0), 10.0)  # yükleme sırasında yenilendi: eskisi
        self.assertEqual(loaded_mtime(None, 20.0), 20.0)  # önceki stat başarısız: sonraki
        self.assertEqual(loaded_mtime(10.0, None), 10.0)  # yüklendikten sonra silindi
        self.assertIsNone(loaded_mtime(None, None))

    def test_load_with_mtime(self):
        f = Files(self)
        before = f.put("segment_table", 3 * DAY)

        def renewing_loader(path):  # gece işi yükleme sırasında dosyayı yeniliyor
            os.utime(path, (NOW, NOW))
            return "obj"
        obj, mt = load_with_mtime(f.path("segment_table"), renewing_loader)
        self.assertEqual(obj, "obj")
        self.assertEqual(mt, before)
        r = by_name(table_ages({"segment_table": (f.path("segment_table"), mt)}, NOW))["segment_table"]
        self.assertTrue(r["reload_pending"])  # en kötü hâl: gereksiz reload_pending

        real = health.file_mtime
        calls = []

        def first_fails(path):
            calls.append(path)
            return None if len(calls) == 1 else real(path)
        with mock.patch.object(health, "file_mtime", side_effect=first_fails):
            obj, mt = load_with_mtime(f.path("segment_table"), lambda p: "obj")
        self.assertEqual(mt, NOW)  # yüklü ürün missing görünmez
        self.assertEqual(by_name(table_ages({"segment_table": (f.path("segment_table"), mt)}, NOW))
                         ["segment_table"]["status"], "fresh")


class ServeProductsTest(unittest.TestCase):
    def test_from_args(self):
        a = argparse.Namespace(table="t.pkl", asym="", gbm="g.txt", priors=None, data="d")
        p = serve_products(a, {"segment_table": 5.0, "gbm": 7.0})
        self.assertEqual(p["segment_table"], ("t.pkl", 5.0))
        self.assertEqual(p["asym"], (None, None))  # --asym= : kullanılmıyor
        self.assertEqual(p["priors"], (os.path.join("d", "derived", "priors.pkl"), None))
        self.assertEqual(p["gbm"], ("g.txt", 7.0))
        self.assertEqual(serve_products(argparse.Namespace(table=None, asym="", gbm="", priors=None, data="d"),
                                        {})["priors"], (None, None))  # tablo dosyadan değil: priors izlenmez


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.f = Files(self)
        self.status_path = os.path.join(self.f.dir, "state", "live_status.json")
        self.published = []

    def monitor(self, ages, loaded_ages=None, **kw):
        return Monitor(self.f.products(ages, loaded_ages), self.status_path, publish=self.published.append,
                       started=NOW - 100, **kw)

    def test_status_file_atomic_and_same_as_http(self):
        m = self.monitor({"segment_table": HOUR, "asym": HOUR, "priors": DAY, "gbm": DAY})
        real = os.replace
        with mock.patch.object(health.os, "replace", side_effect=real) as rep:
            m.check(NOW)
        rep.assert_called_once_with(self.status_path + ".tmp", self.status_path)
        self.assertFalse(os.path.exists(self.status_path + ".tmp"))
        with open(self.status_path, "rb") as fh:
            body = fh.read()
        self.assertEqual(body, self.published[-1])
        st = json.loads(body)
        self.assertEqual(st["warnings"], [])
        self.assertEqual([t["name"] for t in st["tables"]], ["segment_table", "asym", "priors", "gbm"])
        self.assertEqual(st["generated"], int(NOW))
        self.assertEqual({t["status"] for t in st["tables"]}, {"fresh"})

    def test_warnings_listed(self):
        m = self.monitor({"segment_table": 2 * HOUR, "priors": 10 * DAY, "gbm": DAY}, {"segment_table": 3 * DAY})
        with self.assertLogs("live", "WARNING"):
            st = m.check(NOW)
        self.assertEqual(len(st["warnings"]), 3)  # tablo (yeniden başlat), asym yok, priors bayat
        self.assertTrue(all(isinstance(w, str) for w in st["warnings"]))

    def test_http_status_endpoint(self):
        holder = Feed()
        srv = http_server("127.0.0.1", 0, holder)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        holder.set("/tripupdates.pb", "application/x-protobuf", b"pb")
        holder.set("/arrivals.json", "application/json", b'{"generated": 1, "stops": {}}')
        m = Monitor(self.f.products({"segment_table": HOUR}), self.status_path,
                    publish=lambda b: holder.set("/status.json", "application/json", b))
        with self.assertLogs("live", "WARNING"):  # asym/priors/gbm dosyası yok
            m.check(NOW)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        with urllib.request.urlopen(base + "/status.json") as r:
            self.assertEqual(r.headers["Content-Type"], "application/json")
            body = r.read()
        with open(self.status_path, "rb") as fh:
            self.assertEqual(body, fh.read())
        for path, want in (("/tripupdates.pb", b"pb"), ("/", b"pb"), ("/arrivals.json", b'{"generated": 1, "stops": {}}')):
            with urllib.request.urlopen(base + path) as r:
                self.assertEqual(r.read(), want)

    def test_logs_startup_repeat_transition(self):
        m = self.monitor({"segment_table": HOUR, "asym": HOUR, "priors": 9 * DAY - 120, "gbm": DAY},
                         {"segment_table": 40 * HOUR})
        with self.assertLogs("live", "WARNING") as cm:  # açılış: yalnızca bayat tablo
            m.check(NOW)
        self.assertEqual(len([r for r in cm.records if r.levelno == logging.WARNING]), 1)
        self.assertIn("segment tablosu", cm.output[0])
        with self.assertNoLogs("live", "WARNING"):  # 10 dk dolmadan tekrar yok
            m.check(NOW + 60)
        with self.assertLogs("live", "WARNING") as cm:  # priors eşiği geçti: geçişte hemen, yalnızca o
            m.check(NOW + 180)
        self.assertEqual(len(cm.records), 1)
        self.assertIn("priors bayat", cm.output[0])
        with self.assertNoLogs("live", "WARNING"):
            m.check(NOW + 300)
        with self.assertLogs("live", "WARNING") as cm:  # bayatlık sürüyor: 10 dk sonra hepsi
            m.check(NOW + 600)
        self.assertEqual(len(cm.records), 2)
        self.f.put("priors", -600)  # priors yenilendi: bayat → taze INFO
        with self.assertLogs("live", "INFO") as cm:
            m.check(NOW + 660)
        self.assertEqual([r.levelname for r in cm.records], ["INFO"])
        self.assertIn("priors artık taze", cm.output[0])

    def test_fresh_no_warning(self):
        m = self.monitor({"segment_table": HOUR, "asym": HOUR, "priors": DAY, "gbm": DAY})
        with self.assertNoLogs("live", "WARNING"):
            for k in range(0, 3000, 60):
                m.check(NOW + k)
        with self.assertLogs("live", "INFO") as cm:  # açılış özeti INFO
            self.monitor({"segment_table": HOUR}).check(NOW)
        self.assertTrue(any("tablo yaşı:" in o and o.startswith("INFO") for o in cm.output))

    def test_clock_set_back_keeps_repeat(self):
        m = self.monitor({"segment_table": HOUR, "asym": HOUR, "priors": DAY, "gbm": DAY},
                         {"segment_table": 40 * HOUR, "gbm": 20 * DAY})
        with self.assertLogs("live", "WARNING") as cm:
            m.check(NOW)
        self.assertEqual(len(cm.records), 2)
        back = NOW - 2 * DAY  # saat iki gün geri: tablo clock_skew, gbm hâlâ bayat
        with self.assertLogs("live", "WARNING") as cm:
            st = m.check(back)
        self.assertEqual({t["name"]: t["status"] for t in st["tables"]}["segment_table"], "clock_skew")
        self.assertTrue(any("LightGBM" in o for o in cm.output))  # gbm tekrarı susmuyor
        with self.assertNoLogs("live", "WARNING"):
            m.check(back + 60)
        seen = set()
        for k in range(120, 601, 60):  # en geç 10 dk içinde ikisi de yeniden
            with self.assertLogs("live", "WARNING") if k == 600 else self.assertNoLogs("live", "WARNING") as cm:
                m.check(back + k)
            if k == 600:
                seen = {o for o in cm.output}
        self.assertTrue(any("LightGBM" in o for o in seen) and any("saat tutarsızlığı" in o for o in seen))

    def test_clock_set_back_fresh_silent(self):
        m = self.monitor({"segment_table": HOUR, "asym": HOUR, "priors": DAY, "gbm": DAY})
        with self.assertNoLogs("live", "WARNING"):
            m.check(NOW)
            m.check(NOW - 120)  # saat geri: yaşlar azalır, tolerans içinde, uyarı yok
            m.check(NOW - 60)

    def test_reload_pending_change_logs(self):
        m = self.monitor({"segment_table": 40 * HOUR})
        with self.assertLogs("live", "WARNING"):
            m.check(NOW)
        self.f.put("segment_table", 0)  # gece işi yeniledi ama servis yeniden başlatılmadı
        with self.assertLogs("live", "WARNING") as cm:
            st = m.check(NOW + 60)
        self.assertEqual(len(cm.records), 1)
        self.assertIn("yeniden başlatılmamış", cm.output[0])
        self.assertTrue(by_name(st["tables"])["segment_table"]["reload_pending"])


class RobustnessTest(unittest.TestCase):
    def setUp(self):
        self.f = Files(self)

    def test_tick_swallows_write_error(self):
        blocker = os.path.join(self.f.dir, "file")
        open(blocker, "w").close()
        m = Monitor(self.f.products({n: HOUR for n in THRESHOLDS}), os.path.join(blocker, "live_status.json"))
        with self.assertLogs("live", "WARNING") as cm:
            self.assertIsNone(m.tick(NOW))
        self.assertIn("başarısız", cm.output[-1])
        with self.assertNoLogs("live", "WARNING"):  # aynı hata tekrar tekrar yazılmaz
            m.tick(NOW + 60)
        with self.assertLogs("live", "WARNING"):  # saat geri alındı: susmaz
            m.tick(NOW - DAY)

    def test_tick_swallows_publish_and_stat_errors(self):
        def boom(_):
            raise RuntimeError("yayın hatası")
        m = Monitor(self.f.products({n: HOUR for n in THRESHOLDS}), None, publish=boom)
        with self.assertLogs("live", "WARNING"):
            m.tick(NOW)
        m2 = Monitor({"segment_table": (object(), None)}, None)  # beklenmedik girdi: istisna dışarı çıkmaz
        with mock.patch.object(health.os, "stat", side_effect=ValueError("stat")):
            with self.assertLogs("live", "WARNING"):
                m2.tick(NOW)

    def test_thread_survives_errors_and_stops(self):
        calls = []

        def flaky(body):
            calls.append(body)
            if len(calls) % 2:
                raise RuntimeError("geçici")
        m = Monitor(self.f.products({n: HOUR for n in THRESHOLDS}), None, publish=flaky)
        stop = threading.Event()
        with self.assertLogs("live", "WARNING"):
            t = m.start(stop, every=0.01)
            deadline = time.time() + scale(5)
            while len(calls) < 6 and time.time() < deadline:
                time.sleep(0.01)
            self.assertTrue(t.is_alive())
            stop.set()
            t.join(scale(2))
        self.assertGreaterEqual(len(calls), 6)
        self.assertFalse(t.is_alive())

    def test_stop_own_event(self):
        m = Monitor(self.f.products({n: HOUR for n in THRESHOLDS}), None)
        m.stop()  # başlatılmadan durdurma zararsız
        ext = threading.Event()  # servisin STOP'u set edilmeden (tekrar oynatmanın doğal bitişi)
        t = m.start(ext, every=60)
        self.assertTrue(t.is_alive())
        t0 = time.time()
        m.stop(timeout=scale(2))
        self.assertFalse(t.is_alive())
        self.assertIs(m.thread, t)
        self.assertLess(time.time() - t0, scale(2))
        self.assertFalse(ext.is_set())

    def test_last_snapshot_consistent(self):
        m = Monitor({}, None)
        m.last_snapshot = NOW
        real = health.table_ages

        def racing(products, now):  # ana döngü durum hesabı sırasında günceller
            m.last_snapshot = NOW + 60
            return real(products, now)
        with mock.patch.object(health, "table_ages", side_effect=racing):
            st = m.status(NOW + 70)
        self.assertEqual(st["last_snapshot"], int(NOW))
        self.assertEqual(st["last_snapshot_ist"], health.ist(NOW))



def write_gtfs(path, ends, mtime=None, calendar=True):
    """calendar.txt'te verilen end_date'lerle (YYYYMMDD) küçük GTFS zip'i."""
    import zipfile
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("trips.txt", "route_id,service_id,trip_id\n")
        if calendar:
            z.writestr("calendar.txt", "\ufeffservice_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
                       "start_date,end_date\n" + "".join(f"S{i},1,1,1,1,1,0,0,20270101,{e}\n"
                                                         for i, e in enumerate(ends)))
    if mtime is not None:
        os.utime(path, (mtime, mtime))


class ScheduleTest(unittest.TestCase):
    """Planlı tarifenin bitiş tarihi (live.health.ScheduleCheck). NOW: 2027-01-15 İstanbul."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "iett_planned.gtfs.zip")

    def check(self, ends, **kw):
        write_gtfs(self.path, ends, **kw)
        return health.ScheduleCheck(self.path).status(NOW)

    def test_valid(self):
        r = self.check(["20270214", "20270120", "bozuk"])  # en geç end_date, bozuk satır atlanır
        self.assertEqual((r["status"], r["valid_until"], r["days_left"], r["message"]),
                         ("fresh", "2027-02-14", 30, None))
        self.assertEqual(r["threshold_days"], health.SCHEDULE_WARN_DAYS)

    def test_below_threshold(self):
        for end, left, want in (("20270122", 7, "fresh"), ("20270121", 6, "expiring"), ("20270115", 0, "expiring")):
            with self.subTest(end=end):
                r = self.check([end])
                self.assertEqual((r["status"], r["days_left"]), (want, left))
                if want == "expiring":
                    self.assertIn(f"{left} gün sonra bitiyor", r["message"])
                    self.assertIn("gece işini kontrol edin", r["message"])
                else:
                    self.assertIsNone(r["message"])

    def test_expired(self):
        r = self.check(["20270110"])
        self.assertEqual((r["status"], r["days_left"], r["valid_until"]), ("expired", -5, "2027-01-10"))
        self.assertIn("planlı tarife bitti", r["message"])
        self.assertIn("5 gün önce", r["message"])

    def test_missing_unreadable_not_used(self):
        r = health.ScheduleCheck(self.path).status(NOW)
        self.assertEqual((r["status"], r["valid_until"]), ("missing", None))
        self.assertIn("dosyası yok", r["message"])
        with open(self.path, "wb") as f:
            f.write(b"yarim zip")
        r = health.ScheduleCheck(self.path).status(NOW)
        self.assertEqual(r["status"], "error")
        self.assertIn("BadZipFile", r["message"])
        r = self.check([], calendar=False)
        self.assertEqual(r["status"], "error")
        self.assertIn("calendar.txt", r["message"])
        r = self.check(["x"])
        self.assertEqual(r["status"], "error")
        self.assertIn("geçerli end_date yok", r["message"])
        for p in ("", None):
            r = health.ScheduleCheck(p).status(NOW)
            self.assertEqual((r["status"], r["message"]), ("not_used", None))

    def test_reread_only_on_change(self):
        write_gtfs(self.path, ["20270214"], mtime=NOW - HOUR)
        c = health.ScheduleCheck(self.path)
        with mock.patch.object(health, "calendar_end", wraps=health.calendar_end) as ce:
            for _ in range(3):
                self.assertEqual(c.status(NOW)["valid_until"], "2027-02-14")
            self.assertEqual(ce.call_count, 1)  # her denetimde değil
            write_gtfs(self.path, ["20270215"], mtime=NOW)  # gece işi yeniledi
            self.assertEqual(c.status(NOW)["valid_until"], "2027-02-15")
            self.assertEqual(ce.call_count, 2)
            os.remove(self.path)
            self.assertEqual(c.status(NOW)["status"], "missing")
            write_gtfs(self.path, ["20270215"], mtime=NOW)  # aynı mtime ile geri geldi: yine okunur
            self.assertEqual(c.status(NOW)["status"], "fresh")
            self.assertEqual(ce.call_count, 3)

    def test_monitor_status_warning_and_log(self):
        write_gtfs(self.path, ["20270120"])
        m = Monitor({}, schedule=self.path)
        with self.assertLogs("live", "WARNING") as cm:
            st = m.check(NOW)
        self.assertEqual(st["schedule_valid_until"], "2027-01-20")
        self.assertEqual(st["schedule"]["status"], "expiring")
        self.assertEqual(st["warnings"], [st["schedule"]["message"]])
        self.assertEqual(len(cm.output), 1)
        json.dumps(st)
        with self.assertNoLogs("live", "WARNING"):
            m.check(NOW + 600)  # sürüyor: saat dolmadan tekrar yok
        with self.assertLogs("live", "WARNING"):
            m.check(NOW + HOUR + 1)
        write_gtfs(self.path, ["20270220"], mtime=NOW + 2 * HOUR)
        with self.assertLogs("live", "INFO") as cm:
            st = m.check(NOW + 2 * HOUR)
        self.assertEqual((st["schedule"]["status"], st["warnings"]), ("fresh", []))
        self.assertTrue(any("yeniden geçerli" in o for o in cm.output))
        with self.assertNoLogs("live", "INFO"):
            m.check(NOW + 3 * HOUR)

    def test_monitor_missing_does_not_raise(self):
        m = Monitor({}, schedule=os.path.join(self.dir, "yok.zip"))
        with self.assertLogs("live", "WARNING") as cm:
            st = m.tick(NOW)
        self.assertIsNotNone(st)  # denetim başarılı, uyarı satırında
        self.assertEqual(st["schedule"]["status"], "missing")
        self.assertIn("dosyası yok", " ".join(cm.output))
        self.assertFalse(any("başarısız" in o for o in cm.output))

    def test_replay_and_default(self):
        write_gtfs(self.path, ["20200101"])
        st = Monitor({}, schedule=self.path, replay=True).status(NOW)
        self.assertEqual((st["schedule"]["status"], st["warnings"]), ("not_used", []))
        st = Monitor({}).status(NOW)  # tarife verilmemiş (eski çağrılar)
        self.assertEqual((st["schedule"]["status"], st["schedule_valid_until"]), ("not_used", None))


class LoadedScheduleTest(unittest.TestCase):
    """Servisin bellekteki takvimi izlenir (live.trips.Schedule açılışta yüklenir); disk ayrı alanlarda."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "iett_planned.gtfs.zip")

    def status(self, loaded, disk_ends=None, disk_age=None, now=NOW):
        if disk_ends is not None:
            write_gtfs(self.path, disk_ends, mtime=now - disk_age)
        return health.ScheduleCheck(self.path, loaded=loaded).status(now)

    def test_disk_renewed_memory_old(self):
        """Gece işi zip'i yeniledi, servis yeniden başlamadı: durum bellekteki (bitmek üzere) takvime göre."""
        from datetime import date
        r = self.status((date(2027, 1, 20), NOW - DAY), ["20270214"], 3 * HOUR)
        self.assertEqual((r["basis"], r["status"], r["valid_until"], r["days_left"]),
                         ("loaded", "expiring", "2027-01-20", 5))
        self.assertEqual((r["disk_status"], r["disk_valid_until"], r["reload_pending"]), ("fresh", "2027-02-14", True))
        self.assertIn("yüklü planlı tarife 5 gün sonra bitiyor", r["message"])
        self.assertIn(health.RESTART_HINT, r["message"])
        self.assertEqual(r["loaded_mtime"], int(NOW - DAY))
        r = self.status((date(2027, 1, 10), NOW - DAY), ["20270214"], 3 * HOUR)
        self.assertEqual(r["status"], "expired")  # disk taze olsa da kullanılan takvim bitmiş
        self.assertIn("2027-02-14'e kadar geçerli yeni sürüm var", r["message"])

    def test_reload_pending_grace(self):
        from datetime import date
        loaded = (date(2027, 2, 10), NOW - DAY)
        r = self.status(loaded, ["20270214"], HOUR)
        self.assertEqual((r["status"], r["reload_pending"], r["message"]), ("fresh", True, None))  # süre içinde
        r = self.status(loaded, ["20270214"], health.SCHEDULE_RELOAD_GRACE + 60)
        self.assertEqual((r["status"], r["reload_pending"]), ("fresh", True))
        self.assertIn("servis açılıştaki sürümü kullanıyor", r["message"])
        r = self.status((date(2027, 2, 10), NOW - DAY), ["20270210"], DAY)  # yüklenen sürüm diskteki
        self.assertEqual((r["reload_pending"], r["message"]), (False, None))

    def test_expiring_without_newer_disk(self):
        from datetime import date
        r = self.status((date(2027, 1, 18), NOW - DAY), ["20270118"], DAY)
        self.assertEqual((r["status"], r["reload_pending"]), ("expiring", False))
        self.assertIn(health.NIGHTLY_HINT, r["message"])
        self.assertNotIn(health.RESTART_HINT, r["message"])

    def test_disk_missing_or_broken_while_loaded(self):
        from datetime import date
        loaded = (date(2027, 2, 10), NOW - DAY)
        r = self.status(loaded)
        self.assertEqual((r["status"], r["valid_until"], r["disk_status"]), ("fresh", "2027-02-10", "missing"))
        self.assertIn("diskte yok", r["message"])
        with open(self.path, "wb") as f:
            f.write(b"yarim")
        r = health.ScheduleCheck(self.path, loaded=loaded).status(NOW)
        self.assertEqual((r["status"], r["disk_status"]), ("fresh", "error"))
        self.assertIn("diskte okunamadı", r["message"])

    def test_schedule_end(self):
        from types import SimpleNamespace
        self.assertEqual(health.schedule_end(SimpleNamespace(calendar={"I": {"end_date": "20270120"},
                                                                       "C": {"end_date": "x"}})).isoformat(),
                         "2027-01-20")
        self.assertIsNone(health.schedule_end(SimpleNamespace(calendar={})))
        self.assertIsNone(health.schedule_end(mock.MagicMock()))
        self.assertIsNone(health.schedule_end(object()))

    def test_monitor_status_and_log(self):
        from datetime import date
        write_gtfs(self.path, ["20270214"], mtime=NOW - HOUR)
        m = Monitor({}, schedule=self.path, schedule_loaded=(date(2027, 2, 10), NOW - DAY))
        with self.assertNoLogs("live", "WARNING"):
            st = m.check(NOW)
        self.assertEqual((st["schedule_valid_until"], st["schedule"]["reload_pending"], st["warnings"]),
                         ("2027-02-10", True, []))
        with self.assertLogs("live", "WARNING") as cm:  # süre doldu: uyarı
            st = m.check(NOW + 2 * HOUR)
        self.assertEqual(st["warnings"], [st["schedule"]["message"]])
        self.assertIn("açılıştaki sürümü", cm.output[0])
        st = Monitor({}, schedule=self.path, schedule_loaded=(date(2027, 2, 10), NOW - DAY), replay=True).status(NOW)
        self.assertEqual(st["schedule"]["status"], "not_used")

if __name__ == "__main__":
    unittest.main()
