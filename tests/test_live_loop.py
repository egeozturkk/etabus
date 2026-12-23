"""Canlı servis ana döngüsü (live.serve._serve): tek görüntünün hatası döngüyü düşürmez, sayaçlar /status.json'da,
motor durumu periyodik ve atomik kaydedilir. Güzergah/tablo/eşleştirme ve HTTP sunucusu taklit, motor küçük sahte
nesne, dosyalar tmp dizinde; ağ yok."""
import argparse
import collections
import json
import logging
import os
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from live import serve
from live.engine import LAZY, LiveObs, Vehicle
from live.health import LOOP_ERROR_WARN, SKIP_WARN_FRESH, SKIP_WARN_MIN, SKIP_WARN_SHARE, WARN_REPEAT, Monitor
from live.serve import Feed, load_state, save_state
from realtime.gtfsrt import StopTimeUpdate, TripUpdate, feed
from tests._env import scale
from tests.test_live_health import write_gtfs

NOW = 1_800_000_000.0  # 2027-01-15 11:00 İstanbul
STEP = 60


class Index:
    routes = [0, 1, 2]


class FakeEngine:
    """Engine yerine: step() görüntü zamanını motorun zamanı yapar, `fail` içindeki zamanlarda istisna atar."""

    def __init__(self, fail=None, on_step=None, fail_after=None):
        self.v, self.preferred, self.now = {}, {}, None
        self.fail_after = fail_after or {}  # görüntü zamanı → istisna; durum DEĞİŞTİKTEN sonra atılır
        self.ctx = {"stop_xy": {}}
        self.index = Index()
        self.obs = LiveObs(table=None)
        self.route_stops = {}
        self.fail = fail or {}  # görüntü zamanı → istisna
        self.on_step = on_step  # (motor, görüntü zamanı) → None; adımın başında
        self.steps = []
        self.stats = collections.Counter()
        self.last_ingest = None

    def step(self, fetched, payload):
        t = fetched.timestamp()
        self.steps.append(t)
        bad = sum(1 for r in payload if r == "bozuk")  # Engine.ingest gibi: ayrıştırma adımın başında
        self.stats["atlanan filo kaydı"] += bad
        self.last_ingest = (t, len(payload), bad)
        if self.on_step:
            self.on_step(self, t)
        if t in self.fail:
            raise self.fail[t]
        self.now = t
        if t in self.fail_after:  # gerçek Engine.step gibi: zaman ilerledi, araçların bir kısmı güncellendi
            self.v["K1"].label = "BOZUK"
            self.v["K1"].pts.append((t, 9.0, 9.0))
            self.obs.city = 9.9
            raise self.fail_after[t]
        veh = Vehicle()
        veh.pts, veh.near, veh.label = [(t, 1.0, 2.0)], [LAZY], "500T"
        self.v["K1"] = veh
        return {"K1": ("500T", "500T_D_D0", [(3, "S1", t + 120)], None, None, ())}

    def line_targets(self, now):
        return []


def snaps(n, start=NOW):
    return [(datetime.fromtimestamp(start + i * STEP, timezone.utc), []) for i in range(n)]


def tu(now):
    return TripUpdate("T1", start_date="20270115", timestamp=int(now),
                      stop_time_updates=[StopTimeUpdate(stop_sequence=3, stop_id="S1", arrival_time=int(now + 120))])


