"""Gece işi ürünlerinin yaş izlemesi (canlı servis sağlığı).

Gece işi (scripts/vm/nightly.py) segment tablosunu ve kaçırtma düzeltmesini her gün, priors'ı ve LightGBM modelini
haftada bir yeniler; bir adım düşerse (31 Ekim – 4 Kasım: OOM) servis bayat tabloyla sessizce çalışmaya devam
ediyordu. Servis tabloyu, asym'i ve LightGBM'i yalnızca açılışta yükler: bunların yaşı yüklenen sürümün mtime'ından
(tahminleri üreten sürüm), priors'ın yaşı diskteki dosyadan (tabloya gömülü, serviste ayrıca yüklenmiyor) ölçülür.
Diskteki dosya yüklenenden yeniyse `reload_pending` (gece işi yeniledi ama servis yeniden başlatılmadı).

Çıktı: data/state/live_status.json (dakikada bir, atomik) ve HTTP /status.json (aynı içerik); bayat/eksik ürün
için `live` günlüğüne WARNING (açılışta, durum değişince ve sürdükçe 10 dk'da bir), düzelince INFO.

Canlı yayının bayatlığı (son filo görüntüsünün yaşı, `feed_state`): HTTP işleyicisi (live.serve.Feed) istek anında
bayat yayını bırakır; burada `feed` nesnesi, uyarı satırı ve WARNING (geçişte ve sürdükçe saatte bir), düzelince INFO.

Ana döngü (`loop` nesnesi): görüntü işleme hataları (toplam, art arda, son hata) ve periyodik motor durumu kaydı;
art arda LOOP_ERROR_WARN+ hata ve başarısız son kayıt uyarı satırına girer.

Planlı tarife (`schedule`, `schedule_valid_until`): --gtfs-trips zip'inin calendar.txt'indeki en geç end_date; kalan
gün SCHEDULE_WARN_DAYS'ten azsa, geçtiyse ya da dosya yok/okunamıyorsa uyarı. Zip yalnız dosya değişince okunur.

Filo kayıtları (`ingest` nesnesi): motorun atladığı bozuk filo kayıtları (toplam ve son görüntü); son görüntüde payı
SKIP_WARN_SHARE'i ve sayısı SKIP_WARN_MIN'i aşarsa uyarı satırı (şema değişikliği belirtisi; günlük satırını motor yazar);
görüntü bayatlık eşiğinden eskiyse uyarı kalkar, sayaçlar kalır.
"""
import csv
import io
import json
import logging
import os
import threading
import time
import zipfile
from datetime import datetime

from matching.fleet import IST

log = logging.getLogger("live")

HOUR, DAY = 3600, 86400
# Beklenen yenilenme süresi aşılınca "stale". Gece işi 09:40 ve 11:15 (İstanbul) çalışır: günlük ürünler normalde en
# fazla ~26 saatlik olur; haftalık ürünler mtime > 7 gün olunca yeniden eğitilir.
THRESHOLDS = {"segment_table": 36 * HOUR, "asym": 36 * HOUR, "priors": 9 * DAY, "gbm": 9 * DAY}
LABELS = {"segment_table": "segment tablosu", "asym": "kaçırtma düzeltmesi (asym)", "priors": "priors",
          "gbm": "LightGBM modeli"}
