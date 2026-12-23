"""Segment tablosuna girecek geçiş dosyalarının seçimi: `eta build-table` ile gece işinin bütünlük taraması
(scripts/vm/nightly.py) aynı listeye baksın diye tek yerde. Yalnız standart kütüphane (gece işi doğrudan içe aktarır).
"""
import glob
import os


def table_files(passings_dir, days):
    """Adına (tarihe) göre sıralı son `days` geçiş dosyası; takvim günü değil dosya sayısı (veri boşlukları atlanır)."""
    return sorted(glob.glob(os.path.join(passings_dir, "*.csv.gz")))[-days:]