class LoopCase(unittest.TestCase):
    def setUp(self):
        serve.STOP.clear()
        self.addCleanup(serve.STOP.clear)
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        os.makedirs(os.path.join(self.dir, "state"))
        self.state_path = os.path.join(self.dir, "state", "live_engine.pkl")
        self.gtfs_trips = os.path.join(self.dir, "iett_planned.gtfs.zip")  # planlı tarife (bitiş tarihi denetimi)
        write_gtfs(self.gtfs_trips, ["20991231"])

    def run_serve(self, eng, src, extra=(), replay=None, save_state=None, build_updates=None, schedule=None,
                  more=()):
        """serve() → _serve(); src: (fetched, payload) listesi. → (holder, monitor, signal.signal taklidi)."""
        p = argparse.ArgumentParser()
        serve.add_args(p)
        a = p.parse_args(["--data", self.dir, "--log-dir", "", "--correction", "", "--gbm", "", "--asym", "",
                          "--uncertainty", "", "--warm", "none", "--start", "0", *extra]
                         + (["--replay", replay] if replay else []))
        for k, v in {"routes": "r", "cache": self.dir, "gtfs": "g", "train_passings": [], "gtfs_trips": self.gtfs_trips,
                     "raw": os.path.join(self.dir, "raw")}.items():
            setattr(a, k, v)
        holders, monitors = [], []
        self.consumed = []

        def source(*_):
            for item in src:
                self.consumed.append(item[0].timestamp())
                yield item
        bu = build_updates or (lambda eng_, sch, out, now, shift=0, blockc=None: ([tu(now)], {}, set(), 0, {}))
        patches = [mock.patch.object(serve, "Feed", side_effect=lambda *x, **k: holders.append(Feed(*x, **k))
                                     or holders[-1]),
                   mock.patch.object(serve, "Monitor",
                                     side_effect=lambda *x, **k: monitors.append(Monitor(*x, **k)) or monitors[-1]),
                   mock.patch.object(serve, "http_server"), mock.patch.object(serve, "load_routes"),
                   mock.patch.object(serve, "build"), mock.patch.object(serve, "Table"),
                   mock.patch.object(serve, "load_context"),
                   mock.patch.object(serve, "Schedule", **({"return_value": schedule} if schedule else {})),
                   mock.patch.object(serve, "Engine", return_value=eng),
                   mock.patch.object(serve, "load_state", return_value=False), mock.patch.object(serve, "warm_start"),
                   mock.patch.object(serve, "latest_snapshots", side_effect=source),
                   mock.patch.object(serve, "snapshots", side_effect=source),
                   mock.patch.object(serve, "build_updates", side_effect=bu), *more]
        if save_state is not None:
            patches.append(mock.patch.object(serve, "save_state", save_state))
        sig = mock.patch.object(serve.signal, "signal")
        for pt in patches:
            pt.start()
        self.signal = sig.start()
        self.monitors = monitors
        try:
            serve.serve(a)
        finally:
            for pt in patches + [sig]:
                pt.stop()
        self.assertFalse(monitors[0].thread.is_alive())  # serve() izleyiciyi durdurdu
        return holders[0], monitors[0]

    def sigterm(self):
        """_serve'ün kurduğu SIGTERM işleyicisi (signal.signal taklidinden)."""
        for c in self.signal.call_args_list:
            if c.args[0] == serve.signal.SIGTERM:
                return c.args[1]
        raise AssertionError("SIGTERM işleyicisi kurulmadı")


