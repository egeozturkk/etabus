"""Bayat yayın koruması (live.health.feed_state, live.serve.Feed): saat enjekte edilir, HTTP yalnız 127.0.0.1'de
geçici portla, dosyalar tmp dizinde; ağ yok."""
import json
import logging
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from unittest import mock

from live import serve
from live.health import (CLOCK_SKEW, FEED_STALE_AFTER, FEED_WARN_REPEAT, HOUR, THRESHOLDS, WARN_REPEAT, Monitor,
                         feed_message, feed_state)
from live.serve import Feed, arrivals, arrivals_body, http_server, latest_snapshots
from realtime.gtfsrt import StopTimeUpdate, TripUpdate, feed
from tests._env import scale
from tests.test_gtfsrt import decode

NOW = 1_800_000_000.0
THR = FEED_STALE_AFTER
PB, AJ = "application/x-protobuf", "application/json"


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def sample_stops(now):
    out = {"K1": ("500T", "500T_D_D0", [(3, "S1", now + 120), (4, "S2", now + 300)], None, None, ())}
    return arrivals(out, {}, set(), now)


def sample_pb(now):
    tu = TripUpdate("T1", start_date="20270115", timestamp=int(now),
                    stop_time_updates=[StopTimeUpdate(stop_sequence=3, stop_id="S1", arrival_time=int(now + 120))])
    return feed([tu], int(now))


def publish(holder, now, stale_after=THR):
    """_serve'ün adım sonundaki yayını."""
    pb = sample_pb(now)
    aj = arrivals_body(now, sample_stops(now), stale_after)
    holder.publish(now, {"/tripupdates.pb": (PB, pb), "/arrivals.json": (AJ, aj)})
    return pb, aj


class SpyLock:
    """Feed kilidi yerine: `watch` iş parçacığı kilide girmeye çalışınca `attempt` olayı (almadan hemen önce)."""

    def __init__(self):
        self.inner = threading.Lock()
        self.attempt = threading.Event()
        self.watch = None

    def __enter__(self):
        if threading.get_ident() == self.watch:
            self.attempt.set()
        self.inner.acquire()
        return self

    def __exit__(self, *exc):
        self.inner.release()
        return False


class FeedStateTest(unittest.TestCase):
    """K1: saf fonksiyon, `now` parametreli."""

    def test_waiting(self):
        st = feed_state(None, NOW, THR)
        self.assertEqual(st, {"status": "waiting", "last_snapshot": None, "age_s": None, "threshold_s": THR})
        self.assertIsNone(feed_message(st))

    def test_boundary(self):
        for age, want in ((THR - 1, "fresh"), (THR, "fresh"), (THR + 1, "stale")):
            with self.subTest(age=age):
                st = feed_state(NOW - age, NOW, THR)
                self.assertEqual(st["status"], want)
                self.assertEqual(st["age_s"], age)
                self.assertEqual(st["last_snapshot"], int(NOW - age))
                self.assertEqual(st["threshold_s"], THR)
                self.assertEqual(set(st), {"status", "last_snapshot", "age_s", "threshold_s"})
        self.assertEqual(feed_state(NOW - 60, NOW, 30)["status"], "stale")  # eşik parametre
        self.assertEqual(feed_state(NOW - 60, NOW, 90)["status"], "fresh")

    def test_default_threshold(self):
        self.assertEqual(FEED_STALE_AFTER, 300)
        self.assertEqual(feed_state(NOW - 301, NOW)["status"], "stale")

    def test_not_used(self):
        for kw in ({"threshold": 0}, {"threshold": THR, "replay": True}, {"threshold": -5}):
            with self.subTest(**kw):
                for last in (None, NOW - 8 * HOUR, NOW + 30 * 86400):
                    st = feed_state(last, NOW, **kw)
                    self.assertEqual(st["status"], "not_used")
                    self.assertIsNone(st["age_s"])
                    self.assertIsNone(feed_message(st))

    def test_clock_skew(self):
        """Görüntü zamanı gelecekte: CLOCK_SKEW'e kadar taze (yaş 0), fazlası clock_skew (yayın bayat sayılır)."""
        for ahead, want in ((CLOCK_SKEW - 1, "fresh"), (CLOCK_SKEW, "fresh"), (CLOCK_SKEW + 1, "clock_skew")):
            with self.subTest(ahead=ahead):
                st = feed_state(NOW + ahead, NOW, THR)
                self.assertEqual(st["status"], want)
                self.assertEqual(st["age_s"], 0 if want == "fresh" else -ahead)
        msg = feed_message(feed_state(NOW + 2 * HOUR, NOW, THR))
        self.assertIn("gelecekte", msg)
        self.assertIn("saat tutarsızlığı", msg)

    def test_message(self):
        msg = feed_message(feed_state(NOW - 2 * HOUR, NOW, THR))
        self.assertIn("canlı yayın bayat", msg)
        self.assertIn("2 saat önce", msg)
        self.assertIn("eşik 5 dk", msg)
        self.assertIsNone(feed_message(feed_state(NOW - 10, NOW, THR)))


