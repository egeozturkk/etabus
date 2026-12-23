"""1 yıllık arşivde takvim, mevsim, yağmur/kar ve trafik indeksinin sefer süresine etkisi.

Girdi: build_hourly.py çıktıları, ERA5 nokta serileri (data/weather/era5/*.zip), İBB trafik indeksi
(data/traffic/ti_400_H.json), ref/takvim.csv.

"Sapma": bir saatin log-oranı eksi aynı bölge × haftagünü × saatin ±14 gündeki medyanı. Böylece mevsim ve
haftalık düzen çıkarılmış olur; geriye o saate özgü etki (yağmur, olay, tatil) kalır.
"""
import collections
import csv
import glob
import io
import json
import math
import statistics
import zipfile
from datetime import date, datetime, timedelta

H = "data/derived/hourly_ratio.csv"
PEAK = lambda wd, h: wd < 5 and (7 <= h < 10 or 16 <= h < 20)


def pct(x):
    return f"{(math.exp(x) - 1) * 100:+.1f}%"


def load():
    rows = {}
    for r in csv.DictReader(open(H)):
        d = r["date"]
        rows[(d, int(r["hour"]), r["region"])] = (int(r["n"]), float(r["mean_log_ratio"]))
    return rows


def load_calendar():
    cal = collections.defaultdict(set)
    for r in csv.DictReader(open("ref/takvim.csv")):
        a, b = date.fromisoformat(r["baslangic"]), date.fromisoformat(r["bitis"])
        for i in range((b - a).days + 1):
            cal[(a + timedelta(days=i)).strftime("%Y%m%d")].add(r["tur"])
    return cal


def load_era5():
    out = {}
    for z in glob.glob("data/weather/era5/*.zip"):
        name = z.split("/")[-1].split("_")[0]
        with zipfile.ZipFile(z) as zf:
            for f in zf.namelist():
                for r in csv.DictReader(io.TextIOWrapper(zf.open(f), "utf-8")):
                    t = datetime.fromisoformat(r["valid_time"]) + timedelta(hours=3)  # UTC → İstanbul
                    out[(name, t.strftime("%Y%m%d"), t.hour)] = (float(r["tp"]) * 1000, float(r["t2m"]) - 273.15)
    return out


def deviations(rows, min_n=30):
    """(tarih, saat, bölge) → sapma; aynı bölge × haftagünü × saat, ±14 gün medyanından fark."""
    by = collections.defaultdict(list)
    for (d, h, reg), (n, v) in rows.items():
        if n >= min_n:
            wd = date(int(d[:4]), int(d[4:6]), int(d[6:])).weekday()
            by[(reg, wd, h)].append((d, v))
    dev = {}
    for (reg, wd, h), lst in by.items():
        lst.sort()
        ds = [datetime.strptime(d, "%Y%m%d") for d, _ in lst]
        for i, (d, v) in enumerate(lst):
            ref = [lst[j][1] for j in range(len(lst)) if j != i and abs((ds[j] - ds[i]).days) <= 14]
            if len(ref) >= 2:
                dev[(d, h, reg)] = v - statistics.median(ref)
    return dev


