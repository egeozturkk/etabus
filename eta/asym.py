"""Kaçırtma düzeltmesi: gösterilen kalan süre, otobüsün söylenenden erken toleransından fazla erken gelme
("kaçırttı") oranı her kovada en fazla CAP olacak kadar kısaltılır; bunu sağlayan kaydırmalar içinde pencereye
(erken toleransı ile geç toleransı arası) düşme oranı en yüksek olan seçilir.

Pencere (tolerances): 10 dk'ya kadar −1/+3 dk; uzun ufukta gösterilen sürenin %10'u, erken en fazla 3, geç en fazla
5 dk (50 dk'da −3/+5). Sabit −1/+3 uzun ufukta anlamsız katıydı (45–60 dk tahminlerin %19'u "doğru"; kaçırtmayı %10'da
tutmak için 52 dk'lık tahmin 6 dk kısaltılıyor, fazladan bekleme medyan 5,9 dk); o ufukta tahmin otobüs yaklaştıkça
güncellenir. Sınırlı pencereyle 45–60 dk kısaltma 6,0 → 3,9 dk, bekleme medyan 3,8 dk; 10 dk'ya kadar değişiklik yok.

Neden: yolcu için otobüsü kaçırmak birkaç dakika fazla beklemekten çok daha kötü. 30–31 Ekim (Seviye 2, yayınlanan
tahminler): tahminlerin %28'inde otobüs söylenenden 1+ dk erken geliyordu. Bir günle öğrenip öbüründe test: kaçırttı
%28 → %7, −1/+3 içinde %59 → %61, 3 dk'dan geç gelen %13 → %31, ort. mutlak hata 2,4 → 3,2 dk. Kaçırtmayı 3 kat
cezalandırmak %5 / 3,6 dk; 5 kat uzun ufukta süreyi yarıya indiriyordu (anlamsız).

Biçim: kova başına (f, c), gösterilen' = f·gösterilen − c; uygulamada kısaltma miktarı kova merkezleri arasında
doğrusal, sonra sıra korunur (bir sonraki durak öncekinden erken gösterilmez). Kova, çalışma anında bilinen
gösterilen süreye göre (gerçeğe göre değil). Öğrenme Seviye 2 tahmininden (kayıttaki t_raw).

Okul tatili ayrımı (select_days; tablo gün tipini bilmiyor): tablo, kullanılacağı günün (gece işinde bugün) türüne
göre kurulur; kural simetrik: hafta sonu günleri her zaman kalır, yalnız karşı türün hafta içi günleri dışlanır. Okul
günü → okul tatili hafta içi günleri dışlanır; okul tatili → okul hafta içi günleri dışlanır; hafta sonu → ayrım yok
(bütün günler). Aynı türden MIN_KIND_DAYS hafta içi günden az veri varsa (kovaya giren örneği olmayan gün sayılmaz)
ya da seçim bir kovayı MIN_ROWS altına düşürüyorsa bütün günlere geri düşülür. Takvim (ref/takvim.csv) yoksa,
geçersizse (başlık eksik ya da yinelenen, CSV yapısı ya da alan sayısı bozuk, okul günü türünü etkileyen satır
bozuk) ya da hedef/pencere günü kapsamının (ilk okul döneminin başı – son tanımlı okul döneminin sonu) dışındaysa gün türü "bilinmiyor": UYARI ile bütün günler; kapsam
dışındaki hafta içi gün hiçbir zaman tatil ya da okul sayılmaz. Gerekçe: 16–20 Kasım 2026 ara tatilinde otobüsler okul saatlerinde %5–10
hızlı, yayınlanan kaçırtma %5,4 → %9,8–13,9; tatil günleri okul günü tablosuna girerse tatil bitince gereksiz kısaltır
(bekletir). Tatilde yalnız tatil günleriyle kurulan tablo (hafta sonu olmadan) 17 Kasım'da kaçırtmayı %5,5'e
indiriyor ama 3 dk'dan geç %22,9; hafta sonlarıyla %7,4 / %18,4 (önceki tablo %9,8 / %14,7).
"""
import bisect
import csv
import json
import logging
import os
from datetime import date, timedelta

CAP = 0.10


def tolerances(shown):
    """Gösterilen kalan süre (sn) → (erken, geç) tolerans sn: otobüs bundan fazla erken gelirse kaçırttı, fazla geç
    gelirse bekletti."""
    return min(max(60.0, 0.1 * shown), 180.0), min(max(180.0, 0.1 * shown), 300.0)