class HttpCase(unittest.TestCase):
    def server(self, holder):
        srv = http_server("127.0.0.1", 0, holder)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.base = f"http://127.0.0.1:{srv.server_address[1]}"
        return srv

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=scale(5)) as r:
            return r.status, r.headers["Content-Type"], r.read()


def header_of(pb):
    msg = decode(pb)
    return [m[0] for m in msg], decode(msg[0][2])


class ArrivalsTest(HttpCase):
    """K2."""

    def test_fresh_fields(self):
        stops = sample_stops(NOW)
        old = json.loads(json.dumps({"generated": int(NOW), "stops": stops}, ensure_ascii=False))
        new = json.loads(arrivals_body(NOW, stops, THR))
        self.assertEqual({k: new[k] for k in old}, old)  # mevcut alanlar aynen
        self.assertIs(new["stale"], False)
        self.assertEqual(new["valid_until"], int(NOW) + THR)
        self.assertEqual(list(new), ["generated", "stops", "stale", "valid_until"])

    def test_protection_off_bytes_unchanged(self):  # tekrar oynatma / --stale-after 0: bugünkü bayt dizisi
        stops = sample_stops(NOW)
        self.assertEqual(arrivals_body(NOW, stops, 0),
                         json.dumps({"generated": int(NOW), "stops": stops}, ensure_ascii=False).encode())

    def test_http_fresh_then_stale(self):
        clock = Clock(NOW + 10)
        holder = Feed(THR, clock=clock)
        self.server(holder)
        _, aj = publish(holder, NOW)
        code, ctype, body = self.get("/arrivals.json")
        self.assertEqual((code, ctype, body), (200, AJ, aj))
        self.assertTrue(json.loads(body)["stops"])
        clock.t = NOW + THR + 1
        code, ctype, body = self.get("/arrivals.json")
        self.assertEqual((code, ctype), (200, AJ))
        d = json.loads(body)
        self.assertEqual(d, {"generated": int(NOW), "stops": {}, "stale": True, "valid_until": int(NOW) + THR})


class TripUpdatesTest(HttpCase):
    """K3."""

    def test_fresh_bytes_identical(self):
        holder = Feed(THR, clock=Clock(NOW + THR))
        self.server(holder)
        pb, _ = publish(holder, NOW)
        for path in ("/tripupdates.pb", "/"):
            self.assertEqual(self.get(path), (200, PB, pb))

    def test_stale_empty_full_dataset(self):
        clock = Clock(NOW + 2 * HOUR)
        holder = Feed(THR, clock=clock)
        self.server(holder)
        publish(holder, NOW)
        for path in ("/tripupdates.pb", "/"):
            code, ctype, body = self.get(path)
            self.assertEqual((code, ctype), (200, PB))
            fields, header = header_of(body)
            self.assertEqual(fields, [1])  # yalnız başlık, sıfır entity
            self.assertEqual(header, [(1, 2, b"2.0"), (2, 0, 0), (3, 0, int(NOW + 2 * HOUR))])  # FULL_DATASET, şimdi
        self.assertEqual(body, feed([], int(NOW + 2 * HOUR)))

    def test_clock_skew_serves_empty(self):
        holder = Feed(THR, clock=Clock(NOW - CLOCK_SKEW - 1))  # görüntü 5 dk'dan fazla gelecekte
        self.server(holder)
        publish(holder, NOW)
        self.assertEqual(header_of(self.get("/tripupdates.pb")[2])[0], [1])
        self.assertTrue(json.loads(self.get("/arrivals.json")[2])["stale"])
        holder.clock.t = NOW - CLOCK_SKEW  # tolerans içinde: taze
        self.assertEqual(self.get("/tripupdates.pb")[2], sample_pb(NOW))

    def test_waiting_404(self):  # görüntü yokken bugünkü gibi
        holder = Feed(THR, clock=Clock(NOW))
        self.server(holder)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get("/tripupdates.pb")
        self.assertEqual(cm.exception.code, 404)
        cm.exception.close()


