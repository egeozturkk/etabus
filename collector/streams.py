"""Toplama akışları. Her akış kendi iş parçacığında, kendi takvimiyle çalışır (bkz. runner.py).

`run_once()` başarıda isteğe bağlı bir sonraki bekleme süresi döndürür; hata fırlatırsa
runner üstel geri çekilme uygular. Bir akışın hatası diğerlerini etkilemez.
"""
import csv
import datetime as dt
import json
import logging
import math
import os
import time
from dataclasses import dataclass, field

from .budget import Budget
from .http import (ALLOWED_DOWNLOAD_HOSTS, ResponseTooLarge, UnsafePath, UnsafeUrl, UrlPolicy, contained_path,
                   download, place, request, safe_file_name)
from .soap import SoapClient
from .state import StreamState, VehicleLineMap, read_json, write_json_atomic
from .storage import RawWriter
from .timeutil import IST, iso_utc, now_utc, seconds_until_local

log = logging.getLogger(__name__)


@dataclass
class Context:
    data_dir: str
    soap: SoapClient
    budget: Budget
    writer: RawWriter
    state: StreamState
    fleet_interval: float = 60
    timeout: float = 60
    ckan_url: str = "https://data.ibb.gov.tr"
    tkm_url: str = "https://api.ibb.gov.tr/tkmservices"
    metro_url: str = "https://api.ibb.gov.tr/MetroIstanbul"
    priority_lines_file: str = "priority_lines.txt"
    priority_share: float = 0.25
    download_hosts: tuple = ALLOWED_DOWNLOAD_HOSTS
    extra: dict = field(default_factory=dict)

    @property
    def state_dir(self) -> str:
        return os.path.join(self.data_dir, "state")

    def url_policy(self) -> UrlPolicy:
        """CKAN'dan gelen URL'ler için: izin listesi + yapılandırılmış CKAN tabanının kökeni."""
        return UrlPolicy(self.download_hosts, trusted_origins=(self.ckan_url,))


class Stream:
    name = "stream"
    budgeted = False
    reserve = 0  # bütçede öncelikli akışlara bırakılacak hak

    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.runs = self.ok = self.errors = self.skipped = 0
        self.consecutive_errors = 0
        self.last_success_utc = None
        self.last_error = None
        self.last_error_utc = None

    # --- takvim ---
    def initial_delay(self) -> float:
        return 0.0

    def next_delay(self) -> float:
        raise NotImplementedError

    max_error_delay = 1800  # sn; üstel geri çekilmenin üst sınırı

    def error_delay(self) -> float:
        return min(15 * 2 ** (self.consecutive_errors - 1), self.max_error_delay)

    # --- iş ---
    def run_once(self) -> float | None:
        raise NotImplementedError

    def store(self, params: dict, fetch, raw_name: str | None = None):
        """fetch() sonucunu (ya da hatasını) ham kayda yaz."""
        from .soap import BudgetUnavailable
        try:
            payload = fetch()
        except BudgetUnavailable:
            raise
        except Exception as e:
            self.ctx.writer.write(raw_name or self.name, params, error=f"{type(e).__name__}: {e}")
            raise
        self.ctx.writer.write(raw_name or self.name, params, payload=payload)
        return payload

    def status(self) -> dict:
        return {
            "runs": self.runs, "ok": self.ok, "errors": self.errors, "skipped_budget": self.skipped,
            "last_success_utc": self.last_success_utc,
            "last_error": self.last_error, "last_error_utc": self.last_error_utc,
        }


class IntervalStream(Stream):
    interval = 60.0

    def next_delay(self) -> float:
        return self.interval


# ---------------------------------------------------------------- SeferGerceklesme

class FleetStream(IntervalStream):
    name = "fleet"
    budgeted = True
    # Ağ kesintisinden sonra 30 dk beklemek filo verisinde boşluk bırakıyordu (23 Ekim: bağlantı dönmüş, toplayıcı
    # yarım saatte bir deniyordu). Kesintide bile dakikalık çekimden seyrek: saatlik bütçeyi zorlamaz.
    max_error_delay = 120

    def __init__(self, ctx):
        super().__init__(ctx)
        self.interval = ctx.fleet_interval

    def run_once(self):
        payload = self.store({}, lambda: self.ctx.soap.call("SeferGerceklesme", "GetFiloAracKonum_json"))
        if isinstance(payload, list):
            # Canlı tahmin süreci (live/) büyük günlük dosyayı baştan okumasın diye son anlık görüntü.
            write_json_atomic(os.path.join(self.ctx.state_dir, "fleet_latest.json"),
                              {"fetched_at_utc": iso_utc(now_utc()), "payload": payload}, indent=None)