LOADED = ("segment_table", "asym", "gbm")  # açılışta belleğe alınanlar; priors yalnızca disk yaşıyla
STATUS_EVERY = 60  # sn; durum dosyası ve /status.json
WARN_REPEAT = 600  # sn; bayatlık sürerken WARNING tekrarı
CLOCK_SKEW = 300  # sn; dosya zamanı bundan fazla gelecekteyse "clock_skew" (azı taze, yaş 0)
RESTART_HINT = "servis yeniden başlatılmamış → sudo systemctl restart istmap-live"
NIGHTLY_HINT = "gece işini kontrol edin (journalctl -u istmap-nightly)"
# Canlı yayın: son filo görüntüsü bundan eskiyse bayat (normal aralık 60 sn, p95 61, en uzun boşluk 184 sn;
# İBB engel pencereleri saatlerce). 0: koruma kapalı.
FEED_STALE_AFTER = 300  # sn
FEED_WARN_REPEAT = HOUR  # sn; engel pencereleri saatlerce sürer, 10 dk'lık tekrar tablo uyarılarını gömerdi
FEED_STALE = ("stale", "clock_skew")  # yayının bırakıldığı durumlar
# Ana döngü: bir görüntünün işlenmesi hata verirse döngü sürer (live.serve._serve); art arda bu kadar hata uyarıya
# girer. Hatalar sürdükçe yayın güncellenmez, bayat yayın koruması 5 dk sonra yayını bırakır.
LOOP_ERROR_WARN = 3
# Planlı tarife (--gtfs-trips, gtfsprep.planned): gece işi her gün 30 günlük takvimle yeniden üretir; calendar.txt'teki
# en geç end_date'e bundan az gün kalınca (ya da geçince) uyarı. Gece işi durursa tarife sessizce biter.
SCHEDULE_WARN_DAYS = 7
SCHEDULE_WARN_REPEAT = HOUR  # sn; uyarı sürerken WARNING tekrarı
# sn; diskteki tarife bellektekinden bu kadar uzun süre yeniyse (gece işi yeniledi, servis yeniden başlatılmadı) uyarı.
# Gece işi tarifeyi üretip servisi hemen yeniden başlatıyor; arada geçen süre normalde dakikalar.
SCHEDULE_RELOAD_GRACE = 2 * HOUR
# Filo görüntüsünde atlanan bozuk kayıt (live.engine.ingest: Saat 24+, koordinat sayı değil, KapiNo yok…). Görüntü
# ~6900 kayıt (13 Ekim: 131 görüntünün hepsi 6922 kayıt, hiç bozuk yok); tek tük bozuk kayıt normal sayılır. Son
# görüntüde atlananlar hem payda SKIP_WARN_SHARE'e hem sayıda SKIP_WARN_MIN'e ulaşınca uyarı: şema/biçim değişikliği
# hepsini (%100), tek garajın bozulması ~%3'ünü (≈30 garaj, ~230 araç) atlatır; %1 (~70 kayıt) ikisini de yakalar,
# tek tük (onlarca kayda kadar, < %0,5) uyarı vermez. Alt sayı küçük görüntülerde (test, tekrar oynatma) gürültüyü keser.
SKIP_WARN_SHARE = 0.01
SKIP_WARN_MIN = 10
# sn; uyarı yalnız son ayrıştırılan görüntü bundan yeniyse (sayaçlar korunur). Yayın bayatlığıyla aynı sınır (Monitor'ün
# stale_after'ı; koruma kapalıysa bu): akış durunca bayat yayın uyarısı devralır, eski görüntünün uyarısı asılı kalmaz.
# Yaş yayındaki görüntüye değil ayrıştırılana göre: ayrıştırma başarılıyken adım/yayın düşebilir.
SKIP_WARN_FRESH = FEED_STALE_AFTER


def file_mtime(path):
    """Dosyanın mtime'ı (UTC epoch); yol boşsa ya da dosya yoksa None."""
    if not path:
        return None
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def loaded_mtime(before, after):
    """Yüklemeden önce ve sonra alınan mtime'lardan yüklenen sürümünki. Farklıysa (yükleme sırasında yenilendi)
    eskisi: en kötü gereksiz reload_pending. Biri alınamadıysa diğeri (yüklenmiş ürün `missing` görünmesin)."""
    if before is None or after is None:
        return after if before is None else before
    return min(before, after)


def load_with_mtime(path, loader):
    """loader(path) → (nesne, yüklenen sürümün mtime'ı | None)."""
    before = file_mtime(path)
    obj = loader(path)
    return obj, loaded_mtime(before, file_mtime(path))


def ist(t):
    return datetime.fromtimestamp(t, IST).isoformat(timespec="seconds") if t is not None else None


def fmt_age(s):
    s = max(0, int(s))
    if s < HOUR:
        return f"{s // 60} dk"
    if s < 2 * DAY:
        return f"{s // HOUR} saat"
    return f"{s // DAY} gün {s % DAY // HOUR} saat"