class RecoveryTest(HttpCase):
    """K4: bayat → yeni görüntü → taze, yeniden başlatmadan."""

    def test_stale_then_new_snapshot(self):
        clock = Clock(NOW + 3 * HOUR)
        holder = Feed(THR, clock=clock)
        self.server(holder)
        publish(holder, NOW)
        self.assertEqual(header_of(self.get("/tripupdates.pb")[2])[0], [1])
        self.assertTrue(json.loads(self.get("/arrivals.json")[2])["stale"])
        new = NOW + 3 * HOUR - 5
        pb, aj = publish(holder, new)
        self.assertEqual(self.get("/tripupdates.pb")[2], pb)
        self.assertEqual(self.get("/arrivals.json")[2], aj)
        self.assertIs(json.loads(aj)["stale"], False)
        clock.t = new + THR + 1  # yeni görüntü de eskiyince yine bayat, saklanan eski bayat gövde değil
        fields, header = header_of(self.get("/tripupdates.pb")[2])
        self.assertEqual(fields, [1])
        self.assertEqual(header[2][2], int(new + THR + 1))
        self.assertEqual(json.loads(self.get("/arrivals.json")[2])["generated"], int(new))


class StartupOldSnapshotTest(HttpCase):
    """K7: açılışta diskteki eski fleet_latest.json işlenirse ilk istekten itibaren bayat."""

    def test_old_fleet_latest(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "fleet_latest.json")
        old = datetime.fromtimestamp(NOW - 8 * HOUR, timezone.utc)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"fetched_at_utc": old.isoformat(), "payload": []}, f)
        gen = latest_snapshots(path, poll=0)
        fetched, payload = next(gen)  # açılışta last=None: eski dosya bir kez işlenir
        gen.close()
        self.assertEqual(fetched.timestamp(), NOW - 8 * HOUR)
        holder = Feed(THR, clock=Clock(NOW))
        self.server(holder)
        publish(holder, fetched.timestamp())
        self.assertEqual(header_of(self.get("/tripupdates.pb")[2])[0], [1])
        d2 = json.loads(self.get("/arrivals.json")[2])
        self.assertEqual((d2["stale"], d2["stops"], d2["generated"]), (True, {}, int(NOW - 8 * HOUR)))
        m = Monitor({}, None, stale_after=THR)
        m.last_snapshot = fetched.timestamp()
        with self.assertLogs("live", "WARNING"):
            self.assertEqual(m.check(NOW)["feed"]["status"], "stale")