class ErrorIsolationTest(LoopCase):
    def test_exception_does_not_stop_loop(self):
        eng = FakeEngine(fail={NOW + STEP: RuntimeError("bozuk görüntü")})
        with self.assertLogs("live", "INFO") as cm:
            holder, m = self.run_serve(eng, snaps(3))
        self.assertEqual(eng.steps, [NOW, NOW + STEP, NOW + 2 * STEP])  # hatadan sonra sonraki görüntü işlendi
        self.assertEqual(holder.snapshot, NOW + 2 * STEP)
        self.assertEqual(holder.data["/tripupdates.pb"][1], feed([tu(NOW + 2 * STEP)], int(NOW + 2 * STEP)))
        errs = [r for r in cm.records if r.levelno == logging.ERROR]
        self.assertEqual(len(errs), 1)
        self.assertIsNotNone(errs[0].exc_info)  # traceback günlükte
        self.assertIn("görüntü işlenemedi", errs[0].getMessage())
        self.assertTrue(any("RuntimeError: bozuk görüntü" in o and "Traceback" in o for o in cm.output))
        self.assertTrue(any("canlı döngü yeniden çalışıyor" in o for o in cm.output))
        lp = m.status(NOW + 3 * STEP)["loop"]
        self.assertEqual((lp["errors"], lp["consecutive_errors"]), (1, 0))
        self.assertEqual(lp["last_error_message"], "RuntimeError: bozuk görüntü")
        sch = m.status(NOW)["schedule"]  # planlı tarife denetimi --gtfs-trips'e bağlı
        self.assertEqual((sch["path"], sch["valid_until"], sch["status"]), (self.gtfs_trips, "2099-12-31", "fresh"))
        self.assertIsInstance(lp["last_error"], int)
        self.assertTrue(lp["last_error_ist"])

    def test_failed_step_keeps_previous_publication(self):
        """Hatalı görüntü yayını ve görüntü zamanını değiştirmez: hata sürerse bayat yayın koruması devreye girer."""
        eng = FakeEngine()

        def bu(eng_, sch, out, now, shift=0, blockc=None):
            if now > NOW:
                raise KeyError("eşleştirme")
            return [tu(now)], {}, set(), 0, {}
        with self.assertLogs("live", "ERROR"):
            holder, m = self.run_serve(eng, snaps(3), build_updates=bu)
        self.assertEqual(eng.steps, [NOW, NOW + STEP, NOW + 2 * STEP])
        self.assertEqual((holder.snapshot, m.last_snapshot), (NOW, NOW))
        self.assertEqual(holder.data["/tripupdates.pb"][1], feed([tu(NOW)], int(NOW)))
        with open(os.path.join(self.dir, "state", "tripupdates.pb"), "rb") as f:
            self.assertEqual(f.read(), feed([tu(NOW)], int(NOW)))
        holder.clock = lambda: NOW + 301
        self.assertEqual(holder.view("/tripupdates.pb")[1], feed([], int(NOW + 301)))
        self.assertEqual(m.status(NOW + 301)["feed"]["status"], "stale")

    def test_consecutive_errors_warning_and_log_rate(self):
        n = LOOP_ERROR_WARN + 2
        fail = {NOW + i * STEP: RuntimeError("aynı hata") for i in range(1, n + 1)}
        fail[NOW + (n + 1) * STEP] = ValueError("başka hata")
        eng = FakeEngine(fail=fail)
        with self.assertLogs("live", "ERROR") as cm:
            holder, m = self.run_serve(eng, snaps(n + 2))
        self.assertEqual(len(eng.steps), n + 2)
        tb = [r for r in cm.records if r.exc_info]
        one = [r for r in cm.records if not r.exc_info]
        # aynı hata: ilki traceback, sonrakiler tek satır; hata metni değişince yine traceback
        self.assertEqual([r.exc_info[0] for r in tb], [RuntimeError, ValueError])
        self.assertEqual(len(one), n - 1)
        self.assertTrue(all("art arda" in r.getMessage() for r in one))
        st = m.status(NOW + (n + 2) * STEP)
        self.assertEqual((st["loop"]["errors"], st["loop"]["consecutive_errors"]), (n + 1, n + 1))
        self.assertEqual(st["loop"]["last_error_message"], "ValueError: başka hata")
        w = [x for x in st["warnings"] if x.startswith("canlı döngü")]
        self.assertEqual(len(w), 1)
        self.assertIn(f"art arda {n + 1} görüntü", w[0])
        with self.assertLogs("live", "WARNING"):  # yayın da bayat (hatalar 5 dk'dan uzun sürdü)
            m.check(NOW + (n + 2) * STEP)
        with open(os.path.join(self.dir, "state", "live_status.json"), encoding="utf-8") as f:
            body = json.load(f)
        self.assertEqual(body["loop"]["consecutive_errors"], n + 1)
        self.assertIn(w[0], body["warnings"])
        self.assertEqual(json.loads(holder.get("/status.json")[1])["loop"]["errors"], n + 1)

    def test_below_threshold_no_warning(self):
        eng = FakeEngine(fail={NOW + i * STEP: RuntimeError("x") for i in range(1, LOOP_ERROR_WARN)})
        with self.assertLogs("live", "ERROR"):
            _, m = self.run_serve(eng, snaps(LOOP_ERROR_WARN))
        st = m.status(NOW)
        self.assertEqual(st["loop"]["consecutive_errors"], LOOP_ERROR_WARN - 1)
        self.assertFalse([x for x in st["warnings"] if x.startswith("canlı döngü")])

    def test_keyboard_interrupt_and_system_exit_propagate(self):
        for exc in (KeyboardInterrupt, SystemExit):
            with self.subTest(exc=exc.__name__):
                eng = FakeEngine(fail={NOW + STEP: exc()})
                with self.assertRaises(exc):
                    self.run_serve(eng, snaps(3))
                self.assertEqual(eng.steps, [NOW, NOW + STEP])
                self.assertFalse(self.monitors[-1].thread.is_alive())  # serve()'ün finally'si yine çalıştı
                self.assertEqual(self.monitors[-1].loop["errors"], 0)

    def test_sigterm_during_failing_step_exits_without_save(self):
        """Hatalı adımda SIGTERM: döngü biter; durum şüpheli olduğu için kapanış kaydı yapılmaz."""
        save = mock.MagicMock()

        def on_step(e, t):
            if t == NOW + STEP:
                self.sigterm()(serve.signal.SIGTERM, None)
        eng = FakeEngine(fail={NOW + STEP: RuntimeError("x")}, on_step=on_step)
        with self.assertLogs("live", "WARNING") as cm:
            self.run_serve(eng, snaps(5), save_state=save)
        self.assertEqual(eng.steps, [NOW, NOW + STEP])  # hatadan sonra STOP görüldü, döngü bitti
        self.assertEqual(self.consumed, [NOW, NOW + STEP])
        save.assert_not_called()
        self.assertTrue(any("diskteki son sağlam kayıt korunuyor" in o for o in cm.output))

    def test_sigterm_after_success_saves(self):
        save = mock.MagicMock()

        def on_step(e, t):
            if t == NOW + 2 * STEP:
                self.sigterm()(serve.signal.SIGTERM, None)
        eng = FakeEngine(fail={NOW + STEP: RuntimeError("x")}, on_step=on_step)
        with self.assertLogs("live", "ERROR"):
            _, m = self.run_serve(eng, snaps(5), save_state=save)
        save.assert_called_once()  # hatadan sonraki başarılı adım şüpheyi kaldırdı: temiz kapanış kaydı
        self.assertEqual(save.call_args.args[2], self.state_path)
        self.assertFalse(m.loop["state_suspect"])

    def test_sigterm_normal_step_single_save(self):
        """Periyodik kayıt zamanı gelmiş olsa da STOP'ta yalnız kapanış kaydı (iki kez yazılmaz)."""
        save = mock.MagicMock(side_effect=lambda eng, *_a, **_k: times.append(eng.now))
        times = []

        def on_step(e, t):
            if t == NOW + 10 * STEP:
                self.sigterm()(serve.signal.SIGTERM, None)
        eng = FakeEngine(on_step=on_step)
        self.run_serve(eng, snaps(20), save_state=save)
        self.assertEqual(eng.steps[-1], NOW + 10 * STEP)
        self.assertEqual(times, [NOW + 300, NOW + 600])  # periyodik +300; +600'de yalnız kapanış kaydı