def assess(name, path, loaded_mtime, disk_mtime, now):
    """Tek ürünün durumu (saf: dosya sistemine bakmaz). path boş: servis bu ürünü kullanmıyor (not_used).
    loaded_mtime: açılışta yüklenen dosyanın mtime'ı (yüklenemediyse None); priors için yok sayılır."""
    thr = THRESHOLDS[name]
    loaded = name in LOADED
    if not loaded:
        loaded_mtime = None
    ref = loaded_mtime if loaded else disk_mtime
    pending = bool(loaded and path and disk_mtime is not None and (loaded_mtime is None or disk_mtime > loaded_mtime))
    r = {"name": name, "label": LABELS[name], "path": path or None, "status": None, "age_s": None,
         "threshold_s": thr, "age_basis": "loaded" if loaded else "disk",
         "loaded_mtime": int(loaded_mtime) if loaded_mtime is not None else None, "loaded_mtime_ist": ist(loaded_mtime),
         "disk_mtime": int(disk_mtime) if disk_mtime is not None else None, "disk_mtime_ist": ist(disk_mtime),
         "reload_pending": pending, "message": None}
    label = LABELS[name]
    if not path:
        r["status"], r["reload_pending"] = "not_used", False
        return r
    if ref is None:
        r["status"] = "missing"
        if pending:
            r["message"] = f"{label} yüklenmedi (açılışta dosya yoktu: {path}); diskte şimdi var, {RESTART_HINT}"
        else:
            r["message"] = f"{label} dosyası yok: {path}" + (" (servis onsuz çalışıyor)" if loaded else "")
        return r
    age = now - ref
    if -age > CLOCK_SKEW:  # dosya zamanı gelecekte: yaşı ölçülemez, eşiği aşana dek uyarısız kalmasın
        r["status"], r["age_s"] = "clock_skew", int(age)
        r["message"] = (f"{label}: dosya zamanı gelecekte ({ist(ref)}, {fmt_age(-age)} ileride), saat tutarsızlığı; "
                        f"yaşı ölçülemiyor, sunucu saatini (timedatectl) ve gece işini kontrol edin")
        return r
    r["age_s"] = max(0, int(age))
    if age <= thr:
        r["status"] = "fresh"
        return r
    r["status"] = "stale"
    lim = f"eşik {fmt_age(thr)}"
    if not loaded:
        r["message"] = f"{label} bayat: dosya {fmt_age(age)} önce yazılmış ({lim}); {NIGHTLY_HINT}"
    elif pending:
        r["message"] = (f"{label} bayat: yüklü sürüm {fmt_age(age)} önce yazılmış ({lim}); diskte daha yeni sürüm var "
                        f"({fmt_age(now - disk_mtime)} önce), {RESTART_HINT}")
    else:
        r["message"] = (f"{label} bayat: yüklü sürüm {fmt_age(age)} önce yazılmış ({lim}); diskte de yenisi yok, "
                        f"{NIGHTLY_HINT}")
    return r


def table_ages(products, now):
    """products: ürün adı → (yol | None, yüklenme anındaki mtime | None). → THRESHOLDS sırasıyla durum listesi."""
    res = []
    for name in THRESHOLDS:
        path, loaded_mtime = products.get(name, (None, None))
        res.append(assess(name, path, loaded_mtime, file_mtime(path), now))
    return res


def serve_products(a, loaded):
    """live serve ayarlarından izlenecek ürünler. loaded: ad → açılışta yüklenen dosyanın mtime'ı.
    Boş yol (ör. --asym=) ürünün kullanılmadığı anlamına gelir. priors.pkl tabloya gömülü: tablo dosyadan
    yüklenmiyorsa (--train-passings) izlenmez."""
    priors = getattr(a, "priors", None)
    if priors is None:
        priors = os.path.join(a.data, "derived", "priors.pkl")
    return {"segment_table": (a.table or None, loaded.get("segment_table")),
            "asym": (a.asym or None, loaded.get("asym")),
            "priors": ((priors or None) if a.table else None, None),
            "gbm": (a.gbm or None, loaded.get("gbm"))}


def feed_state(last_snapshot, now, threshold=FEED_STALE_AFTER, replay=False):
    """Canlı yayının durumu (saf). last_snapshot: yayındaki filo görüntüsünün zamanı (epoch | None), now: duvar saati.
    not_used: koruma kapalı (eşik ≤ 0) ya da tekrar oynatma (görüntü zamanı duvar saati değil); waiting: henüz görüntü
    yok; fresh: yaş ≤ eşik; stale: yaş > eşik; clock_skew: görüntü zamanı CLOCK_SKEW'den fazla gelecekte (yaş
    ölçülemez, yayın bayat sayılır; azı taze, yaş 0)."""
    r = {"status": None, "last_snapshot": int(last_snapshot) if last_snapshot is not None else None,
         "age_s": None, "threshold_s": int(threshold)}
    if replay or threshold <= 0:
        r["status"] = "not_used"
    elif last_snapshot is None:
        r["status"] = "waiting"
    else:
        age = now - last_snapshot
        if -age > CLOCK_SKEW:
            r["status"], r["age_s"] = "clock_skew", int(age)
        else:
            r["status"], r["age_s"] = "fresh" if age <= threshold else "stale", max(0, int(age))
    return r


