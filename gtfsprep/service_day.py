"""Bir tarihte İETT'nin çalıştırdığı tarife: I hafta içi, C cumartesi, P pazar.

Tatillerde tarife gün tipinden farklı ve tek kurala uymuyor (1 yıllık görev arşivinde tatil gününün planlı
kalkışları en yakın hafta içi / cumartesi / pazar günüyle karşılaştırıldı, ref/tarife_gunleri.csv):
- hafta içine denk gelen resmî tatil ve bayram günleri: cumartesi (%87–93 eşleşme); Kurban Bayramı 1. günü pazar
- Yılbaşı: pazar; arifeler: hafta içi (köprüyle uzatılan tatilde cumartesi)
Önceden bütün tatiller pazar sayılıyordu: 29 Ekim 2026'da yayındaki tarife gerçek görevlerin %38'ini içeriyordu,
yayınlanan seferlerin doğru sefer oranı %93'ten %79'a düştü. Tablo dışındaki gelecek tatiller için takvime satır
eklenmeli (kaynak "kural"); arşiv geldikçe doğrulanır.
"""
import csv
import os
from datetime import date, timedelta

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ref", "tarife_gunleri.csv")
_CACHE = {}


def overrides(path=PATH):
    """tarih → tarife (ref/tarife_gunleri.csv)."""
    if path not in _CACHE:
        out = {}
        if os.path.exists(path):
            for r in csv.DictReader(open(path, encoding="utf-8")):
                out[date.fromisoformat(r["tarih"])] = r["tarife"].strip()
        _CACHE[path] = out
    return _CACHE[path]


def natural(d: date) -> str:
    return "P" if d.weekday() == 6 else "C" if d.weekday() == 5 else "I"


def service_type(d: date, table=None) -> str:
    return (overrides() if table is None else table).get(d) or natural(d)


def previous_same(d: date, n=8, table=None):
    """`d`'den önceki, aynı tarifenin çalıştığı günler (yeniden eskiye, en fazla n tane; 60 gün geriye)."""
    want = service_type(d, table)
    out = []
    for k in range(1, 61):
        c = d - timedelta(days=k)
        if service_type(c, table) == want:
            out.append(c)
            if len(out) >= n:
                break
    return out