class PeriodicSaveTest(LoopCase):
    def test_periodic_save_interval_and_loadable(self):
        times = []
        real = serve.save_state

        def save(eng, deppred, path, shadow=None):
            times.append(eng.now)
            self.assertEqual(self.holder_snapshot(), eng.now)  # o adımın yayını kayıttan önce yapılmış
            real(eng, deppred, path, shadow)
        eng = FakeEngine()
        with self.assertLogs("live", "INFO") as cm:
            _, m = self.run_serve(eng, snaps(25), save_state=save)  # 24 dk, bayrak varsayılanı 300 sn
        self.assertEqual(times, [NOW + 300, NOW + 600, NOW + 900, NOW + 1200])
        self.assertTrue(any("motor durumu kaydedildi" in o for o in cm.output))  # süre ve boyut günlükte
        self.assertFalse(os.path.exists(self.state_path + ".tmp"))
        lp = m.status(NOW)["loop"]
        self.assertEqual((lp["state_saves"], lp["state_save_errors"], lp["state_save_failed"]), (4, 0, False))
        self.assertIsNotNone(lp["state_save_s"])
        e = FakeEngine()
        self.assertTrue(load_state(e, None, self.state_path, NOW + 1200 + 60))  # açılış yüklemesi aynen çalışır
        self.assertEqual((e.now, e.v["K1"].label), (NOW + 1200, "500T"))
        self.assertIs(e.v["K1"].near[0], LAZY)

    def holder_snapshot(self):
        """Yayındaki görüntü zamanı (run_serve sırasında, son publish edilen Feed)."""
        return self._last_feed.snapshot

    def setUp(self):
        super().setUp()
        self._last_feed = None
        orig = Feed.publish
        test = self

        def publish(holder, snapshot, items):
            test._last_feed = holder
            return orig(holder, snapshot, items)
        p = mock.patch.object(Feed, "publish", publish)
        p.start()
        self.addCleanup(p.stop)

    def test_flag(self):
        p = argparse.ArgumentParser()
        serve.add_args(p)
        self.assertEqual(p.parse_args([]).save_state_every, 300)
        self.assertEqual(p.parse_args(["--save-state-every", "120"]).save_state_every, 120)

    def test_custom_interval_and_off(self):
        for extra, want in ((["--save-state-every", "120"], [NOW + 120 * i for i in range(1, 5)]),
                            (["--save-state-every", "0"], [])):
            with self.subTest(extra=extra):
                save = mock.MagicMock(side_effect=lambda eng, *_a, **_k: times.append(eng.now))
                times = []
                self.run_serve(FakeEngine(), snaps(10), extra=extra, save_state=save)
                self.assertEqual(times, want)

    def test_replay_no_periodic_save(self):
        save = mock.MagicMock()
        self.run_serve(FakeEngine(), snaps(25), replay="2027-01-15", save_state=save)
        save.assert_not_called()  # tekrar oynatma canlının durum dosyasına yazmaz

    def test_save_error_does_not_stop_loop(self):
        calls = []

        def save(eng, deppred, path, shadow=None):
            calls.append(eng.now)
            if len(calls) == 1:
                raise OSError(28, "No space left on device")
        eng = FakeEngine()
        with self.assertLogs("live", "WARNING") as cm:
            holder, m = self.run_serve(eng, snaps(12), extra=["--save-state-every", "300"], save_state=save)
        self.assertEqual(len(eng.steps), 12)
        self.assertEqual(holder.snapshot, NOW + 11 * STEP)
        self.assertTrue(any("motor durumu kaydedilemedi" in o for o in cm.output))
        self.assertEqual(calls, [NOW + 300, NOW + 600])
        lp = m.status(NOW)["loop"]
        self.assertEqual((lp["state_saves"], lp["state_save_errors"], lp["state_save_failed"]), (1, 1, False))
        self.assertEqual(lp["errors"], 0)  # kayıt hatası görüntü hatası sayılmaz
        self.assertIn("No space left", lp["last_state_save_error"])

    def test_save_error_warning_until_next_success(self):
        save = mock.MagicMock(side_effect=OSError("disk"))
        with self.assertLogs("live", "WARNING"):
            _, m = self.run_serve(FakeEngine(), snaps(7), extra=["--save-state-every", "300"], save_state=save)
        st = m.status(NOW)
        self.assertTrue(st["loop"]["state_save_failed"])
        self.assertTrue([w for w in st["warnings"] if w.startswith("motor durumu kaydedilemedi")])