class CacheAndErrorTest(HttpCase):
    """K8: bayat gövde bir kez üretilir; işleyici hatası servisi düşürmez."""

    def test_stale_body_built_once(self):
        clock = Clock(NOW + THR + 1)
        holder = Feed(THR, clock=clock)
        self.server(holder)
        publish(holder, NOW)
        with mock.patch.object(serve, "feed", wraps=feed) as f, \
                mock.patch.object(serve, "arrivals_body", wraps=arrivals_body) as ab:
            first = self.get("/tripupdates.pb")[2]
            a1 = self.get("/arrivals.json")[2]
            for k in range(1, 5):
                clock.t = NOW + THR + 1 + k * 600
                self.assertEqual(self.get("/tripupdates.pb")[2], first)  # başlık zamanı ilk saptama
                self.assertEqual(self.get("/arrivals.json")[2], a1)
        self.assertEqual(f.call_count, 1)
        self.assertEqual(ab.call_count, 1)
        self.assertEqual(header_of(first)[1][2][2], int(NOW + THR + 1))

    def test_recovery_during_request_serves_new_snapshot(self):
        """İstek başladıktan sonra (saat okundu) taze görüntü yayınlanırsa yeni baytlar döner; önbellekteki ya da
        yeni üretilen bayat gövde değil. Her yol için başlangıç ayrı: bayat ve iki gövde de önbellekte."""
        for path in Feed.GUARDED:
            with self.subTest(path=path):
                holder = Feed(THR, clock=Clock(NOW + HOUR))
                publish(holder, NOW)
                for p in Feed.GUARDED:
                    holder.view(p)
                self.assertEqual(set(holder.stale), set(Feed.GUARDED))
                state = {}

                def racing_clock():  # istek saati okudu, karar verilmeden yeni görüntü geldi
                    state["new"] = publish(holder, NOW + HOUR - 10)
                    return NOW + HOUR
                holder.clock = racing_clock
                ctype, body = holder.view(path)
                pb, aj = state["new"]
                self.assertEqual(body, pb if path == "/tripupdates.pb" else aj)
                if path == "/arrivals.json":
                    self.assertIs(json.loads(body)["stale"], False)
                self.assertEqual(holder.stale, {})

    def test_decision_and_body_atomic(self):
        """Karar sırasında Feed kilidi tutuluyor (başka iş parçacığı alamıyor) ve kilide giren publish karar ile gövde
        seçimi bitene dek tamamlanamıyor: yanıt kararın dayandığı görüntüyle tutarlı, sonraki istek yeni görüntüyü
        görür. Olaylarla eşgüdümlü; süreler yalnız takılmaya karşı üst sınır."""
        lock = SpyLock()
        holder = Feed(THR, clock=Clock(NOW + HOUR))
        holder.lock = lock
        publish(holder, NOW)
        real = serve.feed_state
        new, done, threads = {}, threading.Event(), []

        def join_all():
            for t in threads:
                t.join(scale(5))
        self.addCleanup(join_all)

        def publisher():
            lock.watch = threading.get_ident()
            try:
                new["v"] = publish(holder, NOW + HOUR - 10)
            finally:
                done.set()

        def deciding(*args):
            probe = {}

            def try_lock():
                probe["got"] = lock.inner.acquire(blocking=False)
                if probe["got"]:
                    lock.inner.release()
            t = threading.Thread(target=try_lock)
            threads.append(t)
            t.start()
            t.join(scale(5))
            self.assertIs(probe.get("got"), False)  # karar anında kilit tutuluyor
            t = threading.Thread(target=publisher)
            threads.append(t)
            t.start()
            self.assertTrue(lock.attempt.wait(scale(5)))  # yayıncı kilide girmeye çalışıyor
            self.assertFalse(done.is_set())  # ama kilit bizde: tamamlanamaz
            return real(*args)
        with mock.patch.object(serve, "feed_state", side_effect=deciding):
            ctype, body = holder.view("/tripupdates.pb")
        self.assertTrue(done.wait(scale(5)))
        self.assertEqual(header_of(body)[0], [1])  # karar anında görüntü bayattı
        self.assertEqual(body, feed([], int(NOW + HOUR)))
        self.assertEqual(holder.stale, {})  # publish önbelleği sildi
        self.assertEqual(holder.view("/tripupdates.pb")[1], new["v"][0])

    def test_handler_error_does_not_kill(self):
        holder = Feed(THR, clock=Clock(NOW + 10))
        self.server(holder)
        pb, _ = publish(holder, NOW)
        with mock.patch.object(serve, "feed_state", side_effect=RuntimeError("bozuk")):
            with self.assertLogs("live", "WARNING") as cm:
                with self.assertRaises(urllib.error.HTTPError) as err:
                    self.get("/tripupdates.pb")
        self.assertEqual(err.exception.code, 500)
        err.exception.close()
        self.assertIn("bozuk", cm.output[0])
        self.assertEqual(self.get("/tripupdates.pb"), (200, PB, pb))  # servis ayakta

    def test_status_not_guarded(self):
        holder = Feed(THR, clock=Clock(NOW + 9 * HOUR))
        self.server(holder)
        publish(holder, NOW)
        holder.set("/status.json", AJ, b'{"x": 1}')
        self.assertEqual(self.get("/status.json")[2], b'{"x": 1}')


