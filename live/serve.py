"""Canlı GTFS-RT TripUpdates yayıncısı.

Her filo anlık görüntüsünde: motor adımı → sefer eşleştirme → güvenilir eşleşmeler için TripUpdate. Akış
`data/state/tripupdates.pb` dosyasına yazılır ve HTTP'den sunulur (MOTIS ayarında dataset `rt: - url:`).
`/arrivals.json`: durak başına yaklaşan araçlar, seferi belirsiz olanlar dahil (uygulamanın durak ekranı için).
Son filo görüntüsü `--stale-after` sn'den eskiyse (İBB engeli) ikisi de istek anında bayat sayılıp boş sunulur (Feed).

Canlı (VM):   python3 -m live serve
Deneme:       python3 -m live serve --replay 2026-10-15 --start 8 --shift-days 7
              (kaydedilmiş günü oynatır; MOTIS sadece bugünden itibaren 30 günü yüklediği için çıktı
              zamanları ve servis tarihi `shift-days` kadar ileri kaydırılır)
"""
import argparse
import collections
import json
import logging
import os
import pickle
import resource
import signal
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from collector.state import write_json_atomic
from eta.segments import Table
from matching.fleet import IST
from matching.routes import load_routes
from passing.stops import build
from realtime.gtfsrt import StopTimeUpdate, TripUpdate, feed

from eta.asym import apply as aapply, load as aload
from eta.correction import apply as capply, load as cload
from eta.uncertainty import load as uload, offsets
from .engine import METROBUS, Engine, Trip, Vehicle
from .health import (FEED_STALE, FEED_STALE_AFTER, Monitor, feed_state, load_with_mtime, schedule_end,
                     serve_products)
from .selfcheck import LiveLog
from .replay import load_context, snapshots
from .trips import Schedule, assign, reject_reason, trip_update

log = logging.getLogger("live")
SKIP_REASONS = collections.Counter()  # yayınlanmama nedenleri (günlükte 10 dk'da bir)


def arrivals_body(generated, stops, stale_after=0, stale=False):
    """/arrivals.json gövdesi. Koruma açıksa (stale_after > 0) `stale` ve `valid_until` (= generated + eşik) eklenir;
    kapalıyken (tekrar oynatma, --stale-after 0) bugünkü biçim."""
    doc = {"generated": int(generated), "stops": stops}
    if stale_after > 0:
        doc["stale"] = stale
        doc["valid_until"] = int(generated) + int(stale_after)
    return json.dumps(doc, ensure_ascii=False).encode()


class Feed:
    """Yayınlanan içerik: yol → (içerik türü, bayt). Bayat yayın koruması (stale_after > 0, tekrar oynatma değil):
    GUARDED yollar istek anında son görüntünün yaşına göre (health.feed_state) sunulur; bayatken boş GTFS-RT
    (FULL_DATASET, sıfır entity, başlık zamanı bayatlığın saptandığı an) ve durak listesi boş arrivals.json. Bayat
    gövde bir kez üretilip saklanır, yeni görüntü (publish) gelince silinir."""
    GUARDED = ("/tripupdates.pb", "/arrivals.json")

    def __init__(self, stale_after=0, replay=False, shift=0, clock=time.time):
        self.data = {}
        self.lock = threading.Lock()
        self.snapshot = None  # yayındaki içeriğin filo görüntüsü zamanı (epoch)
        self.stale_after = stale_after
        self.replay = replay
        self.shift = shift
        self.clock = clock
        self.stale = {}  # yol → (içerik türü, bayat gövde); yeni görüntüde boşaltılır

    def set(self, path, ctype, data):
        with self.lock:
            self.data[path] = (ctype, data)

    def get(self, path):
        with self.lock:
            return self.data.get(path)

    def publish(self, snapshot, items):
        """Bir görüntünün çıktıları (yol → (içerik türü, bayt)) ve zamanı birlikte: işleyici yeni baytı eski zamanla
        (ya da tersini) görmez."""
        with self.lock:
            self.data.update(items)
            self.snapshot = snapshot
            self.stale = {}

    def view(self, path, now=None):
        """İstek anında sunulacak (içerik türü, bayt) ya da None. Karar ve gövde seçimi tek kilit altında: arada
        yeni görüntü yayınlanıp eski bayat gövde sunulamaz (bayat gövde küçük; üretimi kilidi kısa tutar)."""
        now = self.clock() if now is None else now
        with self.lock:
            item = self.data.get(path)
            if item is None or path not in self.GUARDED:
                return item
            if feed_state(self.snapshot, now, self.stale_after, self.replay)["status"] not in FEED_STALE:
                return item
            cached = self.stale.get(path)
            if cached is None:
                if path == "/tripupdates.pb":
                    body = feed([], int(now + self.shift))
                else:
                    body = arrivals_body(self.snapshot, {}, self.stale_after, stale=True)
                cached = self.stale[path] = (item[0], body)
            return cached


