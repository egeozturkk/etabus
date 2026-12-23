"""Toplayıcı testleri. Hepsi sahte yerel sunucuyla çalışır; gerçek İBB API'si çağrılmaz.

Çalıştırma: python3 -m unittest discover -s tests -v
"""
import gzip
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from collector.budget import Budget
from collector.http import LimitExceeded
from collector.soap import BudgetUnavailable, SoapClient, SoapFault, parse_wsdl
from collector.state import StreamState, read_json, write_json_atomic
from collector.stats import max_in_window, summarize
from collector.storage import RawWriter, read_records, recent_fetch_times
from collector.streams import (ArchiveTasksStream, Context, FleetStream, LinePositionsStream,
                               MetroStatusStream, PlannedDeparturesStream, TrafficIncidentsStream, TrafficIndexStream)
from tests._env import scale
from tests.fake_asmx import FLEET, WSDL_DIR, FakeServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def dt_iso(epoch: float) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat(timespec="seconds")


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def make_ctx(server, data_dir, max_per_hour=90, fleet_interval=60, clock=time.time):
    state_dir = os.path.join(data_dir, "state")
    budget = Budget(os.path.join(state_dir, "budget.json"), max_per_hour, clock=clock)
    soap = SoapClient(server.url + "/iett", state_dir, budget, timeout=5, fallback_wsdl_dir=WSDL_DIR)
    return Context(data_dir=data_dir, soap=soap, budget=budget, writer=RawWriter(data_dir),
                   state=StreamState(os.path.join(state_dir, "streams.json")),
                   fleet_interval=fleet_interval, timeout=5, ckan_url=server.url + "/ckan",
                   tkm_url=server.url + "/tkm", metro_url=server.url + "/metro",
                   priority_lines_file=os.path.join(data_dir, "priority_lines.txt"))


class ServerTest(unittest.TestCase):
    limit_after = None
    server_cls = FakeServer

    def setUp(self):
        self.server = self.server_cls(limit_after=self.limit_after).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.data = self.tmp.name

    def tearDown(self):
        self.server.close()
        self.tmp.cleanup()


class TestWsdl(unittest.TestCase):
    def test_parse_real_wsdl(self):
        with open(os.path.join(WSDL_DIR, "SeferGerceklesme.wsdl"), "rb") as f:
            w = parse_wsdl(f.read())
        self.assertEqual(w.tns, "http://tempuri.org/")
        self.assertEqual(w.ops["GetHatOtoKonum_json"].params, ["HatKodu"])
        self.assertEqual(w.ops["GetFiloAracKonum_json"].params, [])
        self.assertEqual(w.ops["GetFiloAracKonum_json"].action, "http://tempuri.org/GetFiloAracKonum_json")

    def test_parse_archive_param(self):
        with open(os.path.join(WSDL_DIR, "ibb360.wsdl"), "rb") as f:
            self.assertEqual(parse_wsdl(f.read()).ops["GetIettArsivGorev_json"].params, ["Tarih"])