class MonitorFeedTest(HttpCase):
    """K5: feed nesnesi, uyarı satırı, durum dosyası ve /status.json; günlük."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.status_path = os.path.join(self.dir, "state", "live_status.json")

    def monitor(self, products=None, **kw):
        kw.setdefault("stale_after", THR)
        return Monitor(products or {}, self.status_path, started=NOW - 100, **kw)

    def test_status_fields_file_and_http(self):
        holder = Feed(THR, clock=Clock(NOW))
        self.server(holder)
        m = self.monitor(publish=lambda b: holder.set("/status.json", AJ, b))
        st = m.check(NOW)
        self.assertEqual(st["feed"], {"status": "waiting", "last_snapshot": None, "age_s": None, "threshold_s": THR})
        self.assertEqual(st["warnings"], [])
        m.last_snapshot = NOW - HOUR
        with self.assertLogs("live", "WARNING"):
            st = m.check(NOW)
        self.assertEqual(st["feed"], {"status": "stale", "last_snapshot": int(NOW - HOUR), "age_s": HOUR,
                                      "threshold_s": THR})
        self.assertEqual(len(st["warnings"]), 1)
        self.assertIn("canlı yayın bayat", st["warnings"][0])
        self.assertEqual([t["name"] for t in st["tables"]], list(THRESHOLDS))
        with open(self.status_path, "rb") as fh:
            body = fh.read()
        self.assertEqual(json.loads(body)["feed"]["status"], "stale")
        self.assertEqual(self.get("/status.json")[2], body)

    def test_log_transition_hourly_recovery(self):
        m = self.monitor()
        m.last_snapshot = NOW
        with self.assertNoLogs("live", "WARNING"):  # tazeyken WARNING yok
            for k in range(0, THR + 1, 60):
                m.check(NOW + k)
            m.check(NOW + THR)
        t0 = NOW + THR + 60
        with self.assertLogs("live", "WARNING") as cm:  # bayata geçiş
            m.check(t0)
        self.assertEqual(len(cm.records), 1)
        self.assertIn("canlı yayın bayat", cm.output[0])
        with self.assertNoLogs("live", "WARNING"):  # saat dolmadan tekrar yok
            for k in range(60, FEED_WARN_REPEAT, 60):
                m.check(t0 + k)
        with self.assertLogs("live", "WARNING") as cm:  # sürüyor: saatte bir
            m.check(t0 + FEED_WARN_REPEAT)
        self.assertEqual(len(cm.records), 1)
        self.assertIn("1 saat önce", cm.output[0])
        m.last_snapshot = t0 + FEED_WARN_REPEAT + 30  # toparlandı
        with self.assertLogs("live", "INFO") as cm:
            st = m.check(t0 + FEED_WARN_REPEAT + 60)
        self.assertEqual([r.levelname for r in cm.records], ["INFO"])
        self.assertIn("yeniden taze", cm.output[0])
        self.assertEqual(st["warnings"], [])
        with self.assertNoLogs("live", "INFO"):  # taze sürerken sessiz
            m.check(t0 + FEED_WARN_REPEAT + 120)

    def test_clock_set_back_keeps_repeat(self):
        m = self.monitor()
        m.last_snapshot = NOW - 10 * HOUR
        with self.assertLogs("live", "WARNING"):
            m.check(NOW)
        back = NOW - 2 * HOUR  # saat geri: görüntü hâlâ 8 saat eski, uyarı susmamalı
        with self.assertLogs("live", "WARNING"):
            m.check(back)
        with self.assertNoLogs("live", "WARNING"):
            m.check(back + 60)
        with self.assertLogs("live", "WARNING"):
            m.check(back + FEED_WARN_REPEAT)

    def test_clock_skew_logged(self):
        m = self.monitor()
        m.last_snapshot = NOW + HOUR
        with self.assertLogs("live", "WARNING") as cm:
            st = m.check(NOW)
        self.assertEqual(st["feed"]["status"], "clock_skew")
        self.assertIn("saat tutarsızlığı", cm.output[0])
        m.last_snapshot = NOW - 10 * HOUR  # tür değişti (clock_skew → stale): hemen
        with self.assertLogs("live", "WARNING") as cm:
            m.check(NOW + 60)
        self.assertIn("canlı yayın bayat", cm.output[0])

    def test_table_repeat_unchanged(self):
        """Tablo uyarısı 10 dk'da bir, yayın uyarısı saatte bir; biri diğerinin tekrarını bozmaz."""
        d = self.dir
        p = os.path.join(d, "segment_table.pkl")
        open(p, "wb").close()
        os.utime(p, (NOW - 40 * HOUR, NOW - 40 * HOUR))
        m = self.monitor({"segment_table": (p, NOW - 40 * HOUR)})
        m.last_snapshot = NOW - HOUR
        with self.assertLogs("live", "WARNING") as cm:
            m.check(NOW)
        self.assertEqual(len(cm.records), 2)
        for k in range(60, WARN_REPEAT, 60):
            with self.assertNoLogs("live", "WARNING"):
                m.check(NOW + k)
        with self.assertLogs("live", "WARNING") as cm:
            m.check(NOW + WARN_REPEAT)
        self.assertEqual(len(cm.records), 1)
        self.assertIn("segment tablosu", cm.output[0])
        with self.assertLogs("live", "WARNING") as cm:
            m.check(NOW + FEED_WARN_REPEAT)
        self.assertEqual(len(cm.records), 2)  # ikisi de: tablo (10 dk) ve yayın (saat)


