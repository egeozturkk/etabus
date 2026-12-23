"""LightGBM metin model dosyasını (Booster.save_model) standart kütüphaneyle değerlendirir: canlı servisler
lightgbm/numpy içe aktarmadan eğitilmiş modeli kullanabilsin (eğitim ML ortamında, ~/ml-venv).

Desteklenen: sayısal bölmeler, eksik değer yönü (decision_type: bit 1 varsayılan sol, bit 2–3 eksik türü
0 yok / 1 sıfır / 2 NaN), regresyon/quantile/l1 ham skoru (yaprak değerlerinin toplamı). Kategorik bölme yok.
Doğruluk VM'de lightgbm.predict ile karşılaştırıldı.
"""
import math

ZERO = 1e-35  # LightGBM kZeroThreshold


class Tree:
    __slots__ = ("feat", "thr", "dtype", "left", "right", "leaf")

    def __init__(self, d):
        if int(d.get("num_cat", "0")) > 0:
            raise ValueError("kategorik bölme desteklenmiyor")
        self.leaf = [float(x) for x in d["leaf_value"].split()]
        if int(d["num_leaves"]) == 1:
            self.feat = []
            return
        self.feat = [int(x) for x in d["split_feature"].split()]
        self.thr = [float(x) for x in d["threshold"].split()]
        self.dtype = [int(x) for x in d["decision_type"].split()]
        self.left = [int(x) for x in d["left_child"].split()]
        self.right = [int(x) for x in d["right_child"].split()]

    def value(self, x):
        if not self.feat:
            return self.leaf[0]
        node = 0
        while node >= 0:
            v = x[self.feat[node]]
            dt = self.dtype[node]
            missing = (dt >> 2) & 3
            nan = v != v
            if nan and missing != 2:
                v, nan = 0.0, False
            if (missing == 1 and abs(v) <= ZERO) or (missing == 2 and nan):
                node = self.left[node] if dt & 2 else self.right[node]
            else:
                node = self.left[node] if v <= self.thr[node] else self.right[node]
        return self.leaf[~node]


class Model:
    def __init__(self, path):
        self.trees, self.features = [], []
        block = None
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\n")
                if line.startswith("feature_names=") and not self.features:
                    self.features = line.split("=", 1)[1].split()
                elif line.startswith("Tree="):
                    block = {}
                elif line.startswith("end of trees"):
                    break
                elif block is not None:
                    if not line:
                        if "leaf_value" in block:
                            self.trees.append(Tree(block))
                        block = None
                    elif "=" in line:
                        k, v = line.split("=", 1)
                        block[k] = v
        if block and "leaf_value" in block:
            self.trees.append(Tree(block))

        self._fn = None

    def predict(self, row):
        """row: girdi adı → değer (eksikse NaN) ya da girdi sırasıyla liste."""
        x = [row.get(k, math.nan) for k in self.features] if isinstance(row, dict) else row
        x = [math.nan if v is None else float(v) for v in x]
        if self._fn is None:
            self._fn = self.compile()
        return self._fn(x)

    def predict_interpreted(self, x):
        return sum(t.value(x) for t in self.trees)

    def compile(self):
        """Bütün ağaçlar tek Python fonksiyonu (iç içe if): canlıda tahmin başına yorumlamadan ~10 kat hızlı."""
        out = ["def f(x):", " s = 0.0"]

        def node(t, n, ind):
            if n < 0:
                out.append(f"{ind}s += {t.leaf[~n]!r}")
                return
            f, thr, dt = t.feat[n], t.thr[n], t.dtype[n]
            missing, dl = (dt >> 2) & 3, bool(dt & 2)
            v = f"x[{f}]"
            if missing == 2:  # NaN: varsayılan yön
                cond = f"({v} <= {thr!r} if {v} == {v} else {dl})"
            elif missing == 1:  # sıfır (NaN da sıfır sayılır): varsayılan yön
                cond = f"({dl} if ({v} != {v} or -{ZERO!r} <= {v} <= {ZERO!r}) else {v} <= {thr!r})"
            else:  # eksik yok: NaN sıfır sayılır
                cond = f"({v} <= {thr!r} if {v} == {v} else {0.0 <= thr})"
            out.append(f"{ind}if {cond}:")
            node(t, t.left[n], ind + " ")
            out.append(f"{ind}else:")
            node(t, t.right[n], ind + " ")

        for t in self.trees:
            if not t.feat:
                out.append(f" s += {t.leaf[0]!r}")
            else:
                node(t, 0, " ")
        out.append(" return s")
        ns = {"inf": math.inf, "nan": math.nan}  # eşikler sonsuz olabilir (repr: inf)
        exec(compile("\n".join(out), "<lightgbm>", "exec"), ns)
        return ns["f"]