TARGET_MAX_AGE = 300  # sn; hedef listesi bundan eskiyse sıralı tura dönülür (yayıncı durmuş olabilir)
TARGET_REPEAT = 3600  # sn; aynı hat bundan sık çağrılmaz (kanıt 3 saat geçerli, araçlar hat değiştirmiyor)


class LinePositionsStream(IntervalStream):
    """Hatları sırayla döner; kalan bütçeyi eşit aralıkla kullanır.

    Çağrıların `priority_share` kadarı öncelikli hatlara (priority_lines.txt) gider. Kalanı, canlı yayıncının
    yazdığı hedef listesinden (state/line_targets.json: etiketsiz araçların aday hatları, en çok kayıp önce)
    son TARGET_REPEAT içinde çağrılmamış ilk hatta; liste yoksa ya da bayatsa tüm hatları sırayla dolaşır.
    Paylaştırma deterministik bir biriktiriciyle yapılır (0.25 → N,N,N,Ö,...). Toplam çağrı sayısı ve bütçe
    hedeflemeden etkilenmez; sadece hangi hattın çağrılacağı değişir.
    """
    name = "line_positions"
    budgeted = True
    reserve = 2

    def __init__(self, ctx):
        super().__init__(ctx)
        fleet_per_hour = math.ceil(3600 / ctx.fleet_interval)
        left = ctx.budget.max_per_hour - fleet_per_hour - self.reserve
        self.enabled = left > 0
        self.interval = 3600 / left if self.enabled else 3600
        self.vmap = VehicleLineMap(os.path.join(ctx.state_dir, "vehicle_line_map.json"))

    def initial_delay(self):
        return min(self.interval, 30)  # filo ilk çağrıyı yapsın

    def _lines(self) -> list[str]:
        return sorted(set(read_json(os.path.join(self.ctx.state_dir, "lines.json"), [])))

    def _priority(self) -> list[str]:
        try:
            with open(self.ctx.priority_lines_file, encoding="utf-8") as f:
                return [l.strip() for l in f if l.strip() and not l.startswith("#")]
        except FileNotFoundError:
            return []

    def _target(self, known: set, called: dict, now: float) -> str | None:
        t = read_json(os.path.join(self.ctx.state_dir, "line_targets.json"), None)
        if not t or now - t.get("generated", 0) > TARGET_MAX_AGE:
            return None
        for line, _score in t.get("lines", []):
            if (not known or line in known) and now - called.get(line, 0) >= TARGET_REPEAT:
                return line
        return None

    def next_line(self) -> str | None:
        lines, prio = self._lines(), self._priority()
        if not lines and not prio:
            return None
        st = self.ctx.state.get(self.name)
        i, pi = st.get("index", 0), st.get("priority_index", 0)
        now = time.time()
        called = {k: v for k, v in st.get("called", {}).items() if now - v < TARGET_REPEAT}
        acc = st.get("priority_acc", 0.0) + (self.ctx.priority_share if prio else 0.0)
        if prio and (not lines or acc >= 1.0 - 1e-9):
            line = prio[pi % len(prio)]
            upd = {"priority_index": pi + 1, "priority_acc": max(0.0, acc - 1.0)}
        else:
            line = self._target(set(lines), called, now)
            upd = {"priority_acc": acc, "targeted": st.get("targeted", 0) + (line is not None)}
            if line is None:
                line = lines[i % len(lines)]
                upd["index"] = (i + 1) % len(lines)
        called[line] = now
        self.ctx.state.update(self.name, called=called, **upd)
        return line

    def run_once(self):
        if not self.enabled:
            return 3600
        line = self.next_line()
        if line is None:
            log.info("hat listesi henüz yok; hat bazlı konum bekliyor")
            return 60
        payload = self.store({"HatKodu": line}, lambda: self.ctx.soap.call(
            "SeferGerceklesme", "GetHatOtoKonum_json", line, reserve=self.reserve))
        self.vmap.update(payload, iso_utc())