class SuspectStateTest(LoopCase):
    """Durumu değiştirdikten sonra hata veren adım (gerçek Engine.step gibi): kısmi durum diske yazılmaz."""

    def test_partial_step_not_saved_on_shutdown(self):
        def on_step(e, t):
            if t == NOW + 3 * STEP:
                self.sigterm()(serve.signal.SIGTERM, None)
        eng = FakeEngine(fail_after={NOW + 3 * STEP: ValueError("hour must be in 0..23")}, on_step=on_step)
        with self.assertLogs("live", "WARNING") as cm:
            _, m = self.run_serve(eng, snaps(6), extra=["--save-state-every", "120"])
        self.assertEqual(eng.steps, [NOW + i * STEP for i in range(4)])
        self.assertEqual(eng.now, NOW + 3 * STEP)  # bellekte zaman ilerlemiş, etiket bozulmuş
        self.assertTrue(m.loop["state_suspect"])
        self.assertTrue(any("kaydedilmedi" in o for o in cm.output))
        e = FakeEngine()  # diskte +120 sn'deki sağlam periyodik kayıt
        self.assertTrue(load_state(e, None, self.state_path, NOW + 4 * STEP))
        self.assertEqual((e.now, e.v["K1"].label, e.obs.city), (NOW + 2 * STEP, "500T", 1.0))
        self.assertFalse(os.path.exists(self.state_path + ".tmp"))

    def test_no_periodic_save_while_suspect_then_resumes(self):
        times = []
        real = serve.save_state

        def save(eng, deppred, path, shadow=None):
            times.append(eng.now)
            real(eng, deppred, path, shadow)

        def on_step(e, t):
            if t == NOW + 6 * STEP:
                self.sigterm()(serve.signal.SIGTERM, None)
        # +120 sağlam kayıt; +180 ve +240 kısmi hata (+240'ta kayıt zamanı gelmişti); +300 başarılı → hemen kayıt
        eng = FakeEngine(fail_after={NOW + 3 * STEP: RuntimeError("a"), NOW + 4 * STEP: RuntimeError("a")},
                         on_step=on_step)
        with self.assertLogs("live", "INFO") as cm:
            _, m = self.run_serve(eng, snaps(9), extra=["--save-state-every", "120"], save_state=save)
        self.assertEqual(times, [NOW + 2 * STEP, NOW + 5 * STEP, NOW + 6 * STEP])  # son: kapanış kaydı
        self.assertFalse(m.loop["state_suspect"])
        self.assertTrue(any("canlı döngü yeniden çalışıyor" in o for o in cm.output))
        e = FakeEngine()
        self.assertTrue(load_state(e, None, self.state_path, NOW + 7 * STEP))
        self.assertEqual(e.now, NOW + 6 * STEP)

    def test_status_flag(self):
        eng = FakeEngine(fail_after={NOW + STEP: RuntimeError("a")})
        with self.assertLogs("live", "ERROR"):
            _, m = self.run_serve(eng, snaps(2))
        self.assertTrue(m.status(NOW)["loop"]["state_suspect"])