BUCKETS = [(0, 120), (120, 300), (300, 600), (600, 900), (900, 1200), (1200, 1800), (1800, 2700), (2700, 3600)]
FACTORS = [f / 100 for f in range(70, 106, 2)]
SHIFTS = (0, 15, 30, 45, 60, 90, 120, 180, 240)
MIN_ROWS = 500  # kovada bundan az örnek varsa kaydırma yok
SINCE = "2026-10-25"  # Seviye 2 bayatlık düzeltmesi (24 Ekim) öncesi kayıtlardan öğrenilmez
MAX_ROWS = 200000  # kova başına (öğrenme süresi)
CALENDAR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ref", "takvim.csv")
# Takvimde okulların kapalı olduğu türler; hafta içine denk gelen günleri "okul tatili". okul_donemi dışındaki hafta içi
# (yaz) da okul tatili. Arife yarım gün: okul günü sayılır.
SCHOOL_OFF = ("ara_tatil", "yariyil_tatili", "resmi_tatil", "dini_bayram", "kopru")
# Tablonun kullanılacağı günün türünden (okul günü / okul tatili) en az bu kadar hafta içi gün yoksa bütün günler
# kullanılır. Gece işinin LightGBM yayınında tabloyu kurmak için beklediği en az gün sayısıyla aynı (served_asym:
# since günü + 1 gün). 9–17 Kasım 2026 kayıtlarında gün başına kova başına 16–100 bin örnek (kesintili 13 Kasım
# 3,6–19 bin); MIN_ROWS ayrıca denetlenir.
MIN_KIND_DAYS = 2
CALENDAR_FIELDS = ("baslangic", "bitis", "tur")  # zorunlu başlıklar
# Takvimde bilinen türler; okul günü türünü etkilemeyenler (CALENDAR_IGNORED) bozuksa takvim yine geçerli sayılır
CALENDAR_IGNORED = ("arife", "ramazan", "arsiv_ornegi")
CALENDAR_KINDS = ("okul_donemi",) + SCHOOL_OFF + CALENDAR_IGNORED
log = logging.getLogger("eta.asym")


def _bucket(s):
    for i, (lo, hi) in enumerate(BUCKETS):
        if lo <= s < hi:
            return i
    return None


def fit_bucket(rows, cap=CAP, early=60.0, late=180.0):
    """rows: [(gösterilen sn, gerçek sn)] → (f, c, kaçırttı, pencere içi) ya da None. Her f için d = gerçek − f·gösterilen
    sıralanır; c için kaçırttı = d < −early − c, pencere içi = −early − c ≤ d ≤ late − c (ikili aramayla)."""
    if len(rows) < MIN_ROWS:
        return None
    if len(rows) > MAX_ROWS:
        step = len(rows) / MAX_ROWS
        rows = [rows[int(i * step)] for i in range(MAX_ROWS)]
    n = len(rows)
    best, fallback = None, None
    for f in FACTORS:
        d = sorted(a - f * s for s, a in rows)
        for c in SHIFTS:
            lo = bisect.bisect_left(d, -early - c)
            e = lo / n
            hit = (bisect.bisect_right(d, late - c) - lo) / n
            cand = (f, c, e, hit)
            if fallback is None or e < fallback[2]:
                fallback = cand
            if e <= cap and (best is None or hit > best[3]):
                best = cand
    return best or fallback


def build(rows, cap=CAP):
    """rows: [(tahmin anı, gösterilen sn, gerçek sn)] (eta.correction.rows_from_live_log) → tablo."""
    per = [[] for _ in BUCKETS]
    for _, s, a in rows:
        b = _bucket(s)
        if b is not None:
            per[b].append((s, a))
    out = []
    for (lo, hi), v in zip(BUCKETS, per):
        r = fit_bucket(v, cap, *tolerances((lo + hi) / 2))
        out.append({"lo": lo, "hi": hi, "n": len(v), **({"f": r[0], "c": r[1], "early": round(r[2], 3),
                                                         "hit": round(r[3], 3)} if r else {})})
    return {"cap": cap, "window": "tolerances(gösterilen): 10 dk'ya kadar −1/+3, sonra %10, en fazla −3/+5 dk",
            "buckets": out}