# ---------------------------------------------------------------- günlük SOAP işleri

class DailyStream(Stream):
    """Günde bir, İstanbul saatiyle `at` anında; bugün henüz yapılmadıysa açılışta hemen."""
    at = (5, 0)

    def today_key(self) -> str:
        return now_utc().astimezone(IST).strftime("%Y-%m-%d")

    def done_today(self) -> bool:
        return self.ctx.state.get(self.name).get("done") == self.today_key()

    def initial_delay(self):
        return 0.0 if not self.done_today() else seconds_until_local(*self.at)

    def next_delay(self):
        return seconds_until_local(*self.at)

    def mark_done(self):
        self.ctx.state.update(self.name, done=self.today_key())


# İBB, yurt dışındaki bir sunucunun bağlantılarını her gün 01:00–09:00 ve 18:00–20:00 (İstanbul) arasında TCP
# düzeyinde engelliyor (25 Ekim teşhisi: aynı anda Türkiye IP'sinden erişim var). Günlük işler engel bitince.
AFTER_BLOCK = (9, 10)


class LinesStream(DailyStream):
    name = "lines"
    at = (9, 20)

    def run_once(self):
        payload = self.store({"HatKodu": ""},
                             lambda: self.ctx.soap.call("HatDurakGuzergah", "GetHat_json", ""))
        codes = [r.get("SHATKODU") for r in payload if isinstance(r, dict) and r.get("SHATKODU")] \
            if isinstance(payload, list) else []
        if codes:
            write_json_atomic(os.path.join(self.ctx.state_dir, "lines.json"), sorted(set(codes)))
        self.mark_done()


class StopsStream(DailyStream):
    name = "stops"
    at = (9, 25)

    def run_once(self):
        self.store({"DurakKodu": ""},
                   lambda: self.ctx.soap.call("HatDurakGuzergah", "GetDurak_json", ""))
        self.mark_done()


class ArchiveTasksStream(DailyStream):
    """Dünün görev arşivi (AFTER_BLOCK; arşiv 04:30'dan sonra hazır). Boş dönerse 3 saat sonra tekrar. Kesintide son
    3 günü telafi eder."""
    name = "archive_tasks"
    at = AFTER_BLOCK
    LOOKBACK = 3
    MAX_EMPTY_TRIES = 4
    EMPTY_RETRY = 3 * 3600

    def pending_dates(self) -> list[str]:
        st = self.ctx.state.get(self.name)
        done = set(st.get("done_dates", []))
        today = now_utc().astimezone(IST).date()
        # Saat `at`'tan önce dünün arşivi istenmez (04:30'dan önce hazır olmayabilir; 09:00'a kadar erişim yok).
        local = now_utc().astimezone(IST)
        first = 1 if (local.hour, local.minute) >= self.at else 2
        dates = [(today - dt.timedelta(days=k)).strftime("%Y%m%d")
                 for k in range(first, first + self.LOOKBACK)]
        empty = st.get("empty_tries", {})
        return [d for d in reversed(dates) if d not in done and empty.get(d, 0) < self.MAX_EMPTY_TRIES]

    def initial_delay(self):
        return 0.0 if self.pending_dates() else seconds_until_local(*self.at)

    def run_once(self):
        pending = self.pending_dates()
        if not pending:
            return seconds_until_local(*self.at)
        date = pending[0]
        payload = self.store({"Tarih": date},
                             lambda: self.ctx.soap.call("ibb360", "GetIettArsivGorev_json", date))
        st = self.ctx.state.get(self.name)
        if isinstance(payload, list) and payload:
            done = sorted(set(st.get("done_dates", [])) | {date})[-30:]
            self.ctx.state.update(self.name, done_dates=done)
            log.info("görev arşivi %s: %d kayıt", date, len(payload))
            return 60 if len(pending) > 1 else seconds_until_local(*self.at)
        empty = st.get("empty_tries", {})
        empty[date] = empty.get(date, 0) + 1
        self.ctx.state.update(self.name, empty_tries=empty)
        log.warning("görev arşivi %s boş döndü (%d. deneme); 3 saat sonra tekrar", date, empty[date])
        return self.EMPTY_RETRY