def feed_message(st):
    """feed_state çıktısından uyarı satırı (bayat değilse None)."""
    last, thr = st["last_snapshot"], st["threshold_s"]
    if st["status"] == "stale":
        return (f"canlı yayın bayat: son filo görüntüsü {fmt_age(st['age_s'])} önce ({ist(last)}; eşik "
                f"{fmt_age(thr)}); /tripupdates.pb boş, /arrivals.json durak listesi boş yayınlanıyor (tarifeye "
                f"dönüş). İBB engel penceresi (01–09, 18–20) olabilir; toplayıcıyı kontrol edin (data/status.json)")
    if st["status"] == "clock_skew":
        return (f"canlı yayın: son filo görüntüsünün zamanı gelecekte ({ist(last)}, {fmt_age(-st['age_s'])} ileride), "
                f"saat tutarsızlığı; yaşı ölçülemiyor, yayın bayat sayılıyor, sunucu saatini (timedatectl) kontrol edin")
    return None


def calendar_end_rows(rows):
    """calendar.txt satırlarından (sözlük) en geç end_date (date | None); bozuk satır atlanır."""
    ends = []
    for r in rows:
        try:
            ends.append(datetime.strptime(str(r.get("end_date") or "").strip(), "%Y%m%d").date())
        except (ValueError, AttributeError, TypeError):
            pass
    return max(ends) if ends else None