class AuxWriteTest(LoopCase):
    """Yayından sonraki yardımcı yazım hataları (line_targets.json, diskteki tripupdates.pb, öz-ölçüm kaydı) ayrı
    sayılır: görüntü başarılı, yayın güncel, periyodik kayıt sürer."""

    def check_published(self, holder, m, n):
        last = NOW + (n - 1) * STEP
        self.assertEqual((holder.snapshot, m.last_snapshot), (last, last))
        self.assertEqual(holder.data["/tripupdates.pb"][1], feed([tu(last)], int(last)))
        lp = m.status(last)["loop"]
        self.assertEqual((lp["errors"], lp["consecutive_errors"], lp["state_suspect"]), (0, 0, False))
        return lp

    def test_line_targets_error(self):
        save = mock.MagicMock(side_effect=lambda eng, *_a, **_k: times.append(eng.now))
        times = []
        n = 7
        wj = mock.patch.object(serve, "write_json_atomic", side_effect=PermissionError(13, "Permission denied"))
        with self.assertLogs("live", "WARNING") as cm:
            holder, m = self.run_serve(FakeEngine(), snaps(n), extra=["--save-state-every", "120"], save_state=save,
                                       more=[wj])
        lp = self.check_published(holder, m, n)
        self.assertEqual((lp["aux_errors"], lp["consecutive_aux_errors"]), (n, n))
        self.assertIn("Permission denied", lp["last_aux_error_message"])
        self.assertEqual(times, [NOW + 120, NOW + 240, NOW + 360])  # periyodik kayıt engellenmedi
        with open(os.path.join(self.dir, "state", "tripupdates.pb"), "rb") as f:  # diğer yardımcı yazım sürdü
            self.assertEqual(f.read(), feed([tu(NOW + (n - 1) * STEP)], int(NOW + (n - 1) * STEP)))
        warns = [r for r in cm.records if "yardımcı yazım" in r.getMessage()]
        self.assertEqual(len(warns), 1)  # aynı hata: günlükte bir kez (10 dk'da bir tekrar)
        self.assertIn("line_targets.json", warns[0].getMessage())
        self.assertFalse([r for r in cm.records if "görüntü işlenemedi" in r.getMessage()])
        w = m.status(NOW + (n - 1) * STEP)["warnings"]
        self.assertTrue([x for x in w if "yardımcı dosyalar art arda" in x and "HTTP yayını güncel" in x])
        self.assertFalse([x for x in w if "görüntü işlenemedi" in x])

    def test_tripupdates_file_error_then_recovery(self):
        os.makedirs(os.path.join(self.dir, "state", "tripupdates.pb"))  # dizin: os.replace hata verir

        def on_step(e, t):
            if t == NOW + 4 * STEP:
                os.rmdir(os.path.join(self.dir, "state", "tripupdates.pb"))
        with self.assertLogs("live", "INFO") as cm:
            holder, m = self.run_serve(FakeEngine(on_step=on_step), snaps(6))
        lp = self.check_published(holder, m, 6)
        self.assertEqual((lp["aux_errors"], lp["consecutive_aux_errors"]), (4, 0))
        self.assertTrue(any("yardımcı dosyalar yeniden yazılıyor" in o for o in cm.output))
        self.assertTrue(os.path.isfile(os.path.join(self.dir, "state", "tripupdates.pb")))

    def test_selfcheck_log_error_does_not_block_publication(self):
        livelog = mock.MagicMock(last=0.0)
        livelog.maybe_write.side_effect = OSError("disk dolu")
        ll = mock.patch.object(serve, "LiveLog", return_value=livelog)
        with self.assertLogs("live", "WARNING") as cm:
            holder, m = self.run_serve(FakeEngine(), snaps(3), extra=["--log-dir", self.dir], more=[ll])
        lp = self.check_published(holder, m, 3)
        self.assertEqual(lp["aux_errors"], 3)
        self.assertTrue(any("öz-ölçüm kaydı" in o for o in cm.output))


class LoadedScheduleWiringTest(LoopCase):
    def test_monitor_uses_loaded_calendar(self):
        from datetime import date
        from types import SimpleNamespace
        sch = SimpleNamespace(calendar={"I": {"end_date": "20270120"}, "C": {"end_date": "20270118"}})
        mtime = os.stat(self.gtfs_trips).st_mtime
        _, m = self.run_serve(FakeEngine(), snaps(1), schedule=sch)
        self.assertEqual(m.schedule.loaded, (date(2027, 1, 20), mtime))
        st = m.status(NOW)
        self.assertEqual((st["schedule_valid_until"], st["schedule"]["basis"]), ("2027-01-20", "loaded"))
        self.assertEqual(st["schedule"]["disk_valid_until"], "2099-12-31")
        self.assertEqual(st["schedule"]["status"], "expiring")  # bellekteki takvim 5 gün sonra bitiyor

def payload(n, bad):
    return ["iyi"] * (n - bad) + ["bozuk"] * bad