class PlannedDeparturesStream(Stream):
    """Bütün hatların planlı ana durak kalkışları (PlanlananSeferSaati), günde bir.

    Gece 00:30'dan itibaren hatlar `SPACING` sn arayla tek tek çekilir (~783 hat ≈ 5,5 saat);
    yeniden başlatmada kaldığı hattan devam eder. Bu servis saatlik limitli servise dahil değil,
    ama belgelenmemiş limitler için yavaş gidilir.
    """
    name = "planned_departures"
    at = (0, 30)
    SPACING = 25.0

    def _today(self) -> str:
        return now_utc().astimezone(IST).strftime("%Y-%m-%d")

    def _lines(self) -> list[str]:
        return sorted(set(read_json(os.path.join(self.ctx.state_dir, "lines.json"), [])))

    def initial_delay(self):
        st = self.ctx.state.get(self.name)
        return seconds_until_local(*self.at) if st.get("done") == self._today() else 30.0

    def next_delay(self):
        return self.SPACING

    def run_once(self):
        lines = self._lines()
        if not lines:
            log.info("hat listesi henüz yok; planlı kalkışlar bekliyor")
            return 300
        st = self.ctx.state.get(self.name)
        today = self._today()
        if st.get("done") == today:
            return seconds_until_local(*self.at)
        i = st.get("index", 0) if st.get("day") == today else 0
        if i >= len(lines):
            self.ctx.state.update(self.name, done=today, day=today, index=0)
            log.info("planlı kalkışlar: %d hat tamamlandı", len(lines))
            return seconds_until_local(*self.at)
        line = lines[i]
        self.store({"HatKodu": line},
                   lambda: self.ctx.soap.call("PlanlananSeferSaati", "GetPlanlananSeferSaati_json", line))
        self.ctx.state.update(self.name, day=today, index=i + 1)
        return None


class AnnouncementsStream(IntervalStream):
    name = "announcements"
    interval = 600

    def run_once(self):
        self.store({}, lambda: self.ctx.soap.call("Duyurular", "GetDuyurular_json"))


# ---------------------------------------------------------------- diğer İBB servisleri (REST)

def _json_or_text(data: bytes):
    text = data.decode("utf-8-sig", "replace")
    try:
        return json.loads(text)
    except ValueError:
        return text


class TrafficIndexStream(IntervalStream):
    """Şehir geneli trafik indeksi; tek istek son günü 5 dk adımlarla verir."""
    name = "traffic_index"
    interval = 3600

    def run_once(self):
        url = f"{self.ctx.tkm_url}/api/TrafficData/v1/TrafficIndexHistory/1/5M"
        self.store({"day": 1, "period": "5M"},
                   lambda: _json_or_text(request(url, timeout=self.ctx.timeout)))


class MetroStatusStream(IntervalStream):
    name = "metro_status"
    interval = 600

    def run_once(self):
        url = f"{self.ctx.metro_url}/api/MetroMobile/V2/GetServiceStatuses"
        self.store({}, lambda: _json_or_text(request(url, timeout=self.ctx.timeout)))


# ---------------------------------------------------------------- Açık Veri Portalı (CKAN)

def ckan_package(ctx: Context, package: str) -> dict:
    url = f"{ctx.ckan_url}/api/3/action/package_show?id={package}"
    d = json.loads(request(url, timeout=ctx.timeout, policy=ctx.url_policy()))
    if not d.get("success"):
        raise RuntimeError(f"CKAN package_show başarısız: {package}")
    return d["result"]


class TrafficIncidentsStream(DailyStream):
    """UYM trafik duyuruları (2013'ten beri, günlük güncellenen CSV). Sadece yeni satırlar saklanır."""
    name = "traffic_incidents"
    at = (6, 0)
    PACKAGE = "ulasim-yonetim-merkezi-trafik-duyurulari-verisi"

    def run_once(self):
        def fetch():
            res = ckan_package(self.ctx, self.PACKAGE)["resources"]
            url = next(r["url"] for r in res if (r.get("format") or "").upper() == "CSV")
            # Diske akışla (boyut sınırı + boş alan denetimi), sonra satır satır okunur.
            tmp, _sha, _size = download(url, os.path.join(self.ctx.data_dir, "tmp"),
                                        timeout=max(self.ctx.timeout, 600), policy=self.ctx.url_policy())
            last = self.ctx.state.get(self.name).get("last_id", -1)
            rows = []
            try:
                # newline="\n": satır bölme eski io.StringIO(metin) ile aynı (\r çevrilmez).
                with open(tmp, encoding="utf-8-sig", errors="replace", newline="\n") as f:
                    for row in csv.DictReader(f):
                        try:
                            rid = int(row.get("announcement_id") or -1)
                        except ValueError:
                            continue
                        if rid > last:
                            rows.append(row)
            finally:
                os.unlink(tmp)
            return rows
        rows = self.store({"package": self.PACKAGE, "only_new": True}, fetch)
        if rows:
            self.ctx.state.update(self.name, last_id=max(int(r["announcement_id"]) for r in rows))
        log.info("trafik duyuruları: %d yeni satır", len(rows))
        self.mark_done()


