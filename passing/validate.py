"""Durak geçiş zamanlarının dolaylı doğrulaması (gerçek durak geçiş kaydı yok).

1. Seyreltme: izdeki konumların yarısı atılır (~120 sn aralık), geçişler yeniden hesaplanır ve tam izle
   (~60 sn) karşılaştırılır. Bu, 120 sn'de ara değer hatasıdır; 60 sn'deki gerçek hata bundan küçüktür.
   Hat çağrıları bağımsız test olamaz: konumları filoyla aynı GPS kaynağından (%96'sı ±5 sn aynı an).
2. Uçlar: ilk durak geçişi ile arşivdeki görev başlangıcı, son durak geçişi ile görev bitişi.
"""
import collections
import statistics
from datetime import datetime

from matching.fleet import IST

from matching.history import task_windows

from .compute import PAD, passings, project_track, ts


def q(v, ps=(50, 75, 90, 95)):
    if len(v) < 20:
        return "az örnek"
    qs = statistics.quantiles(v, n=100)
    return " ".join(f"p{p} {qs[p - 1]:.0f}" for p in ps)


def validate(tasks, tracks, routes, route_stops, sample=5):
    thin_err = collections.defaultdict(list)
    start_d, end_d = [], []
    for n, (r, a, b, fix) in enumerate(task_windows(tasks)):
        if n % sample or fix:  # düzeltilmiş görevlerde kayıtlı başlangıç/bitiş yok: kıyas yapılamaz
            continue
        code, k = r.get("SGUZERGAHKODU"), r.get("SKAPINUMARA")
        rs, route = route_stops.get(code), routes.get(code)
        if not rs or route is None or k not in tracks:
            continue
        pts = [p for p in tracks[k] if a - PAD <= p[0] <= b + PAD]
        full = passings(project_track(route, pts), rs["stops"])
        if not full:
            continue
        stops = rs["stops"]
        if full[0][0] == 0:
            start_d.append((full[0][3] - a) / 60)
        if full[-1][0] == len(stops) - 1:
            end_d.append((full[-1][3] - b) / 60)
        thin = {p[0]: p[3] for p in passings(project_track(route, pts[::2]), stops)}
        hour = datetime.fromtimestamp(a, IST).hour
        band = "zirve" if hour in (7, 8, 17, 18, 19) else "diğer"
        for seq, _, _, t, gap in full:
            if seq in thin and gap <= 90 and 0 < seq < len(stops) - 1:
                e = abs(thin[seq] - t)
                thin_err["hepsi"].append(e)
                thin_err[band].append(e)
    print("1) Seyreltme testi: 120 sn aralıkla geçiş zamanı hatası (sn, mutlak):")
    for k in ("hepsi", "zirve", "diğer"):
        print(f"   {k:6} {len(thin_err[k]):7} geçiş  {q(thin_err[k])}")
    print("2) Uçlar (dk; pozitif = geçiş arşiv zamanından sonra):")
    print(f"   ilk durak − görev başlangıcı: {len(start_d)} görev  "
          f"medyan {statistics.median(start_d):+.1f}  {q([abs(x) for x in start_d])} (mutlak)")
    print(f"   son durak − görev bitişi:     {len(end_d)} görev  "
          f"medyan {statistics.median(end_d):+.1f}  {q([abs(x) for x in end_d])} (mutlak)")