def http_server(host, port, holder):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/" and holder.get("/") is None:
                path = "/tripupdates.pb"
            try:
                item = holder.view(path)
            except Exception as e:  # işleyici hatası servisi düşürmez; eski içerik de sunulmaz
                log.warning("yayın isteği başarısız (%s): %s: %s", path, type(e).__name__, e)
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if item is None:
                self.send_response(404)
                self.end_headers()
                return
            ctype, body = item
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass
    srv = ThreadingHTTPServer((host, port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def arrivals(out, matched, published, now, horizon=3600, unc=None):
    """Durak → yaklaşan araçlar (sefer eşleşmesinden bağımsız). Seferi belirsiz araçların tahminleri de burada:
    MOTIS'e giden GTFS-RT sefer kimliği ister, durak ekranı istemez."""
    res = {}
    for k, v in out.items():
        line, code, pred = v[0], v[1], v[2]
        m = matched.get(k)
        for _, stop, t in pred:
            if t - now > horizon:
                break
            item = {"line": line, "route": code, "vehicle": k, "eta": int(t),
                    "trip": m[0] if m else None, "published": k in published}
            if line == METROBUS:  # hattı belirsiz Metrobüs aracı: olası hatlar
                item["lines"] = sorted({c.split("_")[0] for c, _ in v[5]})
            q = offsets(unc, t - now, now) if unc else None
            if q:  # nominal %80 aralık (17 Ekim canlı: %80–82 gerçek kapsama)
                item["eta_lo"], item["eta_hi"] = int(t + q[0]), int(t + q[2])
            res.setdefault(stop, []).append(item)
    for lst in res.values():
        lst.sort(key=lambda x: x["eta"])
    return res


STATE_VERSION = 1
STATE_MAX_AGE = 900  # sn; kayıtlı motor durumu bundan eskiyse hızlı ısınmaya düşülür
# sn; canlıda motor durumu bu aralıkla da kaydedilir (görüntü zamanına göre, başarılı adımdan sonra): süreç temiz
# kapanmadan düşerse (OOM, beklenmeyen hata) açılış ısınma yerine bunu yükler. 0: yalnız temiz kapanışta.
STATE_SAVE_EVERY = 300  # STATE_MAX_AGE'a yeniden başlatma ve açılış payı
STOP = threading.Event()  # SIGTERM/SIGINT: adım bitince durumu kaydedip çık

WARM_HISTORY = 7200  # sn; motorun araç başına tuttuğu iz (engine.KEEP) kadar
WARM_STEPS = 2  # etiket onayı (engine.CONFIRM) için yeterli
# Henüz kalkmamış seferlerin kalkış gecikmesi (live.departures). 14/16 Ekim tekrar oynatması, kaydırılan ve planlı
# saati 15 dk içindeki seferler: planlı 14,8/6,1 dk → tam kaydırma 8,8/5,2 dk ama sakin günde %34'ünde otobüs
# söylenenden 3+ dk erken kalktı (kaçırtır); 3 dk düşülünce 10,4/4,5 dk, kaçırtan %3/%2. Planlı saati geçmiş
# seferlere yayın yok: başka (eşleşmeyen) araçla kalkıp kalkmadığı bilinemiyor, yayınlananların %64–94'ü zaten
# kalkmıştı.
DEP_MARGIN = 180  # sn; tahmini gecikmeden düşülür
DEP_PUBLISH_DELAY = 120  # sn; düşüldükten sonra en az bu kadar gecikme varsa yayınla
DEP_PUBLISH_LEAD = 900  # sn; planlı kalkışı en fazla bu kadar sonra olan seferler
# Bloktaki önceki seferin aracı izlenen ve geç kalkması beklenmeyen seferler de "zamanında" (gecikme 0) yayınlanır
# (2 Kasım): rota motorunda tarife değil canlı görünürler; saat tarifeyle aynı olduğu için kaçırtma riski eklemez.
# Sektör tamlık ölçütü (Swiftly/Cal-ITP) aracı atanmış ve tahmini olan seferi sayar.
DEP_PUBLISH_ONTIME = True


def save_state(eng, deppred, path, shadow=None):
    """Planlı yeniden başlatmada (gece işi, kurulum) motor durumu: araç izleri ve yakınlıkları, etiketler, seferler,
    bugünkü segment gözlemleri, kalkış tahmincisinin blok hafızası. Açılışta load_state ile ısınma gerekmez."""
    t0 = time.time()
    o = eng.obs
    state = {"version": STATE_VERSION, "now": eng.now, "routes": len(eng.index.routes), "v": eng.v,
             "preferred": eng.preferred,
             "obs": {"seg": o.seg, "last": o.last, "ratios": o.ratios, "zone_obs": o.zone_obs, "zones": o.zones,
                     "city": o.city},
             "dep": {k: getattr(deppred, k) for k in deppred.STATE} if deppred else None,
             "dep_shadow": {k: getattr(shadow, k) for k in shadow.STATE} if shadow else None}
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        pickle.dump(state, f, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(tmp, path)
    log.info("motor durumu kaydedildi: %d araç, %.0f MB, %.1f sn", len(eng.v), os.path.getsize(path) / 1e6,
             time.time() - t0)


def periodic_save(eng, deppred, path, shadow, health):
    """Döngü içinde save_state: hata döngüyü durdurmaz, sonuç health'e (/status.json `loop`). → başarılı mı."""
    t0 = time.time()
    try:
        save_state(eng, deppred, path, shadow)
    except Exception as e:
        health.state_save_failed(time.time(), e)
        log.warning("motor durumu kaydedilemedi, döngü sürüyor: %s: %s", type(e).__name__, e)
        return False
    health.state_saved(time.time(), time.time() - t0)
    return True


def fill_new_slots(vehicles):
    """Kayıtlı durum eski koddan geliyorsa sonradan eklenen alanlar eksik olur (__slots__ nesnesi yüklenince
    olmayan alan AttributeError verir; 21 Ekim'de yayıncı bu yüzden açılışta çöktü): varsayılanla doldur."""
    fresh_v, fresh_t = Vehicle(), Trip(0, "")
    for veh in vehicles.values():
        for objs, fresh in (((veh,), fresh_v), ((veh.trip,) if getattr(veh, "trip", None) else (), fresh_t)):
            for o in objs:
                for slot in type(fresh).__slots__:
                    if not hasattr(o, slot):
                        setattr(o, slot, getattr(fresh, slot))


def load_state(eng, deppred, path, now, shadow=None):
    """Kayıtlı durum tazeyse (STATE_MAX_AGE), aynı günse ve güzergah dizini aynıysa yükle → True."""
    if not os.path.exists(path):
        return False
    t0 = time.time()
    try:
        with open(path, "rb") as f:
            st = pickle.load(f)
        ok = (st.get("version") == STATE_VERSION and st["routes"] == len(eng.index.routes)
              and now - STATE_MAX_AGE <= st["now"] <= now
              and datetime.fromtimestamp(st["now"], IST).date() == datetime.fromtimestamp(now, IST).date())
    except Exception as e:  # kod değiştiyse eski durum açılmayabilir: ısınmaya düş
        log.warning("motor durumu okunamadı (%s): ısınma", e)
        return False
    if not ok:
        log.info("kayıtlı motor durumu kullanılamaz (eski, başka gün ya da başka güzergah dizini): ısınma")
        return False
    eng.v, eng.preferred, eng.now = st["v"], st["preferred"], st["now"]
    fill_new_slots(eng.v)
    for k, val in st["obs"].items():
        setattr(eng.obs, k, val)
    for pred, key in ((deppred, "dep"), (shadow, "dep_shadow")):
        val = st.get(key)
        if pred and val and set(val) == set(pred.STATE):  # tahminci türü değiştiyse eski hafıza atlanır
            for k, v in val.items():
                setattr(pred, k, v)
    log.info("motor durumu yüklendi: %d araç, %.0f sn önceki, %.1f sn", len(eng.v), now - st["now"],
             time.time() - t0)
    return True


def catch_up(eng, fleet_dir, now):
    """Kayıtlı durumdan sonra gelen görüntüleri ize ekle (adım yok; ilk canlı adım etiketleri yeniler)."""
    since = datetime.fromtimestamp(eng.now, IST)
    n = 0
    for d in sorted({since.date(), datetime.fromtimestamp(now, IST).date()}):
        path = os.path.join(fleet_dir, f"{d.isoformat()}.jsonl.gz")
        if not os.path.exists(path):
            continue
        try:
            for fetched, payload in snapshots(path, since=since):
                if fetched.timestamp() > now:
                    break
                if fetched.timestamp() > eng.now:
                    eng.ingest(fetched, payload)
                    n += 1
        except (EOFError, OSError) as e:
            log.warning("arayı kapama: %s sonu okunamadı (%s)", path, e)
    log.info("arayı kapama: %d görüntü", n)


def latest_snapshots(path, poll=10):
    """data/state/fleet_latest.json her değiştiğinde (fetched, payload); STOP gelince biter."""
    last = None
    while not STOP.is_set():
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            if d["fetched_at_utc"] != last:
                last = d["fetched_at_utc"]
                yield datetime.fromisoformat(d["fetched_at_utc"]), d["payload"]
        except (FileNotFoundError, ValueError, KeyError) as e:
            log.warning("son filo görüntüsü okunamadı: %s", e)
        STOP.wait(poll)


def warm_start(eng, fleet_dir, now, history=WARM_HISTORY, steps=WARM_STEPS):
    """Yeniden başlatmada araç izlerini ham filo kaydından doldur. Isınmasız motor, başlatmadan önce kalkmış her
    seferi ilk duraksız görür; kalkış geriye hesaplanır ve sefer yayınlanmaz (18 Ekim: başlatmadan 1,5 saat sonra
    bile yayınlanmama nedenlerinin %80'i). Son `history` sn'lik konumlar sadece ize eklenir (ucuz), son `steps`
    görüntü tam adımla işlenir (etiket onayı için)."""
    t0 = time.time()
    last = collections.deque(maxlen=steps)  # tam adımla işlenecek son görüntüler; öncekiler sadece ize
    n = 0
    for d in sorted({datetime.fromtimestamp(now - history, IST).date(), datetime.fromtimestamp(now, IST).date()}):
        path = os.path.join(fleet_dir, f"{d.isoformat()}.jsonl.gz")
        if not os.path.exists(path):
            continue
        try:
            for fetched, payload in snapshots(path, since=datetime.fromtimestamp(now - history, IST)):
                if fetched.timestamp() > now:
                    break
                if fetched.timestamp() >= now - history:
                    if len(last) == steps:
                        eng.ingest(*last[0])
                    last.append((fetched, payload))
                    n += 1
        except (EOFError, OSError) as e:  # toplayıcı o an yazıyor olabilir: son üye yarım
            log.warning("ısınma: %s sonu okunamadı (%s)", path, e)
    for fetched, payload in last:
        eng.step(fetched, payload)
    log.info("ısınma: %d görüntü (%d tam adım), %.0f sn, en yüksek bellek %d MB", n, len(last), time.time() - t0,
             max_rss_mb())


def departure_predictor(a, schedule, route_stops, stop_xy):
    """Henüz kalkmamış seferler için (yayınlayan, gölge) tahminciler; arşiv yoksa (None, None).
    --dep-model-mode: shadow (varsayılan) blok kuralı yayınlar, model sadece kayda yazar (live.selfcheck ölçer,
    eta dep-label eğitim verisine çevirir); publish model yayınlar; off sadece blok kuralı."""
    import glob
    from matching.history import archive_path
    from .departures import DeparturePredictor, blocks, learn, reference_days
    day = datetime.strptime(a.date, "%Y-%m-%d").date()
    refs = reference_days(day)
    ref = refs[0]
    for r in refs:  # referans gün arşivde yoksa aynı tarifenin bir önceki günü
        path = archive_path(a.archive, r.strftime("%Y%m%d"))
        if path and os.path.exists(path):
            break
    else:
        log.warning("kalkış tahmini kapalı: blok için arşiv yok (%s)", ref)
        return None, None
    files = sorted(f for d in a.archive for f in glob.glob(os.path.join(d, "*.json.gz"))
                   if os.path.basename(f)[:8] < day.strftime("%Y%m%d"))[-21:]
    nxt = blocks(path)
    mode = getattr(a, "dep_model_mode", "shadow")
    model_path, hist_path = getattr(a, "dep_model", None), getattr(a, "dep_hist", None)
    mpred = None
    if mode != "off" and model_path and hist_path and os.path.exists(model_path) and os.path.exists(hist_path):
        import pickle
        from eta.trees import Model
        from .departures import ModelDeparturePredictor
        with open(hist_path, "rb") as f:
            h = pickle.load(f)
        model = Model(model_path)
        log.info("kalkış modeli (%s): %s (%d ağaç), geçmiş %s (%d hücre), blok %s (%d bağ)",
                 "yayın" if mode == "publish" else "gölge", os.path.basename(model_path), len(model.trees), h["day"],
                 len(h["hist"]), os.path.basename(path), len(nxt))
        mpred = ModelDeparturePredictor(schedule, route_stops, nxt, model, h["hist"])
        if mode == "publish":
            return mpred, None
    stats, city = learn(files)
    hold = None
    hold_path = getattr(a, "dep_hold", None)
    if hold_path and os.path.exists(hold_path):
        with open(hold_path) as f:
            hold = json.load(f)["lines"]
    log.info("kalkış tahmini: blok %s (%d bağ), %d hat istatistiği, araç değişim alışkanlığı %s", os.path.basename(path),
             len(nxt), len(stats), f"{len(hold)} hat" if hold else "yok (bugünkü canlı oran)")
    return DeparturePredictor(schedule, route_stops, nxt, stats, city, stop_xy, hold), mpred


GBM_TIME = []  # yayın modunda LightGBM'in adım başına süresi (log)
GBM_SKIP_AFTER = 45.0  # önceki adım bundan uzun sürdüyse bu adımda LightGBM atlanır (Seviye 2); adımlar 60 sn'ye taşmasın
GBM_SKIPPED = [0]
SHADOW_EVERY = 300  # sn; gölge modelin tahmin ve kayıt aralığı (eğitim verisi: sefer başına ~4 satır)


def shadow_rows(shadow, matched, now, dep_rows):
    """Gölge modelin planlı kalkışı 20 dk içindeki her sefer için tahmini, o anki yayın ve girdileri
    (live.selfcheck.SHADOW_FIELDS sırasıyla)."""
    from .departures import FEATURES
    pub = {r[0]: int(r[3] - r[2]) for r in dep_rows}
    rows = []
    for tid, (p, dep, _, _, code, _) in shadow.forecast(matched, now, fresh=True).items():
        x = shadow.last_x.get(tid)
        if x is None:
            continue
        rows.append([int(now), tid, code, int(p), int(dep - p), pub.get(tid, 0)] +
                    ["" if v != v else round(v, 2) for v in (x[k] for k in FEATURES)])
    return rows


def departure_updates(deppred, eng, out, matched, published, now, shift=0):
    """Planlı saati henüz gelmemiş ve geç kalkacağı tahmin edilen seferler: ilk durakta gecikme (MOTIS sonraki
    duraklara taşır). Model tahmincisinde (alt dilim) pay düşülmez ve blok aracı şartı yoktur; eski blok
    kuralında 3 dk düşülür ve sadece bloktaki aracı bilinen seferler yayınlanır."""
    updates, rows = [], []
    margin = getattr(deppred, "publish_margin", DEP_MARGIN)
    lead = getattr(deppred, "publish_lead", DEP_PUBLISH_LEAD)
    needs_vehicle = getattr(deppred, "needs_vehicle", True)
    for tid, (p, dep, veh, sd, code, _raw) in deppred.predict(out, matched, now, eng.v, published).items():
        delay = int(dep - p) - margin
        if (needs_vehicle and veh is None) or not 0 <= p - now <= lead:
            continue
        if delay < DEP_PUBLISH_DELAY:
            if not (DEP_PUBLISH_ONTIME and veh is not None):
                continue
            delay = 0
        rows.append((tid, code, int(p), int(p) + delay, veh))
        st = eng.route_stops.get(code, {}).get("stops")
        if not st:
            continue
        if shift:
            sd = (datetime.strptime(sd, "%Y%m%d") + timedelta(seconds=shift)).strftime("%Y%m%d")
        updates.append(TripUpdate(trip_id=tid, start_date=sd, timestamp=int(now + shift), stop_time_updates=[
            StopTimeUpdate(stop_sequence=st[0][5], stop_id=st[0][4], arrival_delay=delay, departure_delay=delay)]))
    return updates, rows


BLOCK_OPENS = ("fark > 3 dk", "fark > sefer aralığı/3", "varyant değişti", "geriye hesap")  # blok doğrularsa kalkar


def build_updates(eng, schedule, out, now, shift=0, blockc=None):
    """blockc: live.trips.BlockConfirm (yoksa blok doğrulaması yok). → (güncellemeler, eşleşmeler, yayınlananlar,
    atlanan, blok kararları {kapı no: "agree" | "conflict"})"""
    matched = assign(schedule, {k: (v[1], v[5], v[4]) for k, v in out.items() if v[4] is not None})
    updates, n_skip, published, judged = [], 0, set(), {}
    for k, m in matched.items():
        eng.prefer(k, m[3])
        line, code, pred, _, dep, _, src, passed = out[k]
        # Geçilen duraklar gerçek saatleriyle; izlemeden önce geçilmiş duraklar ilk bilinen saatle (geçmişte
        # kalırlar). Gönderilmeyen önceki duraklar MOTIS'te planlı saatini korur; otobüs tarifeden erkense
        # sonraki tahminler o saatlere sıkıştırılır (401, 15 Ekim: 08:01 tahmini 08:10'a çekildi).
        seq = passed + pred
        if seq:
            first_i, first_t = seq[0][0], min(seq[0][2], now)
            stops = eng.route_stops[code]["stops"]
            pred = [(i, stops[i][0], first_t) for i in range(first_i)] + seq
        # Durak dizisi kardeş varyanttan üretilmiş güzergah (GTFS'te yok): 20–22 Ekim arşivine göre yayınlananların
        # %84'ü doğru seferdi (GTFS güzergahlarında ~%94); hiçbir fark eşiği %92'yi geçmedi. MOTIS'e yazılmaz,
        # durak ekranında (arrivals.json) sefersiz görünür.
        why = "kardeş varyant" if eng.route_stops.get(code, {}).get("from") else reject_reason(m, dep, src, code)
        j = blockc.judge(k, m, dep, code) if blockc and why != "kardeş varyant" else None
        if j:
            judged[k] = j
            if j == "agree" and why in BLOCK_OPENS:
                SKIP_REASONS[f"blokla açıldı ({why})"] += 1
                why = None
            elif j == "conflict" and why is None:
                why = "blokla çelişiyor"
        if why:
            n_skip += 1
            SKIP_REASONS[why] += 1
            continue
        tid, sd, _, mcode = m[:4]
        rs = eng.route_stops.get(mcode)
        if not rs:
            continue
        if shift:
            pred = [(i, c, t + shift) for i, c, t in pred]
            sd = (datetime.strptime(sd, "%Y%m%d") + timedelta(seconds=shift)).strftime("%Y%m%d")
        tu = trip_update(tid, sd, rs, pred, now + shift, same_variant=mcode == code)
        if tu.stop_time_updates:
            updates.append(tu)
            published.add(k)
            if blockc:
                blockc.published(k, m)
    return updates, matched, published, n_skip, judged


def max_rss_mb():
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r // (1 << 20) if sys.platform == "darwin" else r // 1024  # macOS bayt, Linux KB


def serve(a):
    monitors = []  # tablo yaşı izleyicisi (live.health.Monitor); çıkışta (tekrar oynatma bitişi dahil) durdurulur
    try:
        _serve(a, monitors)
    finally:
        for m in monitors:
            m.stop()


def _serve(a, monitors):
    day = a.replay or datetime.now(IST).date().isoformat()  # VM UTC'de çalışıyor; gün İstanbul'a göre
    a.date = day
    if not a.replay:
        a.live_map = os.path.join(a.data, "state", "vehicle_line_map.json")
    index = load_routes(a.routes, a.cache)
    route_stops = build(a.gtfs, index, os.path.join(a.cache, "route_stops.json"))
    loaded = {}  # ürün → açılışta yüklenen dosyanın mtime'ı (tablo yaşı izlemesi, live.health)
    if a.table:
        table, loaded["segment_table"] = load_with_mtime(a.table, Table.load)
    else:
        table = Table()
        for p in a.train_passings:
            table.add_file(p)
        table.finalize()
    log.info("tablo hazır, en yüksek bellek %d MB", max_rss_mb())
    eng = Engine(index, route_stops, table, load_context(a, index))
    log.info("bağlam hazır, en yüksek bellek %d MB", max_rss_mb())
    schedule, sch_mtime = load_with_mtime(a.gtfs_trips, lambda p: Schedule(p, a.cache))
    sch_end = schedule_end(schedule)  # tarife bitişi izlemesi bellekteki takvime göre (live.health)
    shift = a.shift_days * 86400
    # Bayat yayın koruması: tekrar oynatmada kapalı (görüntü zamanı duvar saati değil), çıktılar bugünkü gibi
    stale_after = 0 if a.replay else max(0, getattr(a, "stale_after", FEED_STALE_AFTER))
    holder = Feed(stale_after, bool(a.replay), shift)
    http_server(a.host, a.port, holder)
    log.info("GTFS-RT http://%s:%d/tripupdates.pb; bayat yayın koruması: %s", a.host, a.port,
             f"{stale_after} sn" if stale_after else "kapalı")
    livelog = LiveLog(a.log_dir) if a.log_dir else None
    unc = uload(a.uncertainty) if a.uncertainty and os.path.exists(a.uncertainty) else None
    corr = cload(a.correction) if a.correction and os.path.exists(a.correction) else None
    asym, loaded["asym"] = load_with_mtime(a.asym, aload) if a.asym and os.path.exists(a.asym) else (None, None)
    log.info("kaçırtma düzeltmesi: %s", ", ".join(f"{m / 60:.0f} dk −{c:.0f} sn" for m, c in asym) if asym else "kapalı")
    lgbm = None
    if a.gbm and os.path.exists(a.gbm):  # Seviye 3 LightGBM (eta.gbm_live)
        from eta.gbm_live import LiveGBM
        lgbm, loaded["gbm"] = load_with_mtime(a.gbm, LiveGBM)
    log.info("Seviye 3 LightGBM (%s): %s", "yayın" if a.gbm_mode == "publish" else "gölge",
             f"{len(lgbm.model.trees)} ağaç, {os.path.basename(a.gbm)}, hesap: {lgbm.engine}" if lgbm else "kapalı")
    log.info("Seviye 3 düzeltmesi: %s", f"{len(corr)} hücre" if corr else "kapalı")
    # Gece işi ürünlerinin yaşı ve planlı tarifenin bitişi: açılışta bir kez burada, sonra ayrı iş parçacığında
    # dakikada bir (data/state/live_status.json ve /status.json; tekrar oynatmada dosyaya yazılmaz)
    health = Monitor(serve_products(a, loaded),
                     None if a.replay else os.path.join(a.data, "state", "live_status.json"),
                     publish=lambda body: holder.set("/status.json", "application/json", body),
                     stale_after=stale_after, replay=bool(a.replay), schedule=a.gtfs_trips,
                     schedule_loaded=(sch_end, sch_mtime) if sch_end else None)
    monitors.append(health)
    health.tick()
    health.start(STOP)
    deppred, shadow = departure_predictor(a, schedule, route_stops, eng.ctx["stop_xy"]) if a.departures else (None, None)
    blockc = None
    if deppred is not None and getattr(deppred, "next", None) and not getattr(a, "no_block_confirm", False):
        from .departures import next_of
        from .trips import BlockConfirm
        blockc = BlockConfirm(lambda c, p, nxt=deppred.next: next_of(nxt, c, p))
    log.info("blokla sefer doğrulama: %s", "açık" if blockc else "kapalı")
    last_shadow = 0
    last_step = 0.0  # önceki adımın süresi (LightGBM süre bekçisi)
    state_path = os.path.join(a.data, "state", "live_engine.pkl")
    # Periyodik kayıt yalnız canlıda: tekrar oynatma canlının durum dosyasının üzerine yazmasın
    save_every = 0 if a.replay else max(0, getattr(a, "save_state_every", STATE_SAVE_EVERY))
    last_save = None  # son periyodik kaydın görüntü zamanı; ilk başarılı adımda sayım başlar
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: STOP.set())
    if a.replay:
        src = snapshots(os.path.join(a.raw, "fleet", f"{a.replay}.jsonl.gz"))
    else:
        now = time.time()
        if load_state(eng, deppred, state_path, now, shadow):
            catch_up(eng, os.path.join(a.raw, "fleet"), now)
        else:
            warm_start(eng, os.path.join(a.raw, "fleet"), now)
        src = latest_snapshots(os.path.join(a.data, "state", "fleet_latest.json"))
    for fetched, payload in src:
        if a.replay:
            h = fetched.astimezone(IST).hour
            if h < a.start - (1 if a.warm == "hour" else 0):
                continue
            if a.warm != "hour" and not eng.v:  # canlı yeniden başlatmanın denemesi
                if a.warm == "state" and load_state(eng, deppred, state_path, fetched.timestamp() - 1, shadow):
                    catch_up(eng, os.path.join(a.raw, "fleet"), fetched.timestamp() - 1)
                elif a.warm in ("quick", "state"):
                    warm_start(eng, os.path.join(a.raw, "fleet"), fetched.timestamp() - 1)
            if h >= a.end:
                break
        t0 = time.time()
        aux_err = []  # bu adımın yardımcı yazım hataları (ad, istisna): yayını ve kaydı engellemez
        try:
            try:
                out = raw_out = eng.step(fetched, payload)
            finally:  # adım sonradan düşse de görüntü ayrıştırılmış olabilir: atlanan kayıt sayaçları /status.json'a
                health.ingested(eng.stats["atlanan filo kaydı"], eng.last_ingest)
            now = fetched.timestamp()
            if corr:  # Seviye 3: ölçülmüş hatadan ufuk × saat düzeltmesi (eta.correction)
                out = {k: v[:2] + (capply(corr, v[2], now),) + v[3:] for k, v in raw_out.items()}
            pre = raw_out  # kaçırtma düzeltmesi öncesi tahmin (öz-ölçümde t_raw; gece işi kaçırtma tablosunu bundan öğrenir)
            if lgbm and a.gbm_mode == "publish" and last_step > GBM_SKIP_AFTER:
                GBM_SKIPPED[0] += 1
            elif lgbm and a.gbm_mode == "publish":  # Seviye 3 LightGBM yayında (eta.gbm_live)
                tg0 = time.time()
                out = pre = lgbm.apply_all(out, eng.route_stops, eng.obs, now)
                GBM_TIME.append(time.time() - tg0)
            if asym:  # kaçırtma düzeltmesi (eta.asym): otobüs söylenenden erken gelmesin
                out = {k: v[:2] + (aapply(asym, v[2], now),) + v[3:] for k, v in out.items()}
            if a.replay and a.warm == "hour" and fetched.astimezone(IST).hour < a.start:
                continue  # ısınma: izler ve etiketler oturana kadar yayın yok
            updates, matched, published, n_skip, judged = build_updates(eng, schedule, out, now, shift, blockc)
            n_match = len(matched)
            n_dep, dep_rows = 0, []
            if deppred:
                dups, dep_rows = departure_updates(deppred, eng, out, matched, published, now, shift)
                n_dep = len(dups)
                updates += dups
            if shadow:
                shadow.observe(out, matched, now, eng.v, published)
                if livelog and now - last_shadow >= SHADOW_EVERY:
                    last_shadow, ts = now, time.time()
                    try:  # gölge modelin kaydı yardımcı yazım: hatası yayını durdurmaz
                        srows = shadow_rows(shadow, matched, now, dep_rows)
                        livelog.write_shadow(now, srows)
                        log.info("gölge kalkış modeli: %d sefer, %.1f sn", len(srows), time.time() - ts)
                    except Exception as e:
                        aux_err.append(("gölge kalkış kaydı", e))
            if livelog:
                try:  # öz-ölçüm kaydı yardımcı yazım: hatası yayını durdurmaz
                    if now - livelog.last >= 600 and SKIP_REASONS:
                        log.info("yayınlanmama nedenleri (son 10 dk): %s", dict(SKIP_REASONS.most_common()))
                        SKIP_REASONS.clear()
                    ts = time.time()
                    livelog.maybe_write(now, out, matched, published, dep_rows, pre,
                                        (lgbm, eng.route_stops, eng.obs) if lgbm else None, judged, raw_out)
                    if livelog.last == now:
                        log.info("öz-ölçüm kaydı %.1f sn%s", time.time() - ts,
                                 (f"; LightGBM yayını son 10 dk ortalama {sum(GBM_TIME) / len(GBM_TIME):.1f} sn/adım" if GBM_TIME else "")
                                 + (f", {GBM_SKIPPED[0]} adımda süre yüzünden atlandı" if GBM_SKIPPED[0] else ""))
                        GBM_TIME.clear()
                        GBM_SKIPPED[0] = 0
                except Exception as e:
                    aux_err.append(("öz-ölçüm kaydı", e))
            data = feed(updates, int(now + shift))
            holder.publish(now, {"/tripupdates.pb": ("application/x-protobuf", data),
                                 "/arrivals.json": ("application/json", arrivals_body(
                                     now, arrivals(out, matched, published, now, unc=unc), stale_after))})
            health.last_snapshot = now
        except Exception as e:  # tek görüntünün hatası servisi düşürmez; KeyboardInterrupt/SystemExit geçer
            # Yayın yapılmadı; motor durumu kısmen güncellenmiş olabilir (şüpheli: sonraki başarılı adıma dek kayıt yok)
            if health.step_failed(time.time(), e):
                log.exception("görüntü işlenemedi (%s), yayın güncellenmedi, döngü sonraki görüntüyle sürüyor "
                              "(art arda %d, toplam %d)", fetched.astimezone(IST).strftime("%H:%M:%S"),
                              health.loop["consecutive_errors"], health.loop["errors"])
            else:
                log.error("görüntü işlenemedi (%s, art arda %d): %s: %s", fetched.astimezone(IST).strftime("%H:%M:%S"),
                          health.loop["consecutive_errors"], type(e).__name__, e)
        else:  # görüntü işlendi ve yayınlandı: başarı sayacı, yardımcı yazımlar, periyodik kayıt
            health.step_ok()
            try:
                if not a.replay:
                    write_json_atomic(os.path.join(a.data, "state", "line_targets.json"),
                                      {"generated": time.time(), "lines": eng.line_targets(now)}, indent=None)
            except Exception as e:
                aux_err.append(("line_targets.json", e))
            try:
                tmp = os.path.join(a.data, "state", "tripupdates.pb.tmp")
                os.makedirs(os.path.dirname(tmp), exist_ok=True)
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, tmp[:-4])
            except Exception as e:
                aux_err.append(("tripupdates.pb", e))
            if aux_err:
                e = aux_err[0][1]
                if health.aux_failed(time.time(), e):
                    log.warning("yardımcı yazım başarısız (%s), HTTP yayını ve motor etkilenmedi: %s", ", ".join(
                        w for w, _ in aux_err), "; ".join(f"{type(x).__name__}: {x}" for _, x in aux_err),
                        exc_info=e)
            else:
                health.aux_ok()
            log.info("%s  tahminli araç %d, eşleşen %d, yayınlanan %d (güvensiz %d), kalkış gecikmesi %d  %.1f sn  "
                     "en yüksek bellek %d MB", fetched.astimezone(IST).strftime("%H:%M"), len(out), n_match,
                     len(updates) - n_dep, n_skip, n_dep, time.time() - t0, max_rss_mb())
            last_step = 0.0 if a.replay else time.time() - t0
            if save_every and not STOP.is_set() and (last_save is None or not 0 <= now - last_save < save_every):
                if last_save is not None:
                    periodic_save(eng, deppred, state_path, shadow, health)
                last_save = now
        if a.replay and a.speed:
            time.sleep(a.speed)
        if STOP.is_set():
            break
    if STOP.is_set() and eng.now is not None:
        if health.loop["state_suspect"]:  # son adım yarıda kaldı: kısmi durum diskteki sağlam kaydın üzerine yazılmaz
            log.warning("motor durumu kaydedilmedi: son görüntü işlenemedi, durum kısmen güncellenmiş olabilir; "
                        "diskteki son sağlam kayıt korunuyor")
        else:
            save_state(eng, deppred, state_path, shadow)


def add_args(r):
    r.add_argument("--replay", help="YYYY-MM-DD: kayıtlı günü oynat (deneme)")
    r.add_argument("--start", type=int, default=8)
    r.add_argument("--end", type=int, default=24)
    r.add_argument("--warm", choices=["hour", "quick", "state", "none"], default="hour",
                   help="oynatmada ısınma: başlangıçtan önceki saat tam adımla, warm_start, kayıtlı durum (yoksa warm_start) ya da hiç")
    r.add_argument("--dep-model", default="data/derived/dep_model.txt",
                   help="kalkış gecikmesi modeli (eta dep-train --save); yoksa sadece blok kuralı")
    r.add_argument("--no-block-confirm", action="store_true", help="blokla sefer doğrulamayı kapat (karşılaştırma)")
    r.add_argument("--dep-model-mode", choices=["shadow", "publish", "off"], default="shadow",
                   help="model: sadece kayda yaz (blok kuralı yayınlar), yayınla ya da kapalı")
    r.add_argument("--dep-hist", default="data/derived/dep_hist.pkl", help="kalkış geçmiş tablosu (eta dep-history)")
    r.add_argument("--dep-hold", default="data/derived/hold_rates.json",
                   help="hat başına geç seferden sonra aynı araç oranı (live hold-rates); yoksa bugünkü canlı oran")
    r.add_argument("--departures", action="store_true",
                   help="henüz kalkmamış seferlere blok tabanlı kalkış gecikmesi yayınla (live.departures)")
    r.add_argument("--speed", type=float, default=0, help="oynatmada adımlar arası bekleme (sn)")
    r.add_argument("--shift-days", type=int, default=0)
    r.add_argument("--stale-after", type=int, default=FEED_STALE_AFTER,
                   help="sn; son filo görüntüsü bundan eskiyse yayın bayat: /tripupdates.pb boş akış, /arrivals.json "
                        "durak listesi boş ve stale=true (istemci tarifeye döner); 0: koruma kapalı. Tekrar oynatmada kapalı")
    r.add_argument("--save-state-every", type=int, default=STATE_SAVE_EVERY,
                   help="sn; motor durumu (data/state/live_engine.pkl) bu aralıkla da kaydedilir, beklenmeyen düşüşten "
                        "sonra açılış ısınmasız olsun; 0: yalnız temiz kapanışta. Tekrar oynatmada kapalı")
    r.add_argument("--port", type=int, default=8090)
    r.add_argument("--host", default="127.0.0.1", help="HTTP dinleme adresi")
    r.add_argument("--correction", default="data/derived/correction.pkl",
                   help="Seviye 3 düzeltme tablosu (eta build-correction); yoksa düzeltme yok")
    r.add_argument("--gbm", default="data/derived/gbm.txt",
                   help="Seviye 3 LightGBM (eta gbm-train --out); gölge: tahmini sadece öz-ölçüm kaydına yazılır")
    r.add_argument("--gbm-mode", choices=["shadow", "publish"], default="shadow",
                   help="LightGBM: sadece öz-ölçüm kaydına (gölge) ya da yayında (Seviye 2 yerine; kaçırtma düzeltmesi üstünde)")
    r.add_argument("--asym", default="data/derived/asym.json",
                   help="kaçırtma düzeltmesi (eta build-asym): gösterilen süre, otobüs söylenenden 1+ dk erken gelme "
                        "oranı kovada en fazla %%10 olacak kadar kısaltılır; boş: kapalı")
    r.add_argument("--uncertainty", default="data/derived/uncertainty.pkl",
                   help="belirsizlik tablosu (eta build-uncertainty); arrivals.json'a eta_lo/eta_hi ekler")
    r.add_argument("--priors", help="priors.pkl (yalnızca yaş izlemesi; tabloya gömülü); varsayılan "
                                    "<data>/derived/priors.pkl, boş: izlenmez")
    r.add_argument("--log-dir", default="data/derived/live_log",
                   help="öz-ölçüm kaydı (boş: kapalı); ertesi gün live selfcheck ile ölçülür")
    r.add_argument("--data", default="data")
    r.add_argument("--table", help="hazır segment tablosu (eta build-table çıktısı); yoksa --train-passings'ten kurulur")
