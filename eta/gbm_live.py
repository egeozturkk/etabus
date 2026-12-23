"""Seviye 3 LightGBM canlıda: eta.gbm_features girdileri motorun o anki durumundan (standart kütüphane; model
eta.trees ile, lightgbm'siz).

Tanımlar eğitimdekiyle aynı: aracın OWN_LAG önce bilinen son geçişi, oradan hedefe kalan durak ve metre, bu seferdeki
ortalama hızı, kalan yolun parçalarında son RECENT_WINDOW içindeki son gözlemler (motor sadece etiketli araçlardan
gözlem tutar; 23 Ekim ölçümünde bu kısıt 40–60 dk hatasını sadece 0,02–0,03 dk artırdı). Fark: canlıda gözlem
"bilinme" anıyla tutulur (eğitimde geçiş + KNOWN_LAG).
"""
import math
from datetime import datetime

from matching.fleet import IST

from .correction import MIN_SHOWN
from .gbm_features import DTYPE, OWN_LAG, RECENT_WINDOW
from .priors import day_type
from .trees import Model

NA = math.nan
LOG_FEATURES = ["shown", "hour", "dtype", "weekday", "n_ahead", "dist_ahead", "last_age", "own_speed", "recent_share",
                "recent_time", "recent_speed", "recent_ratio", "own_ratio", "own_ratio_10"]  # gölge kaydının sütunları
OWN_LAST = 10  # own_ratio_10: aracın son bu kadar segmenti
PUBLISH_HORIZON = 3600  # sn; yayın modunda LightGBM bu kadarına kadar (eğitim verisi 60 dk'ya kadar)


def own_ratios(known, stops, table, line):
    """Bu seferin bilinen ardışık geçişlerinden gerçek süre / tablo süresi: (bütün sefer, son OWN_LAST segment)."""
    parts = []
    for (s1, _, t1), (s2, _, t2) in zip(known, known[1:]):
        if s2 == s1 + 1 and t2 > t1:
            a, b = stops[s1], stops[s2]
            exp = table.seg_time(a[0], b[0], max(b[2] - a[2], 1.0), line, t1)[0]
            if exp > 0:
                parts.append((t2 - t1, exp))
    if not parts:
        return NA, NA
    last = parts[-OWN_LAST:]
    return (round(sum(p[0] for p in parts) / sum(p[1] for p in parts), 3),
            round(sum(p[0] for p in last) / sum(p[1] for p in last), 3))