def main():
    rows = load()
    cal = load_calendar()
    days = sorted({d for d, _, _ in rows})
    print(f"{len(days)} gün, {len(rows)} saat×bölge\n")

    # 1) Özel gün tespiti: görev sayısı, aynı haftagününün ±3 hafta medyanından sapma
    print("1) Görev sayısı olağandan %8+ sapan günler ve takvim karşılığı:")
    daily = {r["date"]: r for r in csv.DictReader(open("data/derived/daily_counts.csv"))}
    for d in days:
        wd = int(daily[d]["weekday"])
        dt = datetime.strptime(d, "%Y%m%d")
        ref = [int(daily[x]["T"]) for x in daily
               if int(daily[x]["weekday"]) == wd and x != d and abs((datetime.strptime(x, "%Y%m%d") - dt).days) <= 21]
        if ref:
            r = int(daily[d]["T"]) / statistics.median(ref) - 1
            if abs(r) >= 0.08:
                print(f"   {d} {'PztSalÇarPerCumCmtPaz'[wd * 3:wd * 3 + 3]} {r:+.0%}  takvim: {sorted(cal.get(d, [])) or '—'}")
    missing = [k for k in sorted(cal) if days[0] <= k <= days[-1] and cal[k] & {"resmi_tatil", "dini_bayram"}
               and abs(int(daily[k]["T"]) / statistics.median(
                   [int(daily[x]["T"]) for x in daily if daily[x]["weekday"] == daily[k]["weekday"] and x != k
                    and abs((datetime.strptime(x, "%Y%m%d") - datetime.strptime(k, "%Y%m%d")).days) <= 21]) - 1) < 0.08]
    print(f"   takvimde tatil ama görev sayısı olağan: {missing or 'yok'}")

    # 2) Ay bazında hafta içi zirve, şehir geneli (log-oran ortalaması)
    print("\n2) Hafta içi zirve (07–10, 16–20) sefer süresi, yıllık medyana göre, aya göre:")
    month = collections.defaultdict(list)
    for (d, h, reg), (n, v) in rows.items():
        wd = date(int(d[:4]), int(d[4:6]), int(d[6:])).weekday()
        if reg == "sehir" and PEAK(wd, h) and not cal.get(d, set()) & {"resmi_tatil", "dini_bayram", "arife"}:
            month[d[:6]].append(v)
    for m in sorted(month):
        print(f"   {m[:4]}-{m[4:]}: {pct(statistics.mean(month[m]))}")

    # 3) Takvim türleri: hafta içi zirve
    print("\n3) Hafta içi zirve, takvim türüne göre (aynı ayın olağan hafta içi günlerine göre):")
    base_m = {m: statistics.mean(v) for m, v in month.items()}
    kinds = collections.defaultdict(list)
    for (d, h, reg), (n, v) in rows.items():
        wd = date(int(d[:4]), int(d[4:6]), int(d[6:])).weekday()
        if reg != "sehir" or not PEAK(wd, h) or d[:6] not in base_m:
            continue
        c = cal.get(d, set())
        k = ("dini bayram" if "dini_bayram" in c else "resmî tatil" if "resmi_tatil" in c else "arife" if "arife" in c
             else "yarıyıl tatili" if "yariyil_tatili" in c else "ara tatil" if "ara_tatil" in c
             else "Ramazan" if "ramazan" in c else "okul dönemi" if "okul_donemi" in c else "yaz (okul yok)")
        kinds[k].append(v - base_m[d[:6]] if k not in ("okul dönemi", "yaz (okul yok)") else v)
    for k, v in sorted(kinds.items(), key=lambda x: -len(x[1])):
        print(f"   {k:16} {len(v):5} saat  {pct(statistics.mean(v))}")

    # 4) Yağmur / kar: bölge saatinin sapması, o bölgenin ERA5 yağışına göre
    era = load_era5()
    dev = deviations({k: v for k, v in rows.items() if k[2] != "sehir"})
    print(f"\n4) Yağış (ERA5, aynı bölge ve saat) ve sefer süresi sapması — mevsim/haftalık düzen çıkarılmış ({len(dev)} saat):")
    bins = collections.defaultdict(list)
    for (d, h, reg), x in dev.items():
        w = era.get((reg, d, h))
        if not w:
            continue
        tp, t2m = w
        wd = date(int(d[:4]), int(d[4:6]), int(d[6:])).weekday()
        peak = "zirve" if PEAK(wd, h) else "diğer"
        b = ("kar (≥0,5 mm, ≤1 °C)" if tp >= 0.5 and t2m <= 1 else "kuru" if tp < 0.1 else "hafif (0,1–1 mm)" if tp < 1
             else "orta (1–3 mm)" if tp < 3 else "kuvvetli (≥3 mm)")
        bins[(peak, b)].append(x)
    for peak in ("zirve", "diğer"):
        for b in ("kuru", "hafif (0,1–1 mm)", "orta (1–3 mm)", "kuvvetli (≥3 mm)", "kar (≥0,5 mm, ≤1 °C)"):
            v = bins.get((peak, b), [])
            if v:
                print(f"   {peak:6} {b:22} {len(v):6} saat  {pct(statistics.mean(v))}")

    # 5) Trafik indeksi: şehir geneli sapma ↔ indeks sapması, döneme göre
    ti = {r["TrafficIndexDate"][:13]: r["TrafficIndex"] for r in json.load(open("data/traffic/ti_400_H.json"))}
    city = {k: v for k, v in rows.items() if k[2] == "sehir"}
    cdev = deviations(city)
    tib = collections.defaultdict(list)
    for (d, h, _), (n, v) in city.items():
        k = f"{d[:4]}-{d[4:6]}-{d[6:]}T{h:02d}"
        if k in ti:
            wd = date(int(d[:4]), int(d[4:6]), int(d[6:])).weekday()
            tib[(wd, h)].append((d, ti[k]))
    tidev = {}
    for (wd, h), lst in tib.items():
        for d, x in lst:
            dt = datetime.strptime(d, "%Y%m%d")
            ref = [y for dd, y in lst if dd != d and abs((datetime.strptime(dd, "%Y%m%d") - dt).days) <= 14]
            if len(ref) >= 2:
                tidev[(d, h)] = x - statistics.median(ref)
    print("\n5) Trafik indeksi sapması ↔ sefer süresi sapması (şehir geneli), döneme göre:")
    groups = collections.defaultdict(lambda: ([], []))
    for (d, h, _), y in cdev.items():
        if (d, h) not in tidev:
            continue
        c = cal.get(d, set())
        g = "okul dönemi" if "okul_donemi" in c and not c & {"yariyil_tatili", "ara_tatil"} else "okul yok"
        for gg in (g, "hepsi"):
            groups[gg][0].append(tidev[(d, h)])
            groups[gg][1].append(y)
    for g, (xs, ys) in groups.items():
        mx, my = statistics.mean(xs), statistics.mean(ys)
        cov = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
        r = cov / math.sqrt(sum((a - mx) ** 2 for a in xs) * sum((b - my) ** 2 for b in ys))
        slope = cov / sum((a - mx) ** 2 for a in xs)
        print(f"   {g:12} {len(xs):5} saat  korelasyon {r:.2f}  indeks +10 puan → süre {pct(10 * slope)}")


if __name__ == "__main__":
    main()