def school_calendar(path=CALENDAR):
    """ref/takvim.csv → takvim sözlüğü: status ("ok" | "unknown": dosya yok ya da okul dönemi yok | "invalid": başlık
    (zorunlu ad eksik ya da yinelenen ad), CSV yapısı (kapanmamış tırnak vb.; strict okuma), alan sayısı başlıktan
    farklı bir satır ya da okul günü türünü etkileyen bir satır bozuk), reason, okul dönemleri `terms` [(başlangıç,
    bitiş)], okul tatili günleri `off`, kapsam `start`–`end` (ilk okul döneminin başı – son tanımlı okul döneminin sonu), reddedilen satırlar
    `rejected` [(satır no, neden)]. Reddedilen satırlar ve geçersiz takvim günlüğe (WARNING) yazılır. Okul günü türünü
    etkilemeyen bir satır (arife, ramazan, arşiv örneği) bozuksa yalnız reddedilir; takvim geçerli kalır."""
    cal = {"status": "ok", "reason": None, "terms": [], "off": set(), "start": None, "end": None, "rejected": []}

    def bad(status, reason):
        cal.update(status=status, reason=reason)
        log.warning("takvim %s: %s (%s); okul günü / tatil ayrımı yapılmıyor", path,
                    "güvenilmez" if status == "invalid" else "kullanılamıyor", reason)
        return cal
    try:
        with open(path, newline="", encoding="utf-8") as f:
            rd = csv.reader(f, strict=True)  # kapanmamış tırnak, tırnaktan sonra ayraçsız alan: csv.Error
            try:
                head = next(rd, None) or []
                missing = [k for k in CALENDAR_FIELDS if k not in head]
                if missing:
                    return bad("invalid", f"başlıkta {', '.join(missing)} yok (başlık: {','.join(head)})")
                dup = sorted({k for k in head if head.count(k) > 1})
                if dup:
                    return bad("invalid", f"başlıkta yinelenen ad: {', '.join(dup)} (başlık: {','.join(head)})")
                rows = [(rd.line_num, r) for r in rd if r]  # boş satır atlanır
            except csv.Error as e:
                return bad("invalid", f"CSV yapısı bozuk, satır {rd.line_num}: {e}")
    except (OSError, UnicodeDecodeError) as e:
        return bad("unknown", f"okunamadı: {e}")
    for line, fields in rows:
        if len(fields) != len(head):  # sütunlar kaymış olabilir: türü ne olursa olsun takvim güvenilmez
            why = f"alan sayısı {len(fields)}, başlıkta {len(head)}"
            cal["rejected"].append((line, why))
            log.warning("takvim %s satır %d reddedildi: %s (%s)", path, line, why, ",".join(fields))
            if cal["status"] == "ok":
                cal.update(status="invalid", reason=f"satır {line}: {why}")
            continue
        r = dict(zip(head, fields))
        tur = r.get("tur")
        try:
            a, b = date.fromisoformat(r["baslangic"]), date.fromisoformat(r["bitis"])
            why = None if b >= a else "bitiş başlangıçtan önce"
        except (TypeError, ValueError):
            why = "tarih bozuk ya da eksik"
        if why is None and tur not in CALENDAR_KINDS:
            why = f"bilinmeyen tür {tur!r}"
        if why:
            cal["rejected"].append((line, why))
            log.warning("takvim %s satır %d reddedildi: %s (%s)", path, line, why,
                        ",".join("" if v is None else str(v) for k, v in r.items() if k is not None))
            if tur not in CALENDAR_IGNORED:  # okul günü türünü etkileyebilir (dönem, tatil ya da türü belirsiz)
                if cal["status"] == "ok":
                    cal.update(status="invalid", reason=f"satır {line}: {why}")
            continue
        if tur == "okul_donemi":
            cal["terms"].append((a, b))
        elif tur in SCHOOL_OFF:
            cal["off"].update(a + timedelta(days=i) for i in range((b - a).days + 1))
    if cal["status"] == "invalid":
        log.warning("takvim %s güvenilmez (%s); okul günü / tatil ayrımı yapılmıyor", path, cal["reason"])
        return cal
    if not cal["terms"]:
        return bad("unknown", "takvimde okul dönemi (okul_donemi) yok")
    cal["start"], cal["end"] = min(a for a, _ in cal["terms"]), max(b for _, b in cal["terms"])
    return cal


def day_kind(d, cal):
    """'hafta_sonu', 'tatil' (okul tatili: hafta içi, takvimde tatil ya da iki okul dönemi arası), 'okul' ya da
    'bilinmiyor' (hafta içi; takvim yok, geçersiz ya da gün kapsamın dışında — tatil/okul sayılmaz)."""
    if d.weekday() >= 5:
        return "hafta_sonu"
    if not cal or cal["status"] != "ok" or not cal["start"] <= d <= cal["end"]:
        return "bilinmiyor"
    if d in cal["off"] or not any(a <= d <= b for a, b in cal["terms"]):
        return "tatil"
    return "okul"