class LiveGBM:
    def __init__(self, path, threads=1):
        self.model = Model(path)
        self.fn = self.model.compile()
        self.features = self.model.features
        self._day = None
        self.threads = threads
        try:  # varsa lightgbm (C) ile toplu tahmin: VM'de satır başına ~25 µs (saf Python ~150 µs); sonuç aynı
            import lightgbm
            import numpy
            self.booster, self._np = lightgbm.Booster(model_file=path), numpy
        except Exception:  # kütüphane yok ya da model okunamadı: saf Python ağaçlar
            self.booster = None
        self.engine = "lightgbm" if self.booster is not None else "saf Python"

    def predict_many(self, xs):
        """xs: girdi dizileri (self.features sırasıyla) → LightGBM düzeltmeleri (sn)."""
        if not xs:
            return []
        if self.booster is not None:
            return self.booster.predict(self._np.array(xs, dtype=float), num_threads=self.threads).tolist()
        return [self.fn(x) for x in xs]

    def rows(self, v, stops, obs, now, horizon=None):
        """→ [(sıra, durak, Seviye 2 varış, LightGBM varış, girdiler {ad: değer})]; bkz. features."""
        feats = self.features_of(v, stops, obs, now, horizon)
        idx = [j for j, r in enumerate(feats) if r[3] >= MIN_SHOWN]
        tg = dict(zip(idx, self.predict_many([feats[j][4] for j in idx])))
        return [(seq, stop, t, t + tg[j] if j in tg else t, f) for j, (seq, stop, t, shown, x, f) in enumerate(feats)]

    def features_of(self, v, stops, obs, now, horizon=None):
        """v: motor çıktısının bir aracı (hat, güzergah, [(sıra, durak, Seviye 2 varış)], ..., geçilenler);
        stops: güzergahın durak dizisi [(durak, ..., metre, ...)]; obs: live.engine.LiveObs.
        → [(sıra, durak, Seviye 2 varış, gösterilen süre, girdi dizisi, girdiler {ad: değer})] (shown < 30 sn hariç).
        horizon: Seviye 2 varışı now + horizon'dan sonra olan ilk durakta durur (varışlar sıra boyunca artar)."""
        lt = datetime.fromtimestamp(now, IST)
        if self._day != lt.date():
            self._day, self._dtype = lt.date(), DTYPE.get(day_type(lt.date()), 0)
        base = {"hour": round(lt.hour + lt.minute / 60, 3), "dtype": self._dtype, "weekday": lt.weekday()}
        known = [p for p in v[7] if p[2] <= now - OWN_LAG]
        cur = known[-1] if known else None
        base["own_ratio"], base["own_ratio_10"] = own_ratios(known, stops, obs.table, v[0])
        if cur is not None:
            cs, m_cur = cur[0], stops[cur[0]][2]
            dm = m_cur - stops[known[0][0]][2]
            own = dm / (cur[2] - known[0][2]) if len(known) > 1 and cur[2] > known[0][2] and dm > 0 else NA
            base.update(last_age=now - cur[2], own_speed=round(own, 3) if own == own else NA)
        else:
            base.update(n_ahead=NA, dist_ahead=NA, last_age=NA, own_speed=NA, recent_share=NA, recent_time=NA,
                        recent_speed=NA, recent_ratio=NA)
        out = []
        cov_m = cov_t = 0.0
        i = cur[0] if cur is not None else None  # kalan yol bu sıraya kadar tarandı
        for seq, stop, t in v[2]:
            shown = t - now
            if horizon is not None and shown > horizon:
                break
            if cur is not None:
                if seq <= cs:
                    continue
                while i < seq:  # parça (i, i+1)
                    a, b = stops[i], stops[i + 1]
                    o = obs.last.get((a[0], b[0]))
                    if o is not None and o[0] >= now - RECENT_WINDOW:
                        cov_m += b[2] - a[2]
                        cov_t += o[1]
                    i += 1
            if shown < 30:
                continue
            f = dict(base, shown=shown)
            if cur is not None:
                total = max(stops[seq][2] - m_cur, 1.0)
                f.update(n_ahead=seq - cs, dist_ahead=round(stops[seq][2] - m_cur, 1),
                         recent_share=round(cov_m / total, 3), recent_time=cov_t if cov_m else NA,
                         recent_speed=round(cov_m / cov_t, 3) if cov_t > 0 else NA,
                         recent_ratio=round(total / (cov_m / cov_t) / shown, 3) if cov_t > 0 and cov_m > 0 else NA)
            out.append((seq, stop, t, shown, [f.get(k, NA) for k in self.features], f))
        return out

    def apply(self, v, stops, obs, now, horizon=PUBLISH_HORIZON):
        """Yayın modu, tek araç: bkz. apply_all."""
        return self.apply_all({0: v}, {v[1]: {"stops": stops}}, obs, now, horizon)[0][2]

    def apply_all(self, out, route_stops, obs, now, horizon=PUBLISH_HORIZON):
        """Yayın modu: motor çıktısındaki bütün araçların tahminlerinde Seviye 2 varışı yerine LightGBM varışı
        (gösterilen süre horizon'dan kısa olanlarda), tek toplu tahminle; sıra korunur (bir sonraki durak öncekinden
        erken gösterilmez). Güzergahı bilinmeyen araçlar olduğu gibi kalır."""
        where, xs = {}, []  # araç → [(sıra, xs içindeki yer)]
        for k, v in out.items():
            if v[1] not in route_stops:
                continue
            w = where[k] = []
            for seq, _, _, shown, x, _ in self.features_of(v, route_stops[v[1]]["stops"], obs, now, horizon):
                if shown >= MIN_SHOWN:
                    w.append((seq, len(xs)))
                    xs.append(x)
        corr = self.predict_many(xs)
        res = {}
        for k, v in out.items():
            if k not in where:
                res[k] = v
                continue
            d = {seq: corr[j] for seq, j in where[k]}
            pred, last = [], now
            for i, stop, t in v[2]:
                last = max(last, t + d[i] if i in d else t)
                pred.append((i, stop, last))
            res[k] = v[:2] + (pred,) + v[3:]
        return res