class ReplayTest(HttpCase):
    """K6: tekrar oynatmada bayatlık ve uyarı yok, çıktı aynen."""

    def test_feed_and_monitor(self):
        holder = Feed(THR, replay=True, clock=Clock(NOW + 30 * 86400))
        self.server(holder)
        pb, aj = publish(holder, NOW, stale_after=0)
        self.assertEqual(self.get("/tripupdates.pb")[2], pb)
        self.assertEqual(self.get("/arrivals.json")[2], aj)
        self.assertNotIn("stale", json.loads(aj))
        m = Monitor({}, None, stale_after=THR, replay=True)
        m.last_snapshot = NOW
        with self.assertNoLogs("live", "WARNING"):
            st = m.check(NOW + 30 * 86400)
        self.assertEqual(st["feed"]["status"], "not_used")
        self.assertEqual(st["warnings"], [])

    def test_protection_off(self):
        holder = Feed(0, clock=Clock(NOW + 9 * HOUR))
        pb, aj = publish(holder, NOW, stale_after=0)
        self.assertEqual(holder.view("/tripupdates.pb"), (PB, pb))
        self.assertEqual(holder.view("/arrivals.json"), (AJ, aj))

    def test_cli_flag(self):
        import argparse
        p = argparse.ArgumentParser()
        serve.add_args(p)
        self.assertEqual(p.parse_args([]).stale_after, 300)
        self.assertEqual(p.parse_args(["--stale-after", "0"]).stale_after, 0)