class CkanFilesStream(Stream):
    """GTFS ve İETT GeoJSON dosyaları: haftada bir indir, içerik hash'i değişmediyse saklama."""
    name = "ckan_files"
    PERIOD = 7 * 24 * 3600
    PACKAGES = ["iett-gtfs-verisi", "public-transport-gtfs-data",
                "iett-hat-guzergahlari", "iett-otobus-duraklari-verisi"]

    def _due_in(self) -> float:
        last = self.ctx.state.get(self.name).get("last_run_epoch", 0)
        return max(0.0, last + self.PERIOD - time.time())

    def initial_delay(self):
        return self._due_in()

    def next_delay(self):
        return self._due_in()

    def run_once(self):
        hashes = self.ctx.state.get(self.name).get("hashes", {})
        tmp_dir = os.path.join(self.ctx.data_dir, "tmp")
        root = os.path.join(self.ctx.data_dir, "raw", "ckan")
        day = now_utc().astimezone(IST).strftime("%Y-%m-%d")
        policy = self.ctx.url_policy()
        saved = []
        for pkg in self.PACKAGES:
            meta = ckan_package(self.ctx, pkg)
            for r in meta.get("resources", []):
                rid, url = r.get("id"), r.get("url")
                if not rid or not url:
                    continue
                # Kaynak kaydı upstream'den gelir: URL ve dosya adı denetlenir; uymayan kayıt atlanır, diğerleri sürer.
                if not isinstance(rid, str) or not isinstance(url, str):
                    log.error("CKAN kaynağı atlandı (%s): id/url metin değil", pkg)
                    continue
                try:
                    tmp, sha, size = download(url, tmp_dir, timeout=max(self.ctx.timeout, 1800), policy=policy)
                except (UnsafeUrl, ResponseTooLarge) as e:
                    log.error("CKAN kaynağı atlandı (%s, %r): %s", pkg, rid[:100], e)
                    continue
                if hashes.get(rid) == sha:
                    os.unlink(tmp)
                    continue
                fname = safe_file_name(url.rsplit("/", 1)[-1], rid, digest=sha)
                try:
                    os.makedirs(os.path.join(root, pkg, day), exist_ok=True)
                    dest = contained_path(root, pkg, day, fname)
                except UnsafePath as e:
                    os.unlink(tmp)
                    log.error("CKAN kaynağı atlandı (%s, %r): %s", pkg, rid[:100], e)
                    continue
                place(tmp, dest)
                hashes[rid] = sha
                saved.append({"package": pkg, "resource_id": rid, "name": r.get("name"),
                              "last_modified": r.get("last_modified"), "sha256": sha,
                              "size": size, "path": os.path.relpath(dest, self.ctx.data_dir)})
                self.ctx.state.update(self.name, hashes=hashes)
        self.ctx.writer.write(self.name, {"packages": self.PACKAGES}, payload=saved)
        self.ctx.state.update(self.name, last_run_epoch=time.time())
        log.info("CKAN dosyaları: %d yeni/değişmiş dosya", len(saved))


ALL_STREAMS = [FleetStream, LinePositionsStream, ArchiveTasksStream, LinesStream, StopsStream,
               PlannedDeparturesStream,
               AnnouncementsStream, TrafficIndexStream, MetroStatusStream,
               TrafficIncidentsStream, CkanFilesStream]
DAILY_STREAMS = [ArchiveTasksStream, LinesStream, StopsStream, TrafficIncidentsStream, CkanFilesStream]