class TestBudget(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "budget.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_limit_and_window(self):
        c = Clock()
        b = Budget(self.path, 3, clock=c)
        self.assertTrue(all(b.try_acquire() for _ in range(3)))
        self.assertFalse(b.try_acquire())
        c.t += 1800
        self.assertFalse(b.try_acquire())
        c.t += 1801  # ilk çağrılar pencereden çıktı
        self.assertTrue(b.try_acquire())

    def test_persists_across_restart(self):
        c = Clock()
        b = Budget(self.path, 2, clock=c)
        b.try_acquire()
        b.try_acquire()
        b2 = Budget(self.path, 2, clock=c)  # yeniden başlatma
        self.assertFalse(b2.try_acquire())
        self.assertEqual(b2.snapshot()["used_last_hour"], 2)

    def test_reserve_leaves_room(self):
        b = Budget(self.path, 3, clock=Clock())
        self.assertTrue(b.try_acquire(reserve=2))
        self.assertFalse(b.try_acquire(reserve=2))
        self.assertTrue(b.try_acquire())

    def test_block_until_next_hour(self):
        c = Clock(3600 * 500_000 + 1200)  # saat başından 20 dk sonra
        b = Budget(self.path, 10, clock=c)
        b.block_until_next_hour()
        self.assertFalse(b.try_acquire())
        c.t += 2400 + 61
        self.assertTrue(b.try_acquire())
        self.assertFalse(Budget(self.path, 10, clock=Clock(c.t - 100)).try_acquire())

    def test_repeated_limit_signals_escalate(self):
        c = Clock(3600 * 500_000 + 1200)
        b = Budget(self.path, 10, clock=c)
        b.block_until_next_hour()  # 1. işaret: saat başı + 1 dk
        self.assertAlmostEqual(b.blocked_until - c.t, 2400 + 60)
        c.t = b.blocked_until + 10
        b.block_until_next_hour()  # 2. işaret: 2 saat
        self.assertAlmostEqual(b.blocked_until - c.t, 7200)
        c.t = b.blocked_until + 10
        b.block_until_next_hour()  # 3.: 4 saat
        self.assertAlmostEqual(b.blocked_until - c.t, 14400)
        c.t = b.blocked_until + 10
        b.block_until_next_hour()  # 4.: en çok 6 saat
        self.assertAlmostEqual(b.blocked_until - c.t, 21600)
        # Durum yeniden başlatmada korunur; 6 saatten uzun sessizlikten sonra sayaç sıfırlanır.
        c.t = b.blocked_until + 6 * 3600 + 1
        b2 = Budget(self.path, 10, clock=c)
        self.assertEqual(b2.strikes, 4)
        b2.block_until_next_hour()
        self.assertEqual(b2.strikes, 1)
        self.assertLessEqual(b2.blocked_until - c.t, 3600 + 60)

    def test_merge_observed_counts_foreign_calls_once(self):
        c = Clock()
        b = Budget(self.path, 100, clock=c)
        b.try_acquire()  # kendi çağrımız: t
        c.t += 30
        own_raw = c.t - 28  # aynı çağrının ham kaydı 2 sn sonra yazıldı
        foreign = [c.t - 600, c.t - 300, c.t - 5000]  # başka süreç; sonuncusu pencere dışında
        self.assertEqual(b.merge_observed([own_raw] + foreign), 2)
        self.assertEqual(b.snapshot()["used_last_hour"], 3)
        self.assertEqual(b.merge_observed([own_raw] + foreign), 0)  # tekrar birleştirmek şişirmez

    def test_recent_fetch_times_reads_capture_format(self):
        with tempfile.TemporaryDirectory() as d:
            w = RawWriter(d)
            w.write("fleet", {}, payload=[{"KapiNo": "x"}])
            day = os.listdir(os.path.join(d, "raw", "fleet"))[0]
            with gzip.open(os.path.join(d, "raw", "fleet", day), "at") as f:  # geçici betiğin biçimi
                f.write(json.dumps({"fetched_at_utc": "2001-01-01T00:00:00+00:00", "ok": True}) + "\n")
                f.write(json.dumps({"fetched_at_utc": dt_iso(time.time() - 10), "ok": True}) + "\n")
            times = recent_fetch_times(d, ["fleet", "line_positions"], time.time() - 3600)
            self.assertEqual(len(times), 2)

    def test_corrupt_state_is_safe(self):
        with open(self.path, "w") as f:
            f.write("{bozuk")
        self.assertFalse(Budget(self.path, 10, clock=Clock()).try_acquire())


class TestStorage(unittest.TestCase):
    def test_gzip_append_and_read(self):
        with tempfile.TemporaryDirectory() as d:
            for i in range(3):  # her seferinde yeni yazıcı = yeniden başlatma
                RawWriter(d).write("fleet", {"i": i}, payload=[{"KapiNo": str(i)}])
            RawWriter(d).write("fleet", {"i": 3}, error="URLError: x")
            path = RawWriter(d).path("fleet", os.listdir(os.path.join(d, "raw", "fleet"))[0][:10])
            recs = list(read_records(path))
            self.assertEqual([r["params"]["i"] for r in recs], [0, 1, 2, 3])
            self.assertTrue(recs[0]["ok"])
            self.assertFalse(recs[3]["ok"])
            self.assertIn("error", recs[3])
            with gzip.open(path, "rt") as f:  # standart gzip okuyucusu da tüm üyeleri okur
                self.assertEqual(len(f.read().splitlines()), 4)

    def test_truncated_tail_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            w = RawWriter(d)
            p = w.write("x", {}, payload=1)
            w.write("x", {}, payload=2)
            with open(p, "ab") as f:
                f.write(gzip.compress(b'{"payload":3}\n')[:12])  # yarım kalmış üye
            self.assertEqual([r["payload"] for r in read_records(p)], [1, 2])


class TestSoap(ServerTest):
    def test_call_uses_wsdl_param_name(self):
        ctx = make_ctx(self.server, self.data)
        rows = ctx.soap.call("SeferGerceklesme", "GetHatOtoKonum_json", "500T")
        self.assertEqual(rows[0]["hatkodu"], "500T")
        svc, method, params = self.server.calls[-1]
        self.assertEqual((svc, method, params), ("SeferGerceklesme", "GetHatOtoKonum_json", {"HatKodu": "500T"}))
        # WSDL GET + POST ikisi de bütçeden düşer
        self.assertEqual(ctx.budget.snapshot()["used_last_hour"], 2)

    def test_unbudgeted_service_does_not_use_budget(self):
        ctx = make_ctx(self.server, self.data)
        ctx.soap.call("HatDurakGuzergah", "GetHat_json", "")
        self.assertEqual(ctx.budget.snapshot()["used_last_hour"], 0)

    def test_wsdl_cached_on_disk(self):
        make_ctx(self.server, self.data).soap.call("Duyurular", "GetDuyurular_json")
        make_ctx(self.server, self.data).soap.call("Duyurular", "GetDuyurular_json")
        self.assertEqual(self.server.count("Duyurular", "WSDL"), 1)

    def test_non_limit_fault(self):
        ctx = make_ctx(self.server, self.data)
        self.server.responses.pop("GetDuyurular_json")
        with self.assertRaises(SoapFault):
            ctx.soap.call("Duyurular", "GetDuyurular_json")
        self.assertIsNone(ctx.budget.snapshot()["blocked_until"])


class TestLimitFault(ServerTest):
    limit_after = 3  # WSDL + 2 çağrı serbest, sonra limit fault'u

    def test_limit_blocks_further_calls(self):
        ctx = make_ctx(self.server, self.data)
        ctx.soap.call("SeferGerceklesme", "GetFiloAracKonum_json")
        ctx.soap.call("SeferGerceklesme", "GetFiloAracKonum_json")
        with self.assertRaises(LimitExceeded):
            ctx.soap.call("SeferGerceklesme", "GetFiloAracKonum_json")
        self.assertIsNotNone(ctx.budget.snapshot()["blocked_until"])
        with self.assertRaises(BudgetUnavailable):
            ctx.soap.call("SeferGerceklesme", "GetFiloAracKonum_json")
        self.assertEqual(self.server.count("SeferGerceklesme"), 4)
        # yeniden başlatma da engeli korur
        with self.assertRaises(BudgetUnavailable):
            make_ctx(self.server, self.data).soap.call("SeferGerceklesme", "GetFiloAracKonum_json")
        self.assertEqual(self.server.count("SeferGerceklesme"), 4)


class TestStreams(ServerTest):
    def test_line_rotation_priority_and_vehicle_map(self):
        ctx = make_ctx(self.server, self.data)
        write_json_atomic(os.path.join(ctx.state_dir, "lines.json"), ["A", "B", "C"])
        with open(ctx.priority_lines_file, "w") as f:
            f.write("# yoğun\nP\n")
        s = LinePositionsStream(ctx)
        self.assertAlmostEqual(s.interval, 3600 / (90 - 60 - 2))
        for _ in range(9):
            s.run_once()
        seen = [p["HatKodu"] for _, m, p in self.server.calls if m == "GetHatOtoKonum_json"]
        self.assertEqual(seen, ["A", "B", "C", "P", "A", "B", "C", "P", "A"])
        vmap = read_json(os.path.join(ctx.state_dir, "vehicle_line_map.json"), {})
        self.assertEqual(vmap["P-1"]["hatkodu"], "P")
        # rotasyon yeniden başlatmada kaldığı yerden devam eder
        LinePositionsStream(make_ctx(self.server, self.data)).run_once()
        self.assertEqual(self.server.calls[-1][2]["HatKodu"], "B")

    def test_priority_share(self):
        ctx = make_ctx(self.server, self.data)
        ctx.priority_share = 0.75
        write_json_atomic(os.path.join(ctx.state_dir, "lines.json"), ["A", "B"])
        with open(ctx.priority_lines_file, "w") as f:
            f.write("P\nQ\n")
        s = LinePositionsStream(ctx)
        for _ in range(8):
            s.run_once()
        seen = [p["HatKodu"] for _, m, p in self.server.calls if m == "GetHatOtoKonum_json"]
        self.assertEqual(seen, ["A", "P", "Q", "P", "B", "Q", "P", "Q"])  # 8 çağrının 6'sı öncelikli

    def test_line_targets_from_publisher(self):
        ctx = make_ctx(self.server, self.data)
        write_json_atomic(os.path.join(ctx.state_dir, "lines.json"), ["A", "B", "C", "D"])
        with open(ctx.priority_lines_file, "w") as f:
            f.write("P\n")
        tpath = os.path.join(ctx.state_dir, "line_targets.json")
        write_json_atomic(tpath, {"generated": time.time(), "lines": [["C", 9.0], ["X", 5.0], ["A", 2.0]]})
        s = LinePositionsStream(ctx)
        for _ in range(5):
            s.run_once()
        # C ve A hedeften (X bilinmeyen hat), sonra ikisi de son bir saatte çağrıldı: sıralı tur; P payını korur
        seen = [p["HatKodu"] for _, m, p in self.server.calls if m == "GetHatOtoKonum_json"]
        self.assertEqual(seen, ["C", "A", "A", "P", "B"])
        write_json_atomic(tpath, {"generated": time.time() - 600, "lines": [["D", 9.0]]})  # bayat
        s.run_once()
        self.assertEqual(self.server.calls[-1][2]["HatKodu"], "C")  # sıralı tur devam
        self.assertEqual(ctx.state.get("line_positions")["targeted"], 2)

    def test_planned_departures_all_lines_once_and_resume(self):
        ctx = make_ctx(self.server, self.data)
        write_json_atomic(os.path.join(ctx.state_dir, "lines.json"), ["A", "B", "C"])
        self.assertIsNone(PlannedDeparturesStream(ctx).run_once())
        ctx = make_ctx(self.server, self.data)  # yeniden başlatma: durum diskten okunur
        s = PlannedDeparturesStream(ctx)
        s.run_once()
        s.run_once()
        self.assertGreater(s.run_once(), 60)  # bitti: yarın 00:30'a kadar bekle
        self.assertGreater(s.run_once(), 60)  # aynı gün tekrar çağrı yok
        seen = [p["HatKodu"] for svc, m, p in self.server.calls if m == "GetPlanlananSeferSaati_json"]
        self.assertEqual(seen, ["A", "B", "C"])
        self.assertEqual(ctx.budget.snapshot()["used_last_hour"], 0)  # limitli bütçeyi kullanmaz

    def test_fleet_writes_latest_snapshot(self):
        ctx = make_ctx(self.server, self.data)
        FleetStream(ctx).run_once()
        latest = read_json(os.path.join(self.data, "state", "fleet_latest.json"), None)
        self.assertTrue(latest["fetched_at_utc"])
        self.assertEqual(latest["payload"], FLEET)

    def test_line_stream_disabled_without_budget(self):
        ctx = make_ctx(self.server, self.data, max_per_hour=60, fleet_interval=60)
        s = LinePositionsStream(ctx)
        self.assertFalse(s.enabled)
        s.run_once()
        self.assertEqual(self.server.count(method="GetHatOtoKonum_json"), 0)

    def test_archive_empty_then_ok(self):
        ctx = make_ctx(self.server, self.data)
        s = ArchiveTasksStream(ctx)
        pending = s.pending_dates()
        self.assertEqual(len(pending), 3)
        self.server.responses["GetIettArsivGorev_json"] = lambda p: []
        self.assertEqual(s.run_once(), ArchiveTasksStream.EMPTY_RETRY)
        self.assertEqual(ctx.state.get(s.name)["empty_tries"][pending[0]], 1)
        self.server.responses["GetIettArsivGorev_json"] = lambda p: [{"SHATKODU": "X"}]
        for _ in range(3):
            s.run_once()
        self.assertEqual(s.pending_dates(), [])
        dates = [p["Tarih"] for _, m, p in self.server.calls if m == "GetIettArsivGorev_json"]
        self.assertEqual(dates, [pending[0]] + pending)

    def test_rest_streams(self):
        ctx = make_ctx(self.server, self.data)
        TrafficIndexStream(ctx).run_once()
        MetroStatusStream(ctx).run_once()
        day = os.listdir(os.path.join(self.data, "raw", "traffic_index"))[0]
        rec = next(read_records(os.path.join(self.data, "raw", "traffic_index", day)))
        self.assertEqual(rec["payload"][0]["TrafficIndex"], 49)
        rec = next(read_records(os.path.join(self.data, "raw", "metro_status", day)))
        self.assertTrue(rec["payload"]["Success"])

    def test_traffic_incidents_only_new_rows(self):
        ctx = make_ctx(self.server, self.data)
        csv1 = "﻿announcement_id,announcement_title\n1,a\n2,b\n"
        self.server.files["/files/uym.csv"] = csv1.encode("utf-8")
        self.server.packages[TrafficIncidentsStream.PACKAGE] = [
            {"id": "r1", "format": "CSV", "url": self.server.url + "/files/uym.csv"}]
        s = TrafficIncidentsStream(ctx)
        s.run_once()
        self.server.files["/files/uym.csv"] = (csv1 + "3,c\n").encode("utf-8")
        s.run_once()
        day = os.listdir(os.path.join(self.data, "raw", "traffic_incidents"))[0]
        recs = list(read_records(os.path.join(self.data, "raw", "traffic_incidents", day)))
        self.assertEqual([[r["announcement_id"] for r in x["payload"]] for x in recs], [["1", "2"], ["3"]])


class EdgeServer(FakeServer):
    """FakeServer + yönlendirmeler (`redirects`: yol -> Location) ve Content-Length'siz dosyalar (`streamed`)."""

    def __init__(self, *a, **kw):
        self.redirects = {}
        self.streamed = {}
        super().__init__(*a, **kw)

    def _handler(self):
        base, srv = super()._handler(), self

        class H(base):
            def do_GET(self):
                path = self.path.partition("?")[0]
                if path in srv.redirects:
                    with srv.lock:
                        srv.calls.append(("rest", path, {}))
                    self.send_response(302)
                    self.send_header("Location", srv.redirects[path])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if path in srv.streamed:
                    with srv.lock:
                        srv.calls.append(("rest", path, {}))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.end_headers()  # HTTP/1.0: gövde bağlantı kapanınca biter
                    self.wfile.write(srv.streamed[path])
                    return
                return super().do_GET()

        return H


# Gerçek CKAN kayıtlarından kaydedilmiş dosya adları (VM, 13 Ekim 2026; data/raw/ckan/<paket>/<gün>/).
REAL_CKAN_NAMES = ["agency.csv", "calendar.csv", "routes.csv", "stop_times.csv", "stops.csv", "trips.csv",
                   "stop_times.zip", "frequencies.csv", "shapes.csv", "iett-hat-guzergahlar-verisi.geojson",
                   "iett-otobus-duraklar..geojson"]


def old_ckan_name(url, rid):
    """Düzeltmeden önceki kural (collector/streams.py, bce4d3f)."""
    import re
    return re.sub(r"[^\w.\-]+", "_", url.rsplit("/", 1)[-1]) or rid


class TestCkanSecurity(ServerTest):
    """CKAN kaydı upstream'dir: dosya adı, URL, yönlendirme ve boyut denetimi (güvenlik taraması S-01/S-03/S-04)."""
    server_cls = EdgeServer

    def setUp(self):
        super().setUp()
        self.data = os.path.join(self.tmp.name, "data")  # dışarı kaçış tmp.name altında kalsın
        os.makedirs(self.data)
        self.pkg = "iett-gtfs-verisi"

    def ckan(self, resources):
        self.server.packages[self.pkg] = resources
        from collector.streams import CkanFilesStream
        ctx = make_ctx(self.server, self.data)
        return ctx, CkanFilesStream(ctx)

    def saved_files(self):
        out = []
        for dirpath, _dirs, files in os.walk(self.tmp.name):
            out += [os.path.relpath(os.path.join(dirpath, f), self.data) for f in files]
        return sorted(f for f in out if not f.startswith(("state", "raw/ckan_files", "logs")))

    def test_resource_id_cannot_escape_download_root(self):
        u = self.server.url
        outside_abs = os.path.join(self.tmp.name, "pwned_abs")
        for p in ("/files/", "/files/x/", "/files/..", "/files/y/", "/files/z/", "/files/stop_times.zip",
                  "/files/" + "a" * 300 + ".csv", "/files/..."):
            self.server.files[p] = p.encode()
        _ctx, s = self.ckan([
            {"id": outside_abs, "url": u + "/files/"},                       # URL '/' ile bitiyor, id mutlak yol
            {"id": "../../../../../pwned_rel", "url": u + "/files/x/"},  # id '../'
            {"id": "r-dots", "url": u + "/files/.."},                       # URL son parçası '..'
            {"id": "r5\x00/../x", "url": u + "/files/y/"},                  # NUL
            {"id": "....", "url": u + "/files/z/"},                         # yalnız noktalar -> içerik özeti
            {"id": "r-long", "url": u + "/files/" + "a" * 300 + ".csv"},    # çok uzun ad
            {"id": "r-3dots", "url": u + "/files/..."},
            {"id": "46dbe388", "url": u + "/files/stop_times.zip"},         # meşru
        ])
        s.run_once()
        self.assertFalse(os.path.exists(outside_abs))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "pwned_rel")))
        files = self.saved_files()
        day_dir = os.path.dirname(next(f for f in files if f.endswith("stop_times.zip")))
        self.assertTrue(day_dir.startswith(os.path.join("raw", "ckan", self.pkg) + os.sep), files)
        self.assertTrue(all(os.path.dirname(f) == day_dir for f in files), files)
        names = sorted(os.path.basename(f) for f in files)
        self.assertEqual(len(names), 8, names)
        self.assertIn("stop_times.zip", names)
        self.assertIn("r-dots", names)
        self.assertIn("r-3dots", names)
        self.assertIn("r5_.._x", names)
        self.assertTrue(any(n.startswith("sha256-") for n in names), names)
        long = [n for n in names if n.startswith("aaa")]
        self.assertEqual((len(long[0]), long[0][-4:]), (120, ".csv"))
        for n in names:
            self.assertRegex(n, r"\A[A-Za-z0-9_-][A-Za-z0-9._-]{0,119}\Z")
        self.assertEqual(os.listdir(os.path.join(self.data, "tmp")), [])  # geçici dosya kalmadı

    def test_real_ckan_names_unchanged(self):
        from collector.http import safe_file_name
        rid = "46dbe388-c8c2-45c4-ac72-c06953de56a2"
        for name in REAL_CKAN_NAMES + ["dosya%20adi.csv", "x.csv?format=csv", "a b(1).zip"]:
            url = f"https://data.ibb.gov.tr/dataset/p/resource/{rid}/download/{name}"
            self.assertEqual(safe_file_name(url.rsplit("/", 1)[-1], rid, digest="0" * 64),
                             old_ckan_name(url, rid), name)
        url = f"https://data.ibb.gov.tr/dataset/p/resource/{rid}/download/"  # ad yoksa kaynak kimliği
        self.assertEqual(safe_file_name("", rid, digest="0" * 64), old_ckan_name(url, rid))
        # uçtan uca: kaydedilen göreli yol eski biçimde
        self.server.files["/files/iett-otobus-duraklar..geojson"] = b"{}"
        ctx, s = self.ckan([{"id": rid, "url": self.server.url + "/files/iett-otobus-duraklar..geojson"}])
        s.run_once()
        day = os.listdir(os.path.join(self.data, "raw", "ckan_files"))[0]
        rec = next(read_records(os.path.join(self.data, "raw", "ckan_files", day)))
        self.assertEqual(rec["payload"][0]["path"],
                         f"raw/ckan/{self.pkg}/{day[:10]}/iett-otobus-duraklar..geojson")

    def test_url_policy(self):
        from collector.http import UnsafeUrl, UrlPolicy
        pol = UrlPolicy(trusted_origins=("http://127.0.0.1:8123/ckan",))
        ok = ["https://data.ibb.gov.tr/dataset/a/resource/b/download/x.csv",
              "https://DATA.ibb.gov.tr./x", "https://data.ibb.gov.tr:443/x", "http://127.0.0.1:8123/files/x"]
        for u in ok:
            self.assertEqual(pol.check(u), u)
        bad = ["http://data.ibb.gov.tr/x", "file:///etc/passwd", "ftp://data.ibb.gov.tr/x",
               "data:text/plain,x", "https://127.0.0.1/x", "https://[::1]/x", "https://10.0.0.5/x",
               "https://169.254.169.254/latest/meta-data/", "https://localhost/x", "https://evil.example/x",
               "https://data.ibb.gov.tr@evil.example/x", "https://evil.example\\@data.ibb.gov.tr/x",
               "https://data.ibb.gov.tr:8443/x", "https://data.ibb.gov.tr/a\x00b", "https://data.ibb.gov.tr/a b",
               "https://2130706433/x", "https://0x7f000001/x", "https://data.ibb.gov.tr.evil.example/x",
               "http://127.0.0.1:8124/x", "http://localhost:8123/x", "https://data.ibb.gov.tr:99999/x", "", None]
        for u in bad:
            with self.assertRaises(UnsafeUrl, msg=repr(u)):
                pol.check(u)
        self.assertEqual(UrlPolicy(("data.ibb.gov.tr", "files.example.org")).check("https://files.example.org/x"),
                         "https://files.example.org/x")
        with self.assertRaises(UnsafeUrl):  # komut satırından eklenen ad da IP/localhost olamaz
            UrlPolicy(("127.0.0.1", "localhost")).check("https://localhost/x")

    def test_unsafe_resource_urls_are_skipped_not_fetched(self):
        u, port = self.server.url, self.server.httpd.server_port
        self.server.files["/files/x"] = b"secret"
        self.server.files["/files/ok.csv"] = b"ok"
        _ctx, s = self.ckan([
            {"id": "f", "url": "file:///etc/passwd"},
            {"id": "l", "url": f"http://localhost:{port}/files/x"},
            {"id": "m", "url": "https://169.254.169.254/latest/meta-data/"},
            {"id": "o", "url": u + "/files/ok.csv"},
        ])
        with self.assertLogs("collector.streams", "ERROR") as logs:
            s.run_once()
        self.assertEqual(len(logs.records), 3)
        self.assertEqual(self.server.count("rest", "/files/x"), 0)
        self.assertEqual([os.path.basename(f) for f in self.saved_files()], ["ok.csv"])

    def test_redirects_checked_on_every_hop(self):
        u, port = self.server.url, self.server.httpd.server_port
        self.server.files["/files/a.csv"] = b"a"
        self.server.redirects.update({
            "/r/same": u + "/files/a.csv",                       # aynı köken: izinli
            "/r/other": f"http://localhost:{port}/files/a.csv",  # başka ana makine
            "/r/file": "file:///etc/passwd",
            "/r/meta": "https://169.254.169.254/latest/meta-data/",
            "/r/h1": u + "/r/h2", "/r/h2": u + "/r/h3", "/r/h3": u + "/r/h4", "/r/h4": u + "/files/a.csv",
            "/r/g1": u + "/r/g2", "/r/g2": u + "/r/g3", "/r/g3": u + "/files/a.csv",
        })
        _ctx, s = self.ckan([{"id": k, "url": u + "/r/" + k} for k in ("same", "other", "file", "meta", "h1", "g1")])
        with self.assertLogs("collector.streams", "ERROR") as logs:
            s.run_once()
        self.assertEqual(len(logs.records), 4)  # other, file, meta ve h1 (4. yönlendirme)
        names = [os.path.basename(f) for f in self.saved_files()]
        self.assertEqual(sorted(names), ["g1", "same"], names)  # g1: 3 yönlendirme, izinli
        self.assertEqual(self.server.count("rest", "/files/a.csv"), 2)  # yalnız same ve g1 ulaştı

    def test_download_size_cap_and_free_space(self):
        from unittest import mock
        from collector import http
        u = self.server.url
        self.server.files["/files/big.csv"] = b"x" * 100
        self.server.streamed["/files/big-stream.csv"] = b"y" * 100  # Content-Length yok
        self.server.files["/files/small.csv"] = b"s" * 5
        _ctx, s = self.ckan([{"id": "b", "url": u + "/files/big.csv"},
                             {"id": "c", "url": u + "/files/big-stream.csv"},
                             {"id": "d", "url": u + "/files/small.csv"}])
        with mock.patch.object(http, "MAX_DOWNLOAD_BYTES", 10), self.assertLogs("collector.streams", "ERROR"):
            s.run_once()
        self.assertEqual([os.path.basename(f) for f in self.saved_files()], ["small.csv"])
        self.assertEqual(os.listdir(os.path.join(self.data, "tmp")), [])
        Free = type("Usage", (), {"free": 10 ** 9})  # 1 GB boş < dosya + MIN_FREE_BYTES
        with mock.patch.object(http.shutil, "disk_usage", return_value=Free()):
            with self.assertRaises(http.InsufficientSpace):
                http.download(u + "/files/small.csv", os.path.join(self.data, "tmp"), policy=s.ctx.url_policy())
        self.assertEqual(os.listdir(os.path.join(self.data, "tmp")), [])

    def test_soap_response_cap_records_error_without_partial_payload(self):
        from unittest import mock
        from collector import http
        from collector.streams import AnnouncementsStream
        ctx = make_ctx(self.server, self.data)
        with mock.patch.object(http, "MAX_RESPONSE_BYTES", 300):
            with self.assertRaises(http.ResponseTooLarge):
                FleetStream(ctx).run_once()
        day = os.listdir(os.path.join(self.data, "raw", "fleet"))[0]
        recs = list(read_records(os.path.join(self.data, "raw", "fleet", day)))
        self.assertEqual(len(recs), 1)
        self.assertFalse(recs[0]["ok"])
        self.assertNotIn("payload", recs[0])
        self.assertIn("ResponseTooLarge", recs[0]["error"])
        self.assertFalse(os.path.exists(os.path.join(self.data, "state", "fleet_latest.json")))
        self.assertIsNone(ctx.budget.snapshot()["blocked_until"])  # limit işareti sayılmaz
        AnnouncementsStream(ctx).run_once()  # diğer akışlar etkilenmez
        FleetStream(ctx).run_once()
        self.assertEqual(read_json(os.path.join(self.data, "state", "fleet_latest.json"), {})["payload"], FLEET)

    def test_capped_read_returns_whole_body(self):
        from collector.http import request
        body = os.urandom(3 * (1 << 20) + 7)  # birden çok 1 MiB parça
        self.server.files["/files/blob"] = body
        self.server.streamed["/files/blob2"] = body
        self.assertEqual(request(self.server.url + "/files/blob"), body)
        self.assertEqual(request(self.server.url + "/files/blob2"), body)

    def test_traffic_incidents_csv_checked_and_capped(self):
        from unittest import mock
        from collector import http
        ctx = make_ctx(self.server, self.data)
        self.server.packages[TrafficIncidentsStream.PACKAGE] = [{"id": "r1", "format": "CSV",
                                                                  "url": "file:///etc/passwd"}]
        with self.assertRaises(http.UnsafeUrl):
            TrafficIncidentsStream(ctx).run_once()
        self.server.files["/files/uym.csv"] = "announcement_id,t\n1,a\r\n2,\"b\r\nc\"\n".encode()
        self.server.packages[TrafficIncidentsStream.PACKAGE] = [{"id": "r1", "format": "CSV",
                                                                  "url": self.server.url + "/files/uym.csv"}]
        with mock.patch.object(http, "MAX_DOWNLOAD_BYTES", 10):
            with self.assertRaises(http.ResponseTooLarge):
                TrafficIncidentsStream(ctx).run_once()
        self.assertEqual(os.listdir(os.path.join(self.data, "tmp")), [])
        TrafficIncidentsStream(ctx).run_once()
        day = os.listdir(os.path.join(self.data, "raw", "traffic_incidents"))[0]
        recs = list(read_records(os.path.join(self.data, "raw", "traffic_incidents", day)))
        self.assertEqual([r["ok"] for r in recs], [False, False, True])
        self.assertTrue(all("payload" not in r for r in recs[:2]))
        self.assertEqual(recs[2]["payload"], [{"announcement_id": "1", "t": "a"},
                                              {"announcement_id": "2", "t": "b\r\nc"}])