class ServeWiringTest(unittest.TestCase):
    """Gerçek serve() → _serve() çağrısı, tek görüntü: güzergah/tablo/motor/eşleştirme ve HTTP sunucusu taklit, durum
    dosyaları tmp dizinde. Yayınlanan görüntü zamanı, eşik (canlı 300, tekrar oynatmada kapalı) ve gövdeler."""

    def run_serve(self, replay=None, shift_days=0, extra=()):
        import argparse
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        p = argparse.ArgumentParser()
        serve.add_args(p)
        a = p.parse_args(["--data", d, "--log-dir", "", "--correction", "", "--gbm", "", "--asym", "",
                          "--uncertainty", "", "--shift-days", str(shift_days), "--warm", "none", "--start", "0",
                          *extra] + (["--replay", replay] if replay else []))
        for k, v in {"routes": "r", "cache": d, "gtfs": "g", "train_passings": [], "gtfs_trips": "",
                     "raw": os.path.join(d, "raw")}.items():
            setattr(a, k, v)
        fetched = datetime.fromtimestamp(NOW, timezone.utc)
        out = {"K1": ("500T", "500T_D_D0", [(3, "S1", NOW + 120), (4, "S2", NOW + 300)], None, None, ())}
        tu = TripUpdate("T1", start_date="20270115", timestamp=int(NOW),
                        stop_time_updates=[StopTimeUpdate(stop_sequence=3, stop_id="S1", arrival_time=int(NOW + 120))])
        eng = mock.MagicMock(v={}, ctx={"stop_xy": {}}, now=None)
        eng.step.return_value = out
        eng.line_targets.return_value = []
        holders, monitors = [], []
        snaps = mock.MagicMock(return_value=iter([(fetched, [])]))
        with mock.patch.object(serve, "Feed", side_effect=lambda *x, **k: holders.append(Feed(*x, **k)) or holders[-1]), \
                mock.patch.object(serve, "Monitor",
                                  side_effect=lambda *x, **k: monitors.append(Monitor(*x, **k)) or monitors[-1]), \
                mock.patch.object(serve, "http_server") as hs, \
                mock.patch.object(serve, "load_routes"), mock.patch.object(serve, "build"), \
                mock.patch.object(serve, "Table"), mock.patch.object(serve, "load_context"), \
                mock.patch.object(serve, "Schedule"), mock.patch.object(serve, "Engine", return_value=eng), \
                mock.patch.object(serve, "load_state", return_value=False), mock.patch.object(serve, "warm_start"), \
                mock.patch.object(serve, "latest_snapshots", snaps), mock.patch.object(serve, "snapshots", snaps), \
                mock.patch.object(serve, "build_updates", return_value=([tu], {}, set(), 0, {})), \
                mock.patch.object(serve.signal, "signal"):
            serve.serve(a)
        hs.assert_called_once()
        self.assertEqual(snaps.call_count, 1)
        self.assertEqual(len(holders), 1)
        self.assertEqual(len(monitors), 1)
        self.assertFalse(monitors[0].thread.is_alive())  # serve() izleyiciyi durdurdu
        return d, holders[0], monitors[0], tu, out

    def test_live(self):
        d, holder, m, tu, out = self.run_serve()
        self.assertEqual((holder.stale_after, holder.replay), (THR, False))
        self.assertEqual(holder.snapshot, NOW)  # görüntü zamanı (fetched_at_utc), duvar saati değil
        self.assertEqual(m.last_snapshot, NOW)
        self.assertEqual((m.stale_after, m.replay), (THR, False))
        pb = feed([tu], int(NOW))
        self.assertEqual(holder.data["/tripupdates.pb"], (PB, pb))
        with open(os.path.join(d, "state", "tripupdates.pb"), "rb") as f:
            self.assertEqual(f.read(), pb)
        aj = json.loads(holder.data["/arrivals.json"][1])
        self.assertEqual(aj, {"generated": int(NOW), "stops": arrivals(out, {}, set(), NOW), "stale": False,
                              "valid_until": int(NOW) + THR})
        self.assertTrue(aj["stops"])
        self.assertTrue(os.path.exists(os.path.join(d, "state", "live_status.json")))
        holder.clock = Clock(NOW + THR)
        self.assertEqual(holder.view("/tripupdates.pb"), (PB, pb))
        holder.clock = Clock(NOW + THR + 1)  # eşik geçti: istek anında bayat
        self.assertEqual(holder.view("/tripupdates.pb")[1], feed([], int(NOW + THR + 1)))
        self.assertEqual(json.loads(holder.view("/arrivals.json")[1])["stops"], {})
        self.assertEqual(m.status(NOW + THR + 1)["feed"]["status"], "stale")

    def test_live_flag_zero(self):
        _, holder, m, tu, _ = self.run_serve(extra=["--stale-after", "0"])
        self.assertEqual((holder.stale_after, m.stale_after), (0, 0))
        self.assertNotIn("stale", json.loads(holder.data["/arrivals.json"][1]))
        holder.clock = Clock(NOW + 9 * HOUR)
        self.assertEqual(holder.view("/tripupdates.pb")[1], feed([tu], int(NOW)))

    def test_replay(self):
        d, holder, m, tu, out = self.run_serve(replay="2027-01-15", shift_days=1)
        self.assertEqual((holder.stale_after, holder.replay), (0, True))  # --stale-after 300 verilmiş olsa da
        self.assertEqual((m.stale_after, m.replay), (0, True))
        self.assertEqual(holder.snapshot, NOW)
        pb = feed([tu], int(NOW + 86400))
        self.assertEqual(holder.data["/tripupdates.pb"], (PB, pb))
        self.assertEqual(holder.data["/arrivals.json"][1],  # bugünkü bayt dizisi
                         json.dumps({"generated": int(NOW), "stops": arrivals(out, {}, set(), NOW)},
                                    ensure_ascii=False).encode())
        holder.clock = Clock(NOW + 30 * 86400)
        self.assertEqual(holder.view("/tripupdates.pb"), (PB, pb))
        with self.assertNoLogs("live", "WARNING"):
            self.assertEqual(m.check(NOW + 30 * 86400)["feed"]["status"], "not_used")
        self.assertFalse(os.path.exists(os.path.join(d, "state", "live_status.json")))


if __name__ == "__main__":
    logging.basicConfig()
    unittest.main()