class IngestCounterTest(LoopCase):
    """Motorun atladığı bozuk filo kayıtları /status.json'da (toplam + son görüntü); belirgin payda uyarı."""

    def test_counters_and_warning_through_loop(self):
        seen = {}

        def on_step(e, t):  # adımın başında izleyicinin gördüğü (önceki görüntünün) sayaçlar
            seen[t] = self.monitors[-1].status(t)
        src = [(datetime.fromtimestamp(NOW + i * STEP, timezone.utc), p)
               for i, p in enumerate([payload(1000, 2), payload(1000, 300), payload(1000, 0)])]
        eng = FakeEngine(fail={NOW + STEP: RuntimeError("bozuk görüntü")}, on_step=on_step)
        with self.assertLogs("live", "ERROR"):
            holder, m = self.run_serve(eng, src)
        self.assertNotIn("filo görüntüsü", " ".join(seen[NOW]["warnings"]))  # henüz görüntü yok
        self.assertIsNone(seen[NOW]["ingest"]["last_records"])
        ig = seen[NOW + STEP]["ingest"]  # tek tük (2/1000): uyarı yok
        self.assertEqual((ig["skipped_total"], ig["last_records"], ig["last_skipped"]), (2, 1000, 2))
        self.assertFalse([w for w in seen[NOW + STEP]["warnings"] if w.startswith("filo görüntüsü")])
        # adım ayrıştırmadan sonra düştü: sayaçlar yine güncel, %30 atlandı → uyarı
        st = seen[NOW + 2 * STEP]
        self.assertEqual((st["ingest"]["skipped_total"], st["ingest"]["last_skipped"]), (302, 300))
        self.assertEqual(st["ingest"]["last_skipped_share"], 0.3)
        self.assertEqual(st["ingest"]["last_snapshot"], int(NOW + STEP))
        w = [x for x in st["warnings"] if x.startswith("filo görüntüsü")]
        self.assertEqual(len(w), 1)
        self.assertIn("1000 kaydın 300'i (%30.0)", w[0])
        st = m.status(NOW + 3 * STEP)  # temiz görüntü: uyarı kalkar, toplam korunur
        self.assertEqual((st["ingest"]["skipped_total"], st["ingest"]["last_skipped"]), (302, 0))
        self.assertEqual(st["warnings"], [])
        m.check(NOW + 3 * STEP)
        body = json.loads(holder.get("/status.json")[1])
        self.assertEqual(body["ingest"], st["ingest"])
        with open(os.path.join(self.dir, "state", "live_status.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["ingest"]["skipped_total"], 302)


class AtomicSaveTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "live_engine.pkl")

    def engine(self, now):
        e = FakeEngine()
        e.step(datetime.fromtimestamp(now, timezone.utc), [])
        return e

    def test_interrupted_write_keeps_previous_file(self):
        save_state(self.engine(NOW), None, self.path)
        with open(self.path, "rb") as f:
            before = f.read()

        def broken(obj, f, protocol=None):
            f.write(b"yarim")
            raise OSError("disk dolu")
        with mock.patch.object(serve.pickle, "dump", broken), self.assertRaises(OSError):
            save_state(self.engine(NOW + 60), None, self.path)
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), before)  # yarım yazım asıl dosyaya geçmedi
        e = FakeEngine()
        self.assertTrue(load_state(e, None, self.path, NOW + 60))
        self.assertEqual(e.now, NOW)