class TestStats(unittest.TestCase):
    def test_max_in_window(self):
        self.assertEqual(max_in_window([0, 10, 3599, 3600, 3700]), 3)
        self.assertEqual(max_in_window([]), 0)


def run_collector(server, data_dir, seconds, *extra, until=None):
    """until verilirse: koşul sağlanana kadar (en çok scale(60) sn) beklenir, ardından `seconds` sn daha
    (yavaş ortamda başlatma süresi sabit bir uykuyu aşabilir); verilmezse `seconds` (scale ile) uyunur."""
    cmd = [sys.executable, "-m", "collector", "run", "--data-dir", data_dir,
           "--base-url", server.url + "/iett", "--ckan-url", server.url + "/ckan",
           "--tkm-url", server.url + "/tkm", "--metro-url", server.url + "/metro",
           "--timeout", "5", *extra]
    p = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if until is None:
        time.sleep(scale(seconds))
    else:
        end = time.monotonic() + scale(60)
        while time.monotonic() < end and not until() and p.poll() is None:
            time.sleep(0.05)
        time.sleep(seconds)
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=scale(30))
    return p.returncode, out


class TestEndToEnd(ServerTest):
    def test_run_respects_budget_across_restart_and_shuts_down_cleanly(self):
        args = ("--streams", "fleet,line_positions,announcements,metro_status",
                "--fleet-interval", "0.2", "--max-per-hour", "6")
        code, out = run_collector(self.server, self.data, 1.5, *args,
                                  until=lambda: self.server.count("SeferGerceklesme") >= 6)
        self.assertEqual(code, 0, out)
        self.assertIn("toplayıcı durdu", out)
        first = self.server.count("SeferGerceklesme")
        self.assertEqual(first, 6, out)  # 1 WSDL + 5 filo; asla 6'yı geçmez
        status = read_json(os.path.join(self.data, "status.json"), {})
        self.assertEqual(status["budget"]["used_last_hour"], 6)
        self.assertGreaterEqual(status["streams"]["fleet"]["ok"], 5)
        self.assertGreaterEqual(status["streams"]["fleet"]["skipped_budget"], 1)
        self.assertEqual(status["streams"]["announcements"]["ok"], 1)  # diğer akışlar etkilenmedi

        code, out = run_collector(self.server, self.data, 2, *args)  # yeniden başlat
        self.assertEqual(code, 0, out)
        self.assertEqual(self.server.count("SeferGerceklesme"), first)  # bütçe korundu

        s = summarize(self.data, os.listdir(os.path.join(self.data, "raw", "fleet"))[0][:10])
        self.assertEqual(s["streams"]["fleet"]["records"], 5)
        self.assertEqual(s["streams"]["fleet"]["unique_vehicles"], 2)
        self.assertLessEqual(s["max_calls_in_any_60min"], 6)

    def test_run_stops_on_limit_fault(self):
        self.server.limit_after = 3
        code, out = run_collector(self.server, self.data, 1.5, "--streams", "fleet",
                                  "--fleet-interval", "0.2", "--max-per-hour", "50",
                                  until=lambda: self.server.count("SeferGerceklesme") >= 4)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.server.count("SeferGerceklesme"), 4)  # limit fault'undan sonra durdu
        self.assertIsNotNone(read_json(os.path.join(self.data, "status.json"), {})["budget"]["blocked_until"])


if __name__ == "__main__":
    unittest.main()


class BackoffCapTest(unittest.TestCase):
    def test_fleet_backoff_capped(self):
        from collector.streams import FleetStream, LinePositionsStream
        for cls, cap in ((FleetStream, 120), (LinePositionsStream, 1800)):
            s = cls.__new__(cls)
            s.consecutive_errors = 20
            self.assertEqual(s.error_delay(), cap)
        s = FleetStream.__new__(FleetStream)
        s.consecutive_errors = 1
        self.assertEqual(s.error_delay(), 15)