def calendar_end(path):
    """GTFS zip'indeki calendar.txt'in en geç end_date'i (date). Okunamazsa ya da geçerli tarih yoksa istisna."""
    with zipfile.ZipFile(path) as z, z.open("calendar.txt") as f:
        end = calendar_end_rows(csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")))
    if end is None:
        raise ValueError("calendar.txt'te geçerli end_date yok")
    return end


def schedule_end(schedule):
    """Bellekteki live.trips.Schedule takviminin (servis → calendar.txt satırı) en geç end_date'i; okunamazsa None."""
    try:
        return calendar_end_rows(schedule.calendar.values())
    except Exception:
        return None


def days_left(end, now):
    """end_date dahil: bugün biten tarife 0 gün."""
    return (end - datetime.fromtimestamp(now, IST).date()).days


def assess_schedule(path, end, error, now, warn_days=SCHEDULE_WARN_DAYS, loaded=None, disk_mtime=None,
                    grace=SCHEDULE_RELOAD_GRACE):
    """Planlı tarifenin durumu (saf).
    end/error: diskteki dosyanın en geç end_date'i (date | None) ve okuma hatası (dosya yoksa "missing").
    loaded: (açılışta belleğe alınan takvimin en geç end_date'i, o anki dosya mtime'ı) ya da None. Verilmişse durum
    servisin kullandığı takvime göre (basis "loaded"; `valid_until` bellekteki), disk ayrı alanlarda; disk bellektekinden
    yeniyse reload_pending, grace sn'den uzun sürerse uyarı. Verilmemişse durum diskteki dosyaya göre (basis "disk").
    Durumlar: not_used (yol boş), missing, error, fresh, expiring (kalan gün < warn_days), expired."""
    disk_status = "missing" if error == "missing" else "error" if error else "fresh" if end else None
    r = {"path": path or None, "basis": "loaded" if loaded else "disk", "status": None, "valid_until": None,
         "days_left": None, "threshold_days": warn_days, "loaded_mtime": None, "loaded_mtime_ist": None,
         "disk_status": disk_status, "disk_valid_until": end.isoformat() if end else None,
         "disk_mtime": int(disk_mtime) if disk_mtime is not None else None, "disk_mtime_ist": ist(disk_mtime),
         "disk_error": error if error and error != "missing" else None, "reload_pending": False, "message": None}
    if not path:
        r.update(status="not_used", basis=None, disk_status=None)
        return r
    if loaded:
        cur, lm = loaded
        r["loaded_mtime"], r["loaded_mtime_ist"] = (int(lm), ist(lm)) if lm is not None else (None, None)
        r["reload_pending"] = bool(disk_mtime is not None and lm is not None and disk_mtime > lm)
        which = "yüklü planlı tarife"
    else:
        if error == "missing":
            r["status"], r["message"] = "missing", f"planlı tarife dosyası yok: {path}; {NIGHTLY_HINT}"
            return r
        if error:
            r["status"], r["message"] = "error", f"planlı tarife okunamadı ({path}): {error}"
            return r
        cur, which = end, "planlı tarife"
    left = days_left(cur, now)
    r["valid_until"], r["days_left"] = cur.isoformat(), left
    newer = loaded and r["reload_pending"] and end is not None and end > cur
    hint = (f"diskte {end.isoformat()}'e kadar geçerli yeni sürüm var, {RESTART_HINT}" if newer else NIGHTLY_HINT)
    if left < 0:
        r["status"] = "expired"
        r["message"] = (f"{which} bitti: calendar.txt end_date {cur.isoformat()} ({-left} gün önce); MOTIS ve sefer "
                        f"eşleştirme bu tarihten sonrasında sefer bulamaz; {hint}")
    elif left < warn_days:
        r["status"] = "expiring"
        r["message"] = (f"{which} {left} gün sonra bitiyor (calendar.txt end_date {cur.isoformat()}, eşik {warn_days} "
                        f"gün): gece işi tarifeyi yenilemiyor olabilir; {hint}")
    else:
        r["status"] = "fresh"
    if loaded and r["message"] is None:
        if error == "missing":
            r["message"] = (f"planlı tarife dosyası diskte yok: {path}; servis açılıştaki sürümle çalışıyor "
                            f"({cur.isoformat()}'e kadar), yeniden başlatmada açılamaz; {NIGHTLY_HINT}")
        elif error:
            r["message"] = (f"planlı tarife diskte okunamadı ({path}): {error}; servis açılıştaki sürümle çalışıyor "
                            f"({cur.isoformat()}'e kadar); {NIGHTLY_HINT}")
        elif r["reload_pending"] and now - disk_mtime > grace:
            r["message"] = (f"planlı tarife: diskteki sürüm {fmt_age(now - disk_mtime)} önce yenilenmiş (end_date "
                            f"{r['disk_valid_until']}), servis açılıştaki sürümü kullanıyor (end_date {cur.isoformat()}); "
                            f"{RESTART_HINT}")
    return r


class ScheduleCheck:
    """Planlı tarifenin bitiş tarihi. loaded: (bellekteki takvimin end_date'i, yükleme anındaki mtime) ya da None.
    Diskteki zip yalnız dosya (mtime, boyut) değişince yeniden okunur."""

    def __init__(self, path, warn_days=SCHEDULE_WARN_DAYS, loaded=None, grace=SCHEDULE_RELOAD_GRACE):
        self.path = path
        self.warn_days = warn_days
        self.loaded = loaded
        self.grace = grace
        self.key = None  # okunan dosyanın (mtime_ns, boyut)
        self.end, self.error, self.mtime = None, None, None
        self.reads = 0

    def status(self, now):
        if self.path:
            try:
                st = os.stat(self.path)
                key = (st.st_mtime_ns, st.st_size)
                self.mtime = st.st_mtime
            except OSError:
                key, self.end, self.error, self.mtime = None, None, "missing", None
            if key is not None and key != self.key:
                self.reads += 1
                try:
                    self.end, self.error = calendar_end(self.path), None
                except Exception as e:  # yarım yazılmış ya da bozuk zip: uyarı, sonraki değişiklikte yeniden
                    self.end, self.error = None, f"{type(e).__name__}: {e}"
            self.key = key
        return assess_schedule(self.path, self.end, self.error, now, self.warn_days, self.loaded, self.mtime,
                               self.grace)


def loop_messages(lp):
    """Ana döngü durumundan uyarı satırları: art arda LOOP_ERROR_WARN+ görüntü ya da yardımcı yazım hatası, son motor
    durumu kaydı hatası."""
    res = []
    if lp["consecutive_errors"] >= LOOP_ERROR_WARN:
        res.append(f"canlı döngü: art arda {lp['consecutive_errors']} görüntü işlenemedi (son {lp['last_error_ist']}: "
                   f"{lp['last_error_message']}); HTTP yayını son başarılı görüntüde kaldı, motor durumu bu arada "
                   f"kaydedilmiyor; journalctl -u istmap-live")
    if lp["consecutive_aux_errors"] >= LOOP_ERROR_WARN:
        res.append(f"canlı döngü: yardımcı dosyalar art arda {lp['consecutive_aux_errors']} görüntüde yazılamadı (son "
                   f"{lp['last_aux_error_ist']}: {lp['last_aux_error_message']}); HTTP yayını güncel, ama "
                   f"data/state/tripupdates.pb ve toplayıcının hedef hat listesi (line_targets.json) eski; disk/izinleri "
                   f"kontrol edin")
    if lp["state_save_failed"]:
        res.append(f"motor durumu kaydedilemedi ({lp['last_state_save_error_ist']}: {lp['last_state_save_error']}); "
                   f"yeniden başlatmada ısınma baştan başlar")
    return res


def ingest_message(ig, now):
    """Atlanan filo kaydı sayaçlarından uyarı satırı: son görüntüde bozuk kayıt payı eşiğin üstündeyse ve görüntü
    warn_fresh_s'ten eski değilse (None: yaş denetimi yok, tekrar oynatma); yoksa None."""
    n, bad = ig["last_records"], ig["last_skipped"]
    if not n or bad is None or bad < ig["warn_min"] or bad / n < ig["warn_share"]:
        return None
    fresh, t = ig["warn_fresh_s"], ig["last_snapshot"]
    if fresh is not None and t is not None and now - t > fresh:
        return None
    return (f"filo görüntüsü: son görüntüde {n} kaydın {bad}'i (%{100 * bad / n:.1f}) bozuk diye atlandı "
            f"({ig['last_snapshot_ist']}; eşik %{100 * ig['warn_share']:g} ve en az {ig['warn_min']} kayıt; toplam "
            f"{ig['skipped_total']}); atlanan araçlar için tahmin yok. İBB yanıt biçimi değişmiş olabilir: örnek kayıt "
            f"journalctl -u istmap-live ('bozuk kayıt atlandı'), ham yanıt data/raw/fleet")


class Monitor:
    """Durum hesabı + günlük + yayın. check() istisna atabilir; servis tick()/start() kullanır (hepsini yutar)."""

    def __init__(self, products, status_path=None, publish=None, repeat=WARN_REPEAT, started=None, stale_after=0,
                 replay=False, feed_repeat=FEED_WARN_REPEAT, schedule=None, schedule_warn_days=SCHEDULE_WARN_DAYS,
                 schedule_loaded=None):
        self.products = products
        self.status_path = status_path
        self.publish = publish  # bayt → None (ör. Feed'e /status.json)
        self.repeat = repeat
        self.started = time.time() if started is None else started
        self.last_snapshot = None  # serviste son işlenen filo görüntüsünün zamanı
        self.prev = None  # uyarıdaki ürün → (durum, reload_pending); None: henüz denetlenmedi
        self.last_warn = 0.0
        self.err = (None, 0.0)
        self.stale_after = stale_after  # canlı yayın bayatlık eşiği (0: kapalı)
        self.replay = replay
        self.feed_repeat = feed_repeat
        self.feed_prev = None  # önceki denetimdeki yayın durumu
        self.feed_warn = 0.0
        # Planlı tarifenin bitişi (tekrar oynatmada izlenmez: tarih duvar saatine göre)
        # schedule_loaded: (bellekteki takvimin end_date'i, yükleme anındaki mtime); yoksa diskteki dosyaya göre
        self.schedule = ScheduleCheck(None if replay else schedule, schedule_warn_days, schedule_loaded)
        self.schedule_prev = None
        self.schedule_warn = 0.0
        # Ana döngünün hata sayaçları ve motor durumu kaydı. Yalnız ana döngü yazar, her seferinde yeni sözlük
        # (izleyici iş parçacığı tutarlı bir kopya okur).
        self.loop = {"errors": 0, "consecutive_errors": 0, "last_error": None, "last_error_ist": None,
                     "last_error_message": None, "warn_after": LOOP_ERROR_WARN, "state_suspect": False,
                     "aux_errors": 0, "consecutive_aux_errors": 0, "last_aux_error": None, "last_aux_error_ist": None,
                     "last_aux_error_message": None,
                     "state_saves": 0, "last_state_save": None, "last_state_save_ist": None, "state_save_s": None,
                     "state_save_errors": 0, "state_save_failed": False, "last_state_save_error": None,
                     "last_state_save_error_ist": None}
        # Filo görüntüsünde atlanan bozuk kayıtlar (live.engine.ingest): servis açılışından beri toplam (ısınma dahil)
        # ve son görüntü. Yalnız ana döngü yazar, her seferinde yeni sözlük.
        self.ingest = {"skipped_total": 0, "last_snapshot": None, "last_snapshot_ist": None, "last_records": None,
                       "last_skipped": None, "last_skipped_share": None, "warn_share": SKIP_WARN_SHARE,
                       "warn_min": SKIP_WARN_MIN,
                       "warn_fresh_s": None if replay else int(stale_after if stale_after > 0 else SKIP_WARN_FRESH)}
        self.tb_at = {}  # tür → son tam günlüğün zamanı (art arda hatalarda tekrar aralığı için)
        self.halt = threading.Event()
        self.thread = None

    def _loop_update(self, **kw):
        lp = dict(self.loop)
        lp.update(kw)
        self.loop = lp
        return lp

    def step_ok(self):
        """Görüntü işlendi ve yayınlandı: art arda hata sayısı sıfırlanır, motor durumu yeniden sağlam (düzelince
        INFO)."""
        n = self.loop["consecutive_errors"]
        if n or self.loop["state_suspect"]:
            if n:
                log.info("canlı döngü yeniden çalışıyor (art arda %d görüntü hatasından sonra)", n)
            self._loop_update(consecutive_errors=0, state_suspect=False)

    def _failed(self, kind, now, exc):
        """kind: "" (görüntü) ya da "aux_" (yardımcı yazım). → tam günlük yazılsın mı (art arda hataların ilki, hata
        metni değişince ya da sürdükçe repeat sn'de bir; aradakiler tek satır)."""
        text = f"{type(exc).__name__}: {exc}"
        prev = self.loop
        n = prev[f"consecutive_{kind}errors"]
        kw = {f"{kind}errors": prev[f"{kind}errors"] + 1, f"consecutive_{kind}errors": n + 1,
              f"last_{kind}error": int(now), f"last_{kind}error_ist": ist(now), f"last_{kind}error_message": text}
        if not kind:
            kw["state_suspect"] = True  # adım yarıda kaldı: motor durumu kısmen güncellenmiş olabilir
        self._loop_update(**kw)
        at = self.tb_at.get(kind)
        due = n == 0 or text != prev[f"last_{kind}error_message"] or at is None or not 0 <= now - at < self.repeat
        if due:
            self.tb_at[kind] = now
        return due

    def step_failed(self, now, exc):
        """Görüntü işlenemedi ya da yayınlanamadı: sayaçlar, motor durumu şüpheli (sonraki başarılı adıma dek
        kaydedilmez). → tam traceback günlüğe yazılsın mı."""
        return self._failed("", now, exc)

    def aux_ok(self):
        if self.loop["consecutive_aux_errors"]:
            log.info("yardımcı dosyalar yeniden yazılıyor (art arda %d hatadan sonra)",
                     self.loop["consecutive_aux_errors"])
            self._loop_update(consecutive_aux_errors=0)

    def aux_failed(self, now, exc):
        """Yayından sonraki yardımcı disk yazımı (line_targets.json, diskteki tripupdates.pb) başarısız: ayrı sayaç;
        yayın ve motor durumu etkilenmez. → günlüğe WARNING yazılsın mı."""
        return self._failed("aux_", now, exc)

    def state_saved(self, now, seconds):
        self._loop_update(state_saves=self.loop["state_saves"] + 1, last_state_save=int(now),
                          last_state_save_ist=ist(now), state_save_s=round(seconds, 2), state_save_failed=False)

    def state_save_failed(self, now, exc):
        self._loop_update(state_save_errors=self.loop["state_save_errors"] + 1, state_save_failed=True,
                          last_state_save_error=f"{type(exc).__name__}: {exc}", last_state_save_error_ist=ist(now))

    def ingested(self, skipped_total, last):
        """Filo görüntüsü ayrıştırıldı. skipped_total: motorun toplam atlanan kaydı; last: Engine.last_ingest
        ((görüntü zamanı, kayıt sayısı | None, atlanan) | None). İstisna atmaz: sayaç izlemesi adımı düşürmez,
        beklenmeyen girdide sayaçlar olduğu gibi kalır."""
        try:
            ig = dict(self.ingest, skipped_total=int(skipped_total))
            if last is not None:
                t, n, bad = last
                ig.update(last_snapshot=int(t), last_snapshot_ist=ist(t), last_records=n, last_skipped=int(bad),
                          last_skipped_share=round(bad / n, 4) if n else None)
        except Exception:
            return
        self.ingest = ig

    def status(self, now):
        last = self.last_snapshot  # ana döngü arada güncelleyebilir: iki alan aynı değerden
        lp = self.loop
        ig = self.ingest
        imsg = ingest_message(ig, now)
        tables = table_ages(self.products, now)
        fst = feed_state(last, now, self.stale_after, self.replay)
        fmsg = feed_message(fst)
        sch = self.schedule.status(now)
        return {"generated": int(now), "generated_ist": ist(now),
                "started": int(self.started), "started_ist": ist(self.started),
                "last_snapshot": int(last) if last is not None else None, "last_snapshot_ist": ist(last),
                "feed": fst, "loop": lp, "schedule_valid_until": sch["valid_until"], "schedule": sch,
                "warnings": [t["message"] for t in tables if t["message"]] + ([fmsg] if fmsg else [])
                + loop_messages(lp) + ([sch["message"]] if sch["message"] else []) + ([imsg] if imsg else []),
                "tables": tables, "ingest": ig}

    def report_feed(self, fst, now):
        """Yayın bayatlığı günlüğü: bayata geçişte (ya da bayat türü değişince) ve sürdükçe saatte bir WARNING (saat
        geri alındıysa da), düzelince INFO; tazeyken sessiz."""
        msg = feed_message(fst)
        if msg:
            if fst["status"] != self.feed_prev or not 0 <= now - self.feed_warn < self.feed_repeat:
                log.warning("%s", msg)
                self.feed_warn = now
        elif self.feed_prev in FEED_STALE:
            log.info("canlı yayın yeniden %s (son filo görüntüsü %s)", "taze" if fst["status"] == "fresh" else
                     fst["status"], ist(fst["last_snapshot"]))
        self.feed_prev = fst["status"]

    def report_schedule(self, sch, now):
        """Planlı tarife günlüğü: uyarı durumuna geçişte (ya da durum değişince) ve sürdükçe saatte bir WARNING,
        düzelince INFO."""
        key = (sch["status"], sch["message"] is not None, sch["disk_status"], sch["reload_pending"])
        if sch["message"]:
            if key != self.schedule_prev or not 0 <= now - self.schedule_warn < SCHEDULE_WARN_REPEAT:
                log.warning("%s", sch["message"])
                self.schedule_warn = now
        elif self.schedule_prev is not None and self.schedule_prev[1]:
            log.info("planlı tarife yeniden geçerli: %s'e kadar (%s gün)", sch["valid_until"], sch["days_left"])
        self.schedule_prev = key

    def report(self, tables, now):
        cur = {t["name"]: (t["status"], t["reload_pending"]) for t in tables if t["message"]}
        msg = {t["name"]: t["message"] for t in tables if t["message"]}
        if self.prev is None:  # açılış
            log.info("tablo yaşı: %s", ", ".join(
                f"{t['label']} {fmt_age(t['age_s']) if t['age_s'] is not None else '-'} ({t['status']})"
                for t in tables))
            due = list(cur)
        elif cur and not 0 <= now - self.last_warn < self.repeat:  # sürüyor: periyodik tekrar (saat geri alındıysa da)
            due = list(cur)
        else:  # yeni ya da değişen uyarılar hemen
            due = [n for n in cur if self.prev.get(n) != cur[n]]
        for n in due:
            log.warning("tablo yaşı: %s", msg[n])
        if due and len(due) == len(cur):
            self.last_warn = now
        for t in tables:
            if self.prev and t["name"] in self.prev and t["name"] not in cur:
                log.info("tablo yaşı: %s artık %s (%s)", t["label"],
                         "taze" if t["status"] == "fresh" else "izlenmiyor", fmt_age(t["age_s"] or 0))
        self.prev = cur

    def check(self, now):
        st = self.status(now)
        self.report(st["tables"], now)
        self.report_feed(st["feed"], now)
        self.report_schedule(st["schedule"], now)
        body = json.dumps(st, ensure_ascii=False, indent=1).encode()
        if self.publish:
            self.publish(body)
        if self.status_path:
            os.makedirs(os.path.dirname(self.status_path) or ".", exist_ok=True)
            tmp = self.status_path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(body)
            os.replace(tmp, self.status_path)
        return st

    def tick(self, now=None):
        """check(); hata servisi durdurmaz (aynı hata 10 dk'da bir günlüğe)."""
        now = time.time() if now is None else now
        try:
            return self.check(now)
        except Exception as e:
            text = f"{type(e).__name__}: {e}"
            if text != self.err[0] or not 0 <= now - self.err[1] < self.repeat:
                log.warning("tablo yaşı denetimi / durum yazımı başarısız: %s", text)
                self.err = (text, now)
            return None

    def run(self, stop=None, every=STATUS_EVERY, clock=time.time):
        """stop: dış olay (servisin STOP'u); kendi olayı (self.halt) stop() ile."""
        while not self.halt.wait(every):
            if stop is not None and stop.is_set():
                break
            self.tick(clock())

    def start(self, stop=None, every=STATUS_EVERY):
        """Ayrı iş parçacığında dakikada bir tick: servis döngüsünü bekletmez, filo akışı dursa da durum güncel."""
        self.halt.clear()
        self.thread = threading.Thread(target=self.run, args=(stop, every), name="live-health", daemon=True)
        self.thread.start()
        return self.thread

    def stop(self, timeout=2.0):
        """İş parçacığını durdur, en fazla timeout sn bekle (süren yazım atomik: yarım dosya kalmaz)."""
        self.halt.set()
        if self.thread is not None:
            self.thread.join(timeout)