class MonitorLoopTest(unittest.TestCase):
    def test_traceback_rate(self):
        m = Monitor({})
        self.assertTrue(m.step_failed(NOW, RuntimeError("a")))
        self.assertFalse(m.step_failed(NOW + 60, RuntimeError("a")))
        self.assertTrue(m.step_failed(NOW + 120, RuntimeError("b")))  # metin değişti
        self.assertFalse(m.step_failed(NOW + 180, RuntimeError("b")))
        self.assertTrue(m.step_failed(NOW + 120 + WARN_REPEAT, RuntimeError("b")))  # sürüyor: tekrar
        self.assertTrue(m.step_failed(NOW - 3600, RuntimeError("b")))  # saat geri alındı
        with self.assertLogs("live", "INFO"):
            m.step_ok()
        self.assertTrue(m.step_failed(NOW + 9000, RuntimeError("b")))  # yeni hata dizisinin ilki
        self.assertEqual((m.loop["errors"], m.loop["consecutive_errors"]), (7, 1))

    def test_status_json_serializable_and_default(self):
        m = Monitor({})
        st = m.status(NOW)
        self.assertEqual(st["loop"]["errors"], 0)
        self.assertEqual(st["loop"]["warn_after"], LOOP_ERROR_WARN)
        self.assertEqual(st["warnings"], [])
        m.state_save_failed(NOW, OSError("x"))
        m.step_failed(NOW, RuntimeError("y"))
        json.dumps(m.status(NOW), ensure_ascii=False)
        with self.assertNoLogs("live", "INFO"):
            Monitor({}).step_ok()  # hata yokken sessiz

    def test_ingest_threshold(self):
        def warns(n, bad):
            m = Monitor({})
            m.ingested(bad, (NOW, n, bad))
            st = m.status(NOW)
            json.dumps(st, ensure_ascii=False)
            return [w for w in st["warnings"] if w.startswith("filo görüntüsü")]
        self.assertEqual((SKIP_WARN_SHARE, SKIP_WARN_MIN), (0.01, 10))
        for n, bad in ((6922, 0), (6922, 1), (6922, 40), (6922, 69), (5, 5), (9, 9), (0, 0), (None, 3)):
            with self.subTest(n=n, bad=bad):
                self.assertEqual(warns(n, bad), [])  # temiz, tek tük, %1 altı, küçük görüntü, boş, uzunluksuz
        for n, bad in ((6922, 70), (6922, 230), (6922, 6922), (10, 10), (1000, 10)):
            with self.subTest(n=n, bad=bad):
                self.assertEqual(len(warns(n, bad)), 1)  # garaj, operatör, şema değişikliği

    def test_ingest_warning_expires_with_snapshot_age(self):
        def skip_warns(st):
            return [w for w in st["warnings"] if w.startswith("filo görüntüsü")]
        m = Monitor({}, stale_after=300)
        m.ingested(300, (NOW, 1000, 300))
        m.last_snapshot = NOW - STEP  # yayındaki görüntü daha eski (son adım ayrıştırmadan sonra düştü): yaş ona bağlı değil
        self.assertEqual(m.ingest["warn_fresh_s"], 300)
        for age in (0, 120, 300):  # sınırın altında uyarı sürer
            with self.subTest(age=age):
                self.assertEqual(len(skip_warns(m.status(NOW + age))), 1)
        # yeni görüntü gelmeden sınır geçti: uyarı kalkar, sayaçlar durur; bayat yayın uyarısı devralır
        st = m.status(NOW + 301)
        self.assertEqual(skip_warns(st), [])
        self.assertEqual((st["ingest"]["skipped_total"], st["ingest"]["last_skipped"], st["ingest"]["last_records"],
                          st["ingest"]["last_snapshot"]), (300, 300, 1000, int(NOW)))
        self.assertEqual(st["feed"]["status"], "stale")
        self.assertEqual(skip_warns(m.status(NOW + 86400)), [])
        m.ingested(600, (NOW + 86400, 1000, 300))  # akış döndü, sorun sürüyor: uyarı yeniden
        self.assertEqual(len(skip_warns(m.status(NOW + 86400 + 60))), 1)
        # koruma kapalı (--stale-after 0): varsayılan sınır; tekrar oynatma: yaş denetimi yok (görüntü zamanı geçmişte)
        self.assertEqual(Monitor({}).ingest["warn_fresh_s"], SKIP_WARN_FRESH)
        m = Monitor({}, replay=True)
        m.ingested(300, (NOW, 1000, 300))
        self.assertIsNone(m.ingest["warn_fresh_s"])
        self.assertEqual(len(skip_warns(m.status(NOW + 86400))), 1)

    def test_ingest_default_and_bad_input(self):
        m = Monitor({})
        ig = m.status(NOW)["ingest"]
        self.assertEqual((ig["skipped_total"], ig["last_records"], ig["last_skipped"], ig["last_skipped_share"]),
                         (0, None, None, None))
        m.ingested(3, None)  # motor henüz görüntü ayrıştırmadı: yalnız toplam
        self.assertEqual((m.ingest["skipped_total"], m.ingest["last_snapshot"]), (3, None))
        before = m.ingest
        for total, last in ((mock.MagicMock(), mock.MagicMock()), (None, (NOW, 5, 1)), (1, ("x", 5, 1)), (1, (NOW,))):
            m.ingested(total, last)  # istisna atmaz, sayaçlar olduğu gibi
            self.assertIs(m.ingest, before)


class SaveCostTest(unittest.TestCase):
    """Kayıt süresi kaba ölçüm (eşik gevşek; sayı rapor için günlüğe): 3000 araç × 120 nokta, 20 000 segment."""

    def test_save_cost(self):
        e = FakeEngine()
        e.now = NOW
        for i in range(3000):
            v = Vehicle()
            v.pts = [(NOW - 60 * j, 1000.0 + j, 2000.0 + j) for j in range(120)]
            v.near = [LAZY] * 120
            v.label, v.recent = "500T", [("500T", NOW)] * 4
            e.v[f"K{i}"] = v
        for s in range(20000):
            e.obs.seg[(f"S{s}", f"S{s + 1}")].extend((NOW - 60 * j, 90.0) for j in range(5))
            e.obs.last[(f"S{s}", f"S{s + 1}")] = (NOW, 90.0)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.pkl")
            t0 = time.time()
            save_state(e, None, path)
            dt = time.time() - t0
            size = os.path.getsize(path)
        logging.getLogger("live.test").info("kayıt: %.2f sn, %.1f MB", dt, size / 1e6)
        self.assertLess(dt, scale(30))


if __name__ == "__main__":
    logging.basicConfig()
    unittest.main()