def calendar_state(cal, days):
    """Seçim için takvim durumu: ("ok" | "unknown" | "invalid", neden ya da None). days: hedef ve pencere günleri;
    kapsam dışındaki hafta içi günler "unknown"."""
    if not cal:
        return "unknown", "takvim yok"
    if cal["status"] != "ok":
        return cal["status"], cal["reason"]
    out = [d for d in days if d.weekday() < 5 and not cal["start"] <= d <= cal["end"]]
    if out:
        return "unknown", (f"kapsam dışı hafta içi gün: {', '.join(d.isoformat() for d in out)} (takvim "
                           f"{cal['start'].isoformat()} – {cal['end'].isoformat()})")
    return "ok", None


def bucket_counts(rows):
    n = [0] * len(BUCKETS)
    for _, s, _ in rows:
        b = _bucket(s)
        if b is not None:
            n[b] += 1
    return n


def select_days(counts, target, cal):
    """counts: {gün (date): kova başına örnek sayısı}; target: tablonun kullanılacağı gün; cal: school_calendar().
    → (kullanılacak günler (sıralı), meta). Kural modül açıklamasında; meta tablo dosyasına `day_selection` olarak
    yazılır. Aynı tür gün eşiğine yalnız kovaya giren en az bir örneği olan günler sayılır. Gün türü bilinmiyorsa
    (takvim yok, geçersiz ya da hedef/pencere günü kapsam dışı) bütün günler, rule "hepsi (takvim)"."""
    days = sorted(counts)
    kind = day_kind(target, cal)
    kinds = {d: day_kind(d, cal) for d in days}
    state, state_note = calendar_state(cal, [target] + days)
    meta = {"target": target.isoformat(), "target_kind": kind, "calendar": state, "calendar_note": state_note,
            "min_kind_days": MIN_KIND_DAYS}
    if kind == "hafta_sonu":
        use, rule, why = days, "hepsi", "hedef gün hafta sonu: okul/tatil ayrımı yok"
    elif state != "ok":
        use, rule, why = days, "hepsi (takvim)", f"UYARI: gün türü bilinmiyor, takvim {state}: {state_note}"
    else:
        same = [d for d in days if kinds[d] == kind]
        usable = [d for d in same if sum(counts[d]) > 0]
        other = "tatil" if kind == "okul" else "okul"
        use = [d for d in days if kinds[d] != other]  # simetrik: karşı türün hafta içi günleri dışlanır
        rule, why = kind, None
        if len(usable) < MIN_KIND_DAYS:
            why = f"aynı türden {len(usable)} hafta içi gün (< {MIN_KIND_DAYS})"
            if len(usable) < len(same):
                why += f"; örneksiz gün sayılmadı: {', '.join(d.isoformat() for d in same if d not in usable)}"
        else:
            tot = [sum(counts[d][i] for d in days) for i in range(len(BUCKETS))]
            sel = [sum(counts[d][i] for d in use) for i in range(len(BUCKETS))]
            thin = [f"{BUCKETS[i][0] // 60}-{BUCKETS[i][1] // 60} dk {sel[i]}" for i in range(len(BUCKETS))
                    if sel[i] < MIN_ROWS <= tot[i]]
            if thin:
                why = f"seçimde kova MIN_ROWS ({MIN_ROWS}) altında: {', '.join(thin)}"
        if why:
            use, rule = days, "hepsi (geri düşüş)"
    used = set(use)
    meta.update(rule=rule, note=why, used=[d.isoformat() for d in use],
                excluded=[d.isoformat() for d in days if d not in used],
                kinds={d.isoformat(): kinds[d] for d in days})
    return use, meta


def save(table, path):
    with open(path + ".tmp", "w") as f:
        json.dump(table, f, indent=1)
    os.replace(path + ".tmp", path)


def load(path):
    with open(path) as f:
        t = json.load(f)
    # kısaltma miktarı kova merkezinde: s − (f·s − c)
    pts = [((b["lo"] + b["hi"]) / 2, b.get("f", 1.0), b.get("c", 0)) for b in t["buckets"]]
    return [(m, m - (f * m - c)) for m, f, c in pts]


def cut(table, shown):
    """Gösterilen süreden düşülecek sn (kova merkezleri arasında doğrusal, uçlarda sabit; kısa sürede orantılı)."""
    xs = [p[0] for p in table]
    if shown <= xs[0]:
        return table[0][1] * shown / xs[0]
    if shown >= xs[-1]:
        return table[-1][1]
    i = bisect.bisect_right(xs, shown) - 1
    w = (shown - xs[i]) / (xs[i + 1] - xs[i])
    return (1 - w) * table[i][1] + w * table[i + 1][1]


def apply(table, pred, now):
    """pred: [(sıra, durak, zaman)] → kısaltılmış (sıra korunur)."""
    out, last = [], now
    for i, stop, t in pred:
        s = t - now
        t2 = now + max(s - cut(table, s), 0)
        last = max(last, t2)
        out.append((i, stop, last))
    return out
